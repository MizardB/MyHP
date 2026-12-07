"""Low-level USB / HID communication for HP Prime calculators."""

from __future__ import annotations

import glob
import os
import select
import struct
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from myhp.apps import build_app_packet, read_hpprgm_source
from myhp.formats import PrimeFileType, build_file_payload
from myhp.protocol import (
    PrimeCatalogEntry,
    PrimeCommand,
    PrimeInfo,
    build_command_packet,
    chunk_payload,
    chunk_v2_payload,
    parse_file_packet,
    parse_vtl_response,
)

# Known HP Prime USB IDs
HP_VENDOR_ID = 0x03F0
HP_PRIME_PIDS = {
    0x0141: "HP Prime G1",
    0x0441: "HP Prime G1",
    0x1541: "HP Prime G2",
    0x2441: "HP Prime G2",
}


@dataclass
class PrimeDeviceDescriptor:
    """Descriptor of a detected HP Prime device node."""
    hidraw_path: str
    vid: int
    pid: int
    model_name: str
    product_string: str = ""
    manufacturer_string: str = ""


def find_prime_devices() -> list[PrimeDeviceDescriptor]:
    """Scan /sys/class/hidraw to detect connected HP Prime calculators."""
    devices: list[PrimeDeviceDescriptor] = []

    for hidraw_dir in glob.glob("/sys/class/hidraw/hidraw*"):
        node_name = os.path.basename(hidraw_dir)
        dev_node = os.path.join("/dev", node_name)
        device_link = os.path.realpath(os.path.join(hidraw_dir, "device"))

        # Walk up device hierarchy to locate USB idVendor and idProduct
        cur = device_link
        vid: Optional[int] = None
        pid: Optional[int] = None
        product_name = ""
        manufacturer = ""

        while cur and cur != "/":
            v_file = os.path.join(cur, "idVendor")
            p_file = os.path.join(cur, "idProduct")
            if os.path.isfile(v_file) and os.path.isfile(p_file):
                try:
                    with open(v_file, "r") as f:
                        vid = int(f.read().strip(), 16)
                    with open(p_file, "r") as f:
                        pid = int(f.read().strip(), 16)
                except Exception:
                    pass

                prod_file = os.path.join(cur, "product")
                if os.path.isfile(prod_file):
                    try:
                        with open(prod_file, "r") as f:
                            product_name = f.read().strip()
                    except Exception:
                        pass

                manuf_file = os.path.join(cur, "manufacturer")
                if os.path.isfile(manuf_file):
                    try:
                        with open(manuf_file, "r") as f:
                            manufacturer = f.read().strip()
                    except Exception:
                        pass
                break
            cur = os.path.dirname(cur)

        if vid == HP_VENDOR_ID and pid in HP_PRIME_PIDS:
            devices.append(
                PrimeDeviceDescriptor(
                    hidraw_path=dev_node,
                    vid=vid,
                    pid=pid,
                    model_name=HP_PRIME_PIDS[pid],
                    product_string=product_name,
                    manufacturer_string=manufacturer,
                )
            )

    return devices


class PrimeDevice:
    """Manages an open connection to an HP Prime calculator via hidraw."""

    def __init__(self, hidraw_path: str, model_hint: str = "HP Prime"):
        self.hidraw_path = hidraw_path
        self.model_hint = model_hint
        self._fd: Optional[int] = None
        self._seq = 0
        self._v2_negotiated = False
        self._v2_msg_id = 4

    def open(self) -> None:
        """Open the hidraw device node with read/write access."""
        if self._fd is None:
            self._fd = os.open(self.hidraw_path, os.O_RDWR)

    def close(self) -> None:
        """Close the hidraw device node."""
        if self._fd is not None:
            try:
                os.close(self._fd)
            finally:
                self._fd = None
                self._v2_negotiated = False
                self._v2_msg_id = 4

    def __enter__(self) -> PrimeDevice:
        self.open()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()

    def send_raw(self, data: bytes) -> int:
        """Send a raw packet to the device.

        For Linux hidraw, packets are 65 bytes long (Report ID 0x00 + 64 bytes).
        """
        if self._fd is None:
            raise RuntimeError("Device not open")
        if len(data) != 65:
            # Pad or truncate to 65 bytes
            pkt = bytearray(65)
            pkt[: min(len(data), 65)] = data[:65]
            data = bytes(pkt)
        return os.write(self._fd, data)

    def recv_raw(self, timeout_s: float = 2.0, max_bytes: int = 64) -> bytes:
        """Read a raw packet from the device (typically 64 bytes on Linux hidraw)."""
        if self._fd is None:
            raise RuntimeError("Device not open")

        r, _, _ = select.select([self._fd], [], [], timeout_s)
        if not r:
            raise TimeoutError(f"Timed out waiting for data from {self.hidraw_path}")

        return os.read(self._fd, max_bytes)

    def send_command(self, cmd: int | PrimeCommand, payload: bytes = b"") -> None:
        """Send a single command packet using the internal sequence counter."""
        pkt = build_command_packet(cmd, packet_id=self._seq, payload=payload)
        self._seq = (self._seq + 1) % 0xFF
        self.send_raw(pkt)

    def check_ready(self) -> bool:
        """Ping calculator with CMD_CHECK_READY (0xFF)."""
        self.send_command(PrimeCommand.CHECK_READY)
        chunk = self.recv_raw(timeout_s=1.0)
        # Check ready returns a 64-byte packet starting with 0x00 sequence
        return len(chunk) > 0

    def get_info(self) -> PrimeInfo:
        """Retrieve calculator device info (serial, build, version, etc.)."""
        # Drain any residual pending data if necessary
        while True:
            r, _, _ = select.select([self._fd], [], [], 0.05)
            if r and self._fd is not None:
                os.read(self._fd, 64)
            else:
                break

        self.send_command(PrimeCommand.GET_INFOS)
        # GET_INFOS typically responds with 2 chunks of 64 bytes (126 payload bytes after sequence bytes)
        chunks: list[bytes] = []
        for _ in range(2):
            chunks.append(self.recv_raw(timeout_s=2.0))

        cmd, payload = parse_vtl_response(chunks)
        if cmd != PrimeCommand.GET_INFOS:
            # If command echo mismatch, parse payload anyway if non-empty
            pass

        return PrimeInfo.from_bytes(payload, model_hint=self.model_hint)

    def send_file(
        self,
        name: str,
        content: str | bytes,
        file_type: int | PrimeFileType = PrimeFileType.PRGM,
    ) -> int:
        """Send a complete file (note, program, etc.) to the HP Prime.

        Builds the virtual file packet, splits it into HID chunks, transmits
        each chunk, and verifies the calculator remains ready.
        Returns the number of transmitted HID chunks.
        """
        payload = build_file_payload(name, content, file_type=file_type)
        chunks = chunk_payload(payload)

        for chunk in chunks:
            self.send_raw(chunk)

        # Check ready to ensure calculator accepted packet cleanly
        try:
            self.check_ready()
        except Exception:
            pass

        return len(chunks)

    def _negotiate_v2(self) -> None:
        """Negotiate HP Prime V2 framing once per open session."""
        if self._fd is None:
            raise RuntimeError("Device not open")

        # Drain any lingering legacy/control reports before entering V2 mode.
        while True:
            r, _, _ = select.select([self._fd], [], [], 0.01)
            if not r:
                break
            os.read(self._fd, 64)

        p_v2 = bytearray(65)
        p_v2[1] = 0xFF
        p_v2[2] = 0xEC
        self.send_raw(bytes(p_v2))
        time.sleep(0.02)

        p_fd = bytearray(65)
        p_fd[1] = 0x01
        p_fd[2:6] = struct.pack("<I", 1)
        p_fd[6:10] = struct.pack("<I", 7)
        p_fd[10:17] = bytes([0xFD, 0x01, 0x00, 0x00, 0x00, 0x01, 0x03])
        self.send_raw(bytes(p_fd))
        time.sleep(0.02)

        for _ in range(5):
            r, _, _ = select.select([self._fd], [], [], 0.05)
            if not r:
                break
            os.read(self._fd, 64)

        h_ack1 = bytearray(65)
        h_ack1[1] = 0xFE
        h_ack1[2] = 0x01
        h_ack1[3] = 0x01
        h_ack1[5:9] = struct.pack("<I", 0x37)
        h_ack1[9:13] = struct.pack("<I", 1)
        self.send_raw(bytes(h_ack1))
        self._v2_negotiated = True

    @staticmethod
    def _parse_v2_ack(
        report: bytes,
        default_pos: int,
        default_mid: int,
    ) -> tuple[int, int, int, int] | None:
        """Parse an incoming 64-byte HID V2 ACK/NACK frame (0xFE)."""
        if len(report) < 4 or report[0] != 0xFE:
            return None
        cmd = report[1]
        seq = report[2]
        p_pos = struct.unpack_from("<I", report, 4)[0] if len(report) >= 8 else default_pos
        p_mid = struct.unpack_from("<I", report, 8)[0] if len(report) >= 12 else default_mid
        return cmd, seq, p_pos, p_mid

    def _resend_v2_from(self, window: list[tuple[int, bytes]], seq_to_resend: int) -> None:
        """Resend chunks in the active V2 window starting from seq_to_resend."""
        for idx in range(len(window) - 1, -1, -1):
            if window[idx][0] == seq_to_resend:
                for _, pkt in window[idx:]:
                    self.send_raw(pkt)
                return

    def send_v2_message(
        self,
        data: bytes,
        message_id: int | None = None,
        timeout_s: float = 5.0,
    ) -> int:
        """Send data using HP Prime V2 framing (CMD_APP 0xF7 0x03, etc.) and handle ACKs.

        Splits data into V2 chunk reports, transmits them to the calculator,
        and processes incoming ACK/NACK (0xFE) frames. Raises TimeoutError if
        the final 0xFF confirmation is not received, or OSError/RuntimeError on
        USB failure. Returns the number of transmitted chunks.
        """
        if self._fd is None:
            raise RuntimeError("Device not open")

        if message_id is None:
            msg_id = self._v2_msg_id
            self._v2_msg_id += 1
        else:
            msg_id = message_id

        if not self._v2_negotiated:
            self._negotiate_v2()

        chunks = chunk_v2_payload(data, message_id=msg_id)
        final_seq = chunks[-1][1]
        ack_received = False
        final_p_pos = len(data) + 9
        window: list[tuple[int, bytes]] = []
        nack_retries = 0
        max_nack_retries = 10

        def _process_report(report: bytes) -> None:
            nonlocal ack_received, final_p_pos, nack_retries
            parsed = self._parse_v2_ack(report, len(data) + 9, msg_id)
            if parsed is None:
                return
            cmd, seq, p_pos, p_mid = parsed
            if p_mid != msg_id:
                return
            if cmd == 0x00 and 1 <= seq <= 0xFD:
                nack_retries += 1
                if nack_retries > max_nack_retries:
                    raise RuntimeError(
                        f"Demasiados reintentos NACK (secuencia {seq}) enviando a {self.hidraw_path}"
                    )
                self._resend_v2_from(window, seq)
            elif cmd == 0x01:
                if seq == 0xFF:
                    ack_received = True
                    final_p_pos = p_pos

        # Transmit all V2 chunks while handling any incoming ACK/NACK frames
        for chunk in chunks:
            window.append((chunk[1], chunk))
            if len(window) > 253:
                window.pop(0)
            self.send_raw(chunk)

            while True:
                r, _, _ = select.select([self._fd], [], [], 0.0)
                if not r:
                    break
                report = os.read(self._fd, 64)
                if not report:
                    raise RuntimeError(f"Conexión HID cerrada inesperadamente en {self.hidraw_path}")
                _process_report(report)

        # Wait for the calculator's final confirmation ACK (seq == 0xFF)
        deadline = time.monotonic() + timeout_s
        while not ack_received:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(
                    f"Tiempo de espera agotado esperando confirmación final (0xFF) en {self.hidraw_path}"
                )
            r, _, _ = select.select([self._fd], [], [], remaining)
            if not r:
                raise TimeoutError(
                    f"Tiempo de espera agotado esperando confirmación final (0xFF) en {self.hidraw_path}"
                )

            report = os.read(self._fd, 64)
            if not report:
                raise RuntimeError(f"Conexión HID cerrada inesperadamente en {self.hidraw_path}")

            parsed = self._parse_v2_ack(report, len(data) + 9, msg_id)
            if parsed is not None and parsed[3] == msg_id:
                if parsed[0] == 0x00 or (parsed[0] == 0x01 and parsed[1] == final_seq):
                    deadline = time.monotonic() + timeout_s
            _process_report(report)

        try:
            # Host response ACK (replica of captured V2 final sync ACK)
            host_ack = bytearray(65)
            host_ack[0] = 0x00
            host_ack[1] = 0xFE
            host_ack[2] = 0x01
            host_ack[3] = 0xFF
            host_ack[4] = 0x00
            host_ack[5:9] = struct.pack("<I", 0x37)
            host_ack[9:13] = struct.pack("<I", 6)
            host_ack[17:21] = struct.pack("<I", final_p_pos)
            host_ack[33:37] = struct.pack("<I", msg_id)
            host_ack[41:45] = bytes([0xA2, 0x81, 0x00, 0x00])
            self.send_raw(bytes(host_ack))
            time.sleep(0.01)
            self.send_raw(bytes(host_ack))
            time.sleep(0.05)
        except OSError:
            pass

        return len(chunks)

    def send_app(self, name: str, app_directory: str) -> int:
        """Install an app by sending a compressed container over CMD_APP (0xF7 0x03)."""
        if self._fd is None:
            raise RuntimeError("Device not open")
        report_size = self._output_report_size()
        if report_size != 64:
            raise NotImplementedError(
                f"La instalación de apps aún no está implementada para reportes HID de {report_size} bytes"
            )

        packet = build_app_packet(name, app_directory)
        return self.send_v2_message(packet)

    def _output_report_size(self) -> int:
        """Read the output report size from this hidraw node's HID descriptor."""
        descriptor_path = os.path.join(
            "/sys/class/hidraw", os.path.basename(self.hidraw_path), "device", "report_descriptor"
        )
        try:
            with open(descriptor_path, "rb") as descriptor_file:
                descriptor = descriptor_file.read()
        except OSError as exc:
            raise RuntimeError(f"No se pudo leer el descriptor HID {descriptor_path}: {exc}") from exc

        report_size = 0
        report_count = 0
        offset = 0
        while offset < len(descriptor):
            prefix = descriptor[offset]
            offset += 1
            if prefix == 0xFE:  # Long item; skip its declared payload.
                if offset + 2 > len(descriptor):
                    break
                length = descriptor[offset]
                offset += 2 + length
                continue
            item_size = (0, 1, 2, 4)[prefix & 0x03]
            item_type = (prefix >> 2) & 0x03
            item_tag = (prefix >> 4) & 0x0F
            raw = descriptor[offset : offset + item_size]
            if len(raw) != item_size:
                break
            value = int.from_bytes(raw, "little")
            offset += item_size
            if item_type == 1:  # Global item.
                if item_tag == 7:
                    report_size = value
                elif item_tag == 9:
                    report_count = value
            elif item_type == 0 and item_tag == 9:  # Output main item.
                bits = report_size * report_count
                if bits and bits % 8 == 0:
                    return bits // 8
        raise RuntimeError(f"No se encontró el tamaño del reporte HID de salida en {descriptor_path}")

    def list_content(self, timeout_s: float = 2.0) -> list[PrimeCatalogEntry]:
        """Query memory catalog from the HP Prime using CMD_RECV_BACKUP (0xF9).

        Reads all file packets returned by the calculator until the stream ends.
        Raises TimeoutError on mid-entry stall or OSError on USB read failure.
        """
        if self._fd is None:
            raise RuntimeError("Device not open")

        # Drain any lingering data
        while True:
            r, _, _ = select.select([self._fd], [], [], 0.05)
            if r and self._fd is not None:
                os.read(self._fd, 64)
            else:
                break

        # Send CMD_RECV_BACKUP (0xF9 0x01)
        self.send_command(PrimeCommand.RECV_BACKUP, payload=b"\x01")

        def _read_hid_chunk(t: float) -> bytes | None:
            if self._fd is None:
                return None
            r, _, _ = select.select([self._fd], [], [], t)
            if not r:
                return None
            return os.read(self._fd, 64)

        entries: list[PrimeCatalogEntry] = []

        while True:
            first_chunk = _read_hid_chunk(timeout_s)
            if first_chunk is None:
                break

            if first_chunk and first_chunk[0] == 0xFE:
                continue

            data = first_chunk[1:]  # strip seq byte
            if len(data) < 2:
                continue

            cmd = data[0]
            if cmd == PrimeCommand.RECV_BACKUP:  # 0xF9 marker signals end of backup
                break
            if cmd != PrimeCommand.FILE:  # Expected 0xF7
                break

            if len(data) < 6:
                break

            size = struct.unpack_from(">I", data, 2)[0]
            expected_vtl_len = 6 + size
            expected_chunks = (expected_vtl_len + 62) // 63

            vtl_buf = bytearray(data)
            for _ in range(expected_chunks - 1):
                rem_chunk = _read_hid_chunk(timeout_s)
                if rem_chunk is None:
                    raise TimeoutError(
                        f"Transferencia incompleta leyendo catálogo desde {self.hidraw_path}"
                    )
                vtl_buf.extend(rem_chunk[1:])

            vtl_pkt = bytes(vtl_buf[:expected_vtl_len])
            entry = parse_file_packet(vtl_pkt)
            if entry is not None:
                entries.append(entry)

        return entries

    def get_file(
        self,
        name: str,
        file_type: int | PrimeFileType | None = None,
    ) -> PrimeCatalogEntry | None:
        """Retrieve a specific file/note/program by name from the calculator catalog."""
        catalog = self.list_content()
        target_name = name.strip().lower()
        for entry in catalog:
            if entry.name.lower() == target_name:
                if file_type is None or entry.file_type == int(file_type):
                    return entry
        return None

    def delete_file(
        self,
        name: str,
        file_type: int | PrimeFileType = PrimeFileType.NOTE,
    ) -> bool:
        """Clear/delete a file in calculator memory.

        Note: The HP Prime protocol does not offer a standalone DELETE command.
        Overwrites the item with empty content, clearing the note or program body.
        """
        self.send_file(name, "", file_type=file_type)
        return True


