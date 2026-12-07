"""Unit tests for USB V2 framing, ACK/NACK handling, list_content, and CLI gallery flow."""

from __future__ import annotations

import errno
import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from myhp.cli import main
from myhp.formats import PrimeFileType, build_file_payload
from myhp.usb import PrimeDevice


def _make_v2_report(cmd: int, seq: int, pos: int = 0, mid: int = 4) -> bytes:
    buf = bytearray(64)
    buf[0] = 0xFE
    buf[1] = cmd
    buf[2] = seq
    buf[3] = 0x00
    buf[4:8] = struct.pack("<I", pos)
    buf[8:12] = struct.pack("<I", mid)
    return bytes(buf)


def _make_dummy_png() -> bytes:
    import zlib

    def chunk(tag: bytes, body: bytes) -> bytes:
        return struct.pack(">I", len(body)) + tag + body + struct.pack(">I", zlib.crc32(tag + body) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", 2, 2, 8, 2, 0, 0, 0)
    raw = b"\x00\xff\x00\x00\xff\x00\x00\x00\xff\x00\x00\xff\x00\x00"
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


class TestPrimeUsbV2(unittest.TestCase):
    def _open_dummy_device(self) -> PrimeDevice:
        dev = PrimeDevice("/dev/hidraw_dummy", model_hint="HP Prime G2")
        dev._fd = 99
        return dev

    def test_send_v2_raises_timeout_when_final_ack_missing(self):
        dev = self._open_dummy_device()
        dev._v2_negotiated = True
        sent_packets: list[bytes] = []

        # Simulate final chunk ACK (seq=3) and a keepalive for another message_id, then timeout
        reports = [
            _make_v2_report(0x01, 0xFF, pos=999, mid=99),  # wrong mid -> ignored
            _make_v2_report(0x01, 0x03, pos=137, mid=4),   # chunk ACK only, no 0xFF
        ]

        def fake_select(rlist, wlist, xlist, timeout):
            if timeout == 0.0:
                return ([], [], [])
            if reports:
                return (rlist, [], [])
            return ([], [], [])

        def fake_read(fd, n):
            return reports.pop(0)

        with patch("myhp.usb.os.write", side_effect=lambda fd, d: (sent_packets.append(d), len(d))[1]), \
             patch("myhp.usb.select.select", side_effect=fake_select), \
             patch("myhp.usb.os.read", side_effect=fake_read), \
             patch("myhp.usb.time.sleep", return_value=None):
            with self.assertRaises(TimeoutError):
                dev.send_v2_message(b"A" * 128, message_id=4, timeout_s=0.05)

        self.assertEqual(len(sent_packets), 3)

    def test_send_v2_propagates_oserror_instead_of_returning_success(self):
        dev = self._open_dummy_device()
        dev._v2_negotiated = True

        def fake_select(rlist, wlist, xlist, timeout):
            if timeout == 0.0:
                return ([], [], [])
            return (rlist, [], [])

        with patch("myhp.usb.os.write", return_value=65), \
             patch("myhp.usb.select.select", side_effect=fake_select), \
             patch("myhp.usb.os.read", side_effect=OSError(errno.EPROTO, "Protocol error")), \
             patch("myhp.usb.time.sleep", return_value=None):
            with self.assertRaises(OSError):
                dev.send_v2_message(b"A" * 128, message_id=4, timeout_s=0.5)

    def test_send_v2_handles_nack_and_resends_window(self):
        dev = self._open_dummy_device()
        dev._v2_negotiated = True
        sent_packets: list[bytes] = []
        nack_sent = False

        def fake_write(fd, data):
            sent_packets.append(data)
            return len(data)

        def fake_select(rlist, wlist, xlist, timeout):
            nonlocal nack_sent
            if timeout == 0.0:
                # Trigger NACK for seq=2 immediately after chunk 3 is sent
                if len(sent_packets) == 3 and not nack_sent:
                    return (rlist, [], [])
                return ([], [], [])
            return (rlist, [], [])

        def fake_read(fd, n):
            nonlocal nack_sent
            if not nack_sent:
                nack_sent = True
                return _make_v2_report(0x00, 0x02, pos=55, mid=4)  # NACK seq 2
            return _make_v2_report(0x01, 0xFF, pos=137, mid=4)     # Final ACK

        with patch("myhp.usb.os.write", side_effect=fake_write), \
             patch("myhp.usb.select.select", side_effect=fake_select), \
             patch("myhp.usb.os.read", side_effect=fake_read), \
             patch("myhp.usb.time.sleep", return_value=None):
            chunks = dev.send_v2_message(b"A" * 128, message_id=4, timeout_s=0.5)

        self.assertEqual(chunks, 3)
        # Initial 3 chunks (seqs 1,2,3) + resent 2 chunks (seqs 2,3) + 2 host_ack packets = 7
        self.assertEqual([p[1] for p in sent_packets[:5]], [1, 2, 3, 2, 3])
        self.assertEqual(sent_packets[5][1:4], b"\xFE\x01\xFF")
        self.assertEqual(struct.unpack_from("<I", sent_packets[5], 17)[0], 137)
        self.assertEqual(struct.unpack_from("<I", sent_packets[5], 33)[0], 4)

    def test_send_v2_negotiates_once_and_increments_message_id(self):
        dev = self._open_dummy_device()
        sent_packets: list[bytes] = []

        def fake_select(rlist, wlist, xlist, timeout):
            if timeout in (0.0, 0.01, 0.05):  # non-blocking & negotiate drains
                return ([], [], [])
            return (rlist, [], [])

        ack_queue = [
            _make_v2_report(0x01, 0xFF, pos=19, mid=4),
            _make_v2_report(0x01, 0xFF, pos=19, mid=5),
        ]

        with patch("myhp.usb.os.write", side_effect=lambda fd, d: (sent_packets.append(d), len(d))[1]), \
             patch("myhp.usb.select.select", side_effect=fake_select), \
             patch("myhp.usb.os.read", side_effect=lambda fd, n: ack_queue.pop(0)), \
             patch("myhp.usb.time.sleep", return_value=None):
            dev.send_v2_message(b"1234567890")
            dev.send_v2_message(b"abcdefghij")

        # FF EC negotiation sent only once
        ff_ec_packets = [p for p in sent_packets if p[1:3] == b"\xFF\xEC"]
        self.assertEqual(len(ff_ec_packets), 1)
        # Content packets for the two messages used message_id 4 and 5
        content_mids = [
            struct.unpack_from("<I", p, 2)[0]
            for p in sent_packets
            if p[1] == 0x01 and p[10:12] != b"\xFD\x01"
        ]
        self.assertEqual(content_mids, [4, 5])

        with patch("myhp.usb.os.close"):
            dev.close()
        self.assertFalse(dev._v2_negotiated)
        self.assertEqual(dev._v2_msg_id, 4)

    def test_list_content_skips_v2_frames_and_detects_mid_packet_timeout(self):
        dev = self._open_dummy_device()
        pkt = build_file_payload("Note1", "Hello", file_type=PrimeFileType.NOTE)
        # Split into 64-byte input chunks (seq byte + 63 payload bytes)
        c1 = bytes([0x00]) + pkt[:63]
        c1 = c1.ljust(64, b"\x00")
        end_marker = bytes([0x00, 0xF9]) + bytes(62)
        stray_v2 = _make_v2_report(0x01, 0xFF, pos=0, mid=4)

        read_queue = [stray_v2, c1, end_marker]

        def fake_select(rlist, wlist, xlist, timeout):
            if timeout == 0.05:  # initial drain
                return ([], [], [])
            return (rlist, [], []) if read_queue else ([], [], [])

        with patch("myhp.usb.os.write", return_value=65), \
             patch("myhp.usb.select.select", side_effect=fake_select), \
             patch("myhp.usb.os.read", side_effect=lambda fd, n: read_queue.pop(0)):
            entries = dev.list_content(timeout_s=1.0)

        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].name, "Note1")

        # Now simulate an APP entry whose remaining chunks time out mid-stream
        big_first = bytearray(64)
        big_first[0] = 0x00
        big_first[1] = 0xF7
        big_first[2] = 0x03
        struct.pack_into(">I", big_first, 3, 500)  # needs multiple chunks
        mid_queue = [bytes(big_first)]

        def fake_select_mid(rlist, wlist, xlist, timeout):
            if timeout == 0.05:
                return ([], [], [])
            return (rlist, [], []) if mid_queue else ([], [], [])

        with patch("myhp.usb.os.write", return_value=65), \
             patch("myhp.usb.select.select", side_effect=fake_select_mid), \
             patch("myhp.usb.os.read", side_effect=lambda fd, n: mid_queue.pop(0)):
            with self.assertRaises(TimeoutError):
                dev.list_content(timeout_s=0.1)

    def test_cli_send_gallery_handles_reenumeration_and_send_failure(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            img = Path(tmpdir) / "p01.png"
            img.write_bytes(_make_dummy_png())

            mock_dev = MagicMock()
            mock_dev.hidraw_path = "/dev/hidraw1"
            mock_dev.model_name = "HP Prime G2"

            mock_app_item = MagicMock()
            mock_app_item.file_type = PrimeFileType.APP
            mock_app_item.name = "MYAPP"

            # 1) Transient disconnect + OSError during re-enumeration, succeeds on 3rd attempt
            mock_prime = MagicMock()
            mock_prime.hidraw_path = "/dev/hidraw1"
            mock_prime.__enter__.return_value = mock_prime
            mock_prime.send_app.return_value = 20
            mock_prime.list_content.side_effect = [
                OSError(errno.EPROTO, "re-enumerating"),
                [mock_app_item],
            ]

            with patch("myhp.cli.find_prime_devices", side_effect=[[mock_dev], [mock_dev], [], [mock_dev], [mock_dev]]), \
                 patch("myhp.cli.PrimeDevice", return_value=mock_prime), \
                 patch("time.sleep", return_value=None):
                rc = main(["send", "gallery", "myapp", str(img)])
            self.assertEqual(rc, 0)

            # 2) send_app raises TimeoutError (no 0xFF ACK) -> returns 3 immediately without polling list
            mock_prime_fail = MagicMock()
            mock_prime_fail.hidraw_path = "/dev/hidraw1"
            mock_prime_fail.__enter__.return_value = mock_prime_fail
            mock_prime_fail.send_app.side_effect = TimeoutError("No 0xFF ACK")

            with patch("myhp.cli.find_prime_devices", return_value=[mock_dev]), \
                 patch("myhp.cli.PrimeDevice", return_value=mock_prime_fail), \
                 patch("time.sleep", return_value=None):
                rc_fail = main(["send", "gallery", "myapp", str(img)])
            self.assertEqual(rc_fail, 3)
            mock_prime_fail.list_content.assert_not_called()


if __name__ == "__main__":
    unittest.main()
