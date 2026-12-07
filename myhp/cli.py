"""Command Line Interface for HP Prime communication."""

from __future__ import annotations

import argparse
import os
import sys
import tempfile
import time
from pathlib import Path

from myhp.apps import build_app_directory, build_app_packet, build_gallery_app_directory
from myhp.formats import PrimeFileType, sanitize_note_name, sanitize_program_name
from myhp.images import png_icon, png_to_ppl
from myhp.pdf import (
    DEFAULT_PDF_DPI,
    SAFE_MAX_PIXELS,
    enforce_image_pixel_limit,
    render_pdfs_to_images,
)
from myhp.usb import PrimeDevice, find_prime_devices


def _get_target_device(device_arg: str | None) -> PrimeDevice | None:
    """Resolve and open target device or report error."""
    devs = find_prime_devices()
    if not devs:
        print("Error: No se encontró ninguna calculadora HP Prime conectada.", file=sys.stderr)
        print("Comprueba la conexión USB y los permisos sobre /dev/hidraw*", file=sys.stderr)
        return None

    if device_arg:
        target = next((d for d in devs if d.hidraw_path == device_arg), None)
        if not target:
            print(f"Error: Dispositivo especificado {device_arg} no coincide con una HP Prime.", file=sys.stderr)
            return None
        return PrimeDevice(target.hidraw_path, model_hint=target.model_name)

    return PrimeDevice(devs[0].hidraw_path, model_hint=devs[0].model_name)


def _verify_app_installed(
    safe_name: str,
    device_arg: str | None = None,
    initial_wait_s: float = 3.0,
    retries: int = 3,
    retry_interval_s: float = 2.5,
) -> bool:
    """Wait for flash consolidation / USB re-enumeration and check Apps catalog."""
    time.sleep(initial_wait_s)
    target_name = safe_name.lower()
    for attempt in range(retries):
        if attempt > 0:
            time.sleep(retry_interval_s)
        devs = find_prime_devices()
        if not devs:
            continue
        target_dev = next((d for d in devs if d.hidraw_path == device_arg), devs[0]) if device_arg else devs[0]
        try:
            with PrimeDevice(target_dev.hidraw_path, model_hint=target_dev.model_name) as chk:
                if any(
                    item.file_type == PrimeFileType.APP and item.name.lstrip("&").lower() == target_name
                    for item in chk.list_content()
                ):
                    return True
        except (OSError, TimeoutError, RuntimeError):
            pass
    return False


def cmd_send_note(args: argparse.Namespace) -> int:
    """Send a text note to the HP Prime Notes catalog."""
    file_path = Path(args.file)
    if not file_path.is_file():
        print(f"Error: No existe el archivo '{args.file}'.", file=sys.stderr)
        return 1

    try:
        content = file_path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        content = file_path.read_bytes()

    note_name = args.name if args.name else file_path.stem
    safe_name = sanitize_note_name(note_name)

    prime = _get_target_device(args.device)
    if not prime:
        return 1

    try:
        with prime:
            chunks = prime.send_file(safe_name, content, file_type=PrimeFileType.NOTE)
            print(f"Nota '{safe_name}' enviada con éxito a {prime.hidraw_path} ({chunks} paquetes HID).")
    except PermissionError:
        print(f"Error: Permiso denegado al abrir {prime.hidraw_path}.", file=sys.stderr)
        return 2
    except Exception as e:
        print(f"Error al enviar la nota: {e}", file=sys.stderr)
        return 3

    return 0


def cmd_send_prgm(args: argparse.Namespace) -> int:
    """Send a program (PPL or MicroPython) to the HP Prime Program catalog."""
    file_path = Path(args.file)
    if not file_path.is_file():
        print(f"Error: No existe el archivo '{args.file}'.", file=sys.stderr)
        return 1

    try:
        content = file_path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        content = file_path.read_bytes()

    prgm_name = args.name if args.name else file_path.stem
    safe_name = sanitize_program_name(prgm_name)

    prime = _get_target_device(args.device)
    if not prime:
        return 1

    ext = file_path.suffix.lower()
    type_label = "MicroPython" if ext == ".py" else "PPL"

    try:
        with prime:
            chunks = prime.send_file(safe_name, content, file_type=PrimeFileType.PRGM)
            print(
                f"Programa {type_label} '{safe_name}' enviado con éxito a {prime.hidraw_path} ({chunks} paquetes HID)."
            )
    except PermissionError:
        print(f"Error: Permiso denegado al abrir {prime.hidraw_path}.", file=sys.stderr)
        return 2
    except Exception as e:
        print(f"Error al enviar el programa: {e}", file=sys.stderr)
        return 3

    return 0


def cmd_send_image(args: argparse.Namespace) -> int:
    """Convert a PNG to a PPL image viewer and send it as a program."""
    file_path = Path(args.file)
    if not file_path.is_file():
        print(f"Error: No existe el archivo '{args.file}'.", file=sys.stderr)
        return 1

    temp_dir_obj: tempfile.TemporaryDirectory | None = None
    try:
        image_data = file_path.read_bytes()
        requested_name = args.name if args.name else file_path.stem
        safe_name = sanitize_program_name(requested_name).upper()
        if args.app:
            content = png_to_ppl(image_data, safe_name, args.width, args.height, entrypoint="START")
            icon = png_icon(image_data)
            if args.output:
                output_dir = Path(args.output)
            else:
                temp_dir_obj = tempfile.TemporaryDirectory()
                output_dir = Path(temp_dir_obj.name)
            app_directory = build_app_directory(safe_name, content, icon, output_dir=output_dir)
        else:
            content = png_to_ppl(image_data, safe_name, args.width, args.height)
    except (OSError, ValueError) as e:
        if temp_dir_obj is not None:
            temp_dir_obj.cleanup()
        print(f"Error al convertir la imagen: {e}", file=sys.stderr)
        return 1

    prime = _get_target_device(args.device)
    if not prime:
        if temp_dir_obj is not None:
            temp_dir_obj.cleanup()
        return 1
    try:
        with prime:
            if args.app:
                chunks = prime.send_app(safe_name, str(app_directory))
                # The HP Prime re-indexes and may re-enumerate its USB interface.
                # Explicitly close the previous descriptor so a clean session can be established.
                prime.close()
                installed = _verify_app_installed(safe_name, device_arg=args.device)
                if not installed:
                    print(
                        f"El paquete de '{safe_name}' se transmitió y confirmó ({chunks} paquetes HID), "
                        "pero no aparece en el catálogo Apps.",
                        file=sys.stderr,
                    )
                    if args.output:
                        print(f"Paquete local preparado: {app_directory}", file=sys.stderr)
                    return 3
                print(f"Aplicación '{safe_name}' instalada desde {file_path.name} en "
                      f"{prime.hidraw_path} ({chunks} paquetes HID).")
                print(f"En la calculadora: abre Apps y selecciona {safe_name}.")
                if args.output:
                    print(f"Paquete local: {app_directory}")
            else:
                chunks = prime.send_file(safe_name, content, file_type=PrimeFileType.PRGM)
                print(
                    f"Visor PPL '{safe_name}' creado desde {file_path.name} y enviado a "
                    f"{prime.hidraw_path} ({chunks} paquetes HID)."
                )
                print(f"En la calculadora: abre Programas y ejecuta {safe_name}().")
    except PermissionError:
        print(f"Error: Permiso denegado al abrir {prime.hidraw_path}.", file=sys.stderr)
        return 2
    except Exception as e:
        print(f"Error al enviar el visor de imagen: {e}", file=sys.stderr)
        return 3
    finally:
        if temp_dir_obj is not None:
            temp_dir_obj.cleanup()
    return 0


def _resolve_icon_bytes(icon_arg: str | None) -> bytes | None:
    """Read optional PNG icon bytes or raise FileNotFoundError."""
    if not icon_arg:
        return None
    icon_path = Path(icon_arg)
    if not icon_path.is_file():
        raise FileNotFoundError(f"No existe el archivo de icono '{icon_arg}'.")
    return icon_path.read_bytes()


def _package_and_send_gallery(
    safe_name: str,
    images_input: str | Path | list[str | Path],
    icon_bytes: bytes | None,
    output_dir: Path,
    device_arg: str | None,
    has_output: bool,
    temp_dir_obj: tempfile.TemporaryDirectory | None,
    item_label: str = "Imágenes",
) -> int:
    """Build a Gallery app directory, pack it, and send/verify it on HP Prime."""
    try:
        app_directory = build_gallery_app_directory(
            safe_name,
            images_input,
            icon=icon_bytes,
            output_dir=output_dir,
        )
    except Exception as e:
        if temp_dir_obj is not None:
            temp_dir_obj.cleanup()
        print(f"Error al construir la aplicación de galería: {e}", file=sys.stderr)
        return 1

    valid_exts = {".png", ".jpg", ".jpeg", ".bmp"}
    img_files = [
        f for f in app_directory.iterdir()
        if f.is_file() and f.suffix.lower() in valid_exts and f.name != "icon.png"
    ]
    img_count = len(img_files)

    try:
        packet = build_app_packet(safe_name, app_directory)
        packed_size = len(packet)
    except Exception as e:
        if temp_dir_obj is not None:
            temp_dir_obj.cleanup()
        print(f"Error al empaquetar la aplicación: {e}", file=sys.stderr)
        return 1

    devs = find_prime_devices()
    has_target = bool(device_arg)
    if not has_target and not devs and has_output:
        print(f"Aplicación de galería '{safe_name}' creada localmente en {app_directory}.")
        print(f"{item_label} añadidas: {img_count}")
        print(f"Tamaño empaquetado: {packed_size} bytes")
        return 0

    prime = _get_target_device(device_arg)
    if not prime:
        if temp_dir_obj is not None:
            temp_dir_obj.cleanup()
        return 1

    try:
        with prime:
            chunks = prime.send_app(safe_name, str(app_directory))
            # The HP Prime re-indexes and may re-enumerate its USB interface.
            # Explicitly close the previous descriptor so a clean session can be established.
            prime.close()
            installed = _verify_app_installed(safe_name, device_arg=device_arg)
            if not installed:
                print(
                    f"El paquete de '{safe_name}' se transmitió y confirmó ({chunks} paquetes HID), "
                    "pero no aparece en el catálogo Apps.",
                    file=sys.stderr,
                )
                if has_output:
                    print(f"Paquete local preparado: {app_directory}", file=sys.stderr)
                return 3
            print(f"Galería '{safe_name}' instalada con éxito en {prime.hidraw_path} ({chunks} paquetes HID).")
            print(f"{item_label} añadidas: {img_count}")
            print(f"Tamaño empaquetado: {packed_size} bytes")
            print(f"En la calculadora: abre Apps y selecciona {safe_name}.")
            if has_output:
                print(f"Paquete local: {app_directory}")
    except PermissionError:
        print(f"Error: Permiso denegado al abrir {prime.hidraw_path}.", file=sys.stderr)
        return 2
    except Exception as e:
        print(f"Error al enviar la aplicación de galería: {e}", file=sys.stderr)
        return 3
    finally:
        if temp_dir_obj is not None:
            temp_dir_obj.cleanup()

    return 0


def cmd_send_gallery(args: argparse.Namespace) -> int:
    """Build and send a native HP Prime Gallery application with one or more images."""
    safe_name = sanitize_program_name(args.name).upper()
    try:
        icon_bytes = _resolve_icon_bytes(getattr(args, "icon", None))
    except FileNotFoundError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1

    has_output = bool(getattr(args, "output", None))
    temp_dir_obj: tempfile.TemporaryDirectory | None = None
    if has_output:
        output_dir = Path(args.output)
    else:
        temp_dir_obj = tempfile.TemporaryDirectory()
        output_dir = Path(temp_dir_obj.name)

    max_pixels = None if getattr(args, "no_limit", False) else getattr(args, "max_pixels", SAFE_MAX_PIXELS)
    resize_tmp = tempfile.TemporaryDirectory()
    try:
        try:
            checked_images, downscaled_count = enforce_image_pixel_limit(
                args.images,
                resize_tmp.name,
                max_pixels=max_pixels,
            )
        except Exception as e:
            if temp_dir_obj is not None:
                temp_dir_obj.cleanup()
            print(f"Error al preparar imágenes de galería: {e}", file=sys.stderr)
            return 1

        if downscaled_count > 0:
            print(f"Imágenes ajustadas al límite seguro ({max_pixels} px): {downscaled_count}")

        return _package_and_send_gallery(
            safe_name=safe_name,
            images_input=checked_images,
            icon_bytes=icon_bytes,
            output_dir=output_dir,
            device_arg=getattr(args, "device", None),
            has_output=has_output,
            temp_dir_obj=temp_dir_obj,
            item_label="Imágenes",
        )
    finally:
        resize_tmp.cleanup()


def cmd_send_pdf(args: argparse.Namespace) -> int:
    """Render one or more PDFs into PNGs and send them as a native Gallery app."""
    safe_name = sanitize_program_name(args.name).upper()
    try:
        icon_bytes = _resolve_icon_bytes(getattr(args, "icon", None))
    except FileNotFoundError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1

    has_output = bool(getattr(args, "output", None))
    temp_dir_obj: tempfile.TemporaryDirectory | None = None
    if has_output:
        output_dir = Path(args.output)
    else:
        temp_dir_obj = tempfile.TemporaryDirectory()
        output_dir = Path(temp_dir_obj.name)

    max_pixels = None if args.no_limit else args.max_pixels
    pdf_work_dir = tempfile.TemporaryDirectory()
    try:
        try:
            render_res = render_pdfs_to_images(
                args.pdfs,
                pdf_work_dir.name,
                dpi=args.dpi,
                max_pixels=max_pixels,
                color=args.color,
                trim=not args.no_trim,
            )
        except Exception as e:
            if temp_dir_obj is not None:
                temp_dir_obj.cleanup()
            print(f"Error al convertir PDF: {e}", file=sys.stderr)
            return 1

        print(
            f"PDF convertido ({render_res.backend}, {args.dpi} DPI): "
            f"{render_res.page_count} página(s), máx. {render_res.max_width}×{render_res.max_height} px"
            + (f", ajustadas por límite: {render_res.downscaled_count}" if render_res.downscaled_count else "")
        )

        return _package_and_send_gallery(
            safe_name=safe_name,
            images_input=render_res.image_paths,
            icon_bytes=icon_bytes,
            output_dir=output_dir,
            device_arg=getattr(args, "device", None),
            has_output=has_output,
            temp_dir_obj=temp_dir_obj,
            item_label="Páginas",
        )
    finally:
        pdf_work_dir.cleanup()


def cmd_list(args: argparse.Namespace) -> int:
    """List objects stored in the HP Prime memory."""
    prime = _get_target_device(args.device)
    if not prime:
        return 1

    type_filter = args.type.lower() if args.type else "all"

    try:
        with prime:
            items = prime.list_content()
    except PermissionError:
        print(f"Error: Permiso denegado al abrir {prime.hidraw_path}.", file=sys.stderr)
        return 2
    except Exception as e:
        print(f"Error al listar contenido de la calculadora: {e}", file=sys.stderr)
        return 3

    # Filter items
    if type_filter in ("note", "notes"):
        filtered = [it for it in items if it.file_type == PrimeFileType.NOTE]
    elif type_filter in ("prgm", "prgms", "programs", "progs"):
        filtered = [it for it in items if it.file_type == PrimeFileType.PRGM]
    elif type_filter in ("app", "apps"):
        filtered = [it for it in items if it.file_type == PrimeFileType.APP]
    else:
        filtered = items

    if not filtered:
        print(f"No se encontraron elementos de tipo '{type_filter}'.")
        return 0

    print(f"{'TIPO':<10} {'NOMBRE':<30} {'TAMAÑO (bytes)':>15}")
    print("-" * 58)
    for it in filtered:
        print(f"{it.type_name:<10} {it.name:<30} {it.size:>15}")
    print("-" * 58)
    print(f"Total: {len(filtered)} elemento(s)")

    return 0


def cmd_get_note(args: argparse.Namespace) -> int:
    """Retrieve and display or save a note from the HP Prime."""
    prime = _get_target_device(args.device)
    if not prime:
        return 1

    try:
        with prime:
            entry = prime.get_file(args.name, file_type=PrimeFileType.NOTE)
    except PermissionError:
        print(f"Error: Permiso denegado al abrir {prime.hidraw_path}.", file=sys.stderr)
        return 2
    except Exception as e:
        print(f"Error al leer la nota: {e}", file=sys.stderr)
        return 3

    if not entry:
        print(f"Error: No se encontró la nota '{args.name}' en la calculadora.", file=sys.stderr)
        return 1

    text = entry.get_text_content()

    if args.output:
        out_path = Path(args.output)
        out_path.write_text(text, encoding="utf-8")
        print(f"Nota '{args.name}' guardada con éxito en {out_path}.")
    else:
        print(text)

    return 0


def cmd_delete_note(args: argparse.Namespace) -> int:
    """Delete/clear a note from the HP Prime memory."""
    prime = _get_target_device(args.device)
    if not prime:
        return 1

    try:
        with prime:
            prime.delete_file(args.name, file_type=PrimeFileType.NOTE)
            print(f"Nota '{args.name}' vaciada/eliminada en {prime.hidraw_path}.")
            print("Aviso: El protocolo Prime vacía el contenido de la nota.")
    except PermissionError:
        print(f"Error: Permiso denegado al abrir {prime.hidraw_path}.", file=sys.stderr)
        return 2
    except Exception as e:
        print(f"Error al eliminar la nota: {e}", file=sys.stderr)
        return 3

    return 0


def cmd_info(args: argparse.Namespace) -> int:
    """Execute the info command to display calculator status."""
    devs = find_prime_devices()

    if not devs:
        print("Error: No se encontró ninguna calculadora HP Prime conectada.", file=sys.stderr)
        print("Comprueba la conexión USB y los permisos sobre /dev/hidraw*", file=sys.stderr)
        return 1

    # Filter by specific node if specified
    if args.device:
        target_dev = next((d for d in devs if d.hidraw_path == args.device), None)
        if not target_dev:
            print(f"Error: Dispositivo especificado {args.device} no coincide con una HP Prime.", file=sys.stderr)
            return 1
        devs = [target_dev]

    for d in devs:
        print("==================================================")
        print(f"Dispositivo detectado: {d.model_name}")
        print(f"  Nodo de dispositivo : {d.hidraw_path}")
        print(f"  USB VID:PID         : 0x{d.vid:04X}:0x{d.pid:04X}")
        if d.product_string:
            print(f"  Producto USB        : {d.product_string}")
        if d.manufacturer_string:
            print(f"  Fabricante          : {d.manufacturer_string}")

        try:
            with PrimeDevice(d.hidraw_path, model_hint=d.model_name) as prime:
                # Optional check ready
                try:
                    prime.check_ready()
                except Exception:
                    pass

                info = prime.get_info()
                print("--------------------------------------------------")
                print(f"  Número de serie     : {info.serial or 'N/A'}")
                print(f"  Versión de Firmware : {info.firmware or 'N/A'}")
                print(f"  Número de Build     : {info.build}")
                if info.raw_header:
                    print(f"  Identificador STAR  : {info.raw_header}")
        except PermissionError:
            print(f"  Error: Permiso denegado al abrir {d.hidraw_path}.", file=sys.stderr)
            print("  Asegúrate de tener permisos rw o regla udev configurada.", file=sys.stderr)
            return 2
        except Exception as e:
            print(f"  Error comunicando con la calculadora: {e}", file=sys.stderr)
            return 3

    print("==================================================")
    return 0


def main(argv: list[str] | None = None) -> int:
    """Main CLI entrypoint."""
    parser = argparse.ArgumentParser(
        prog="myhp",
        description="Herramienta de comunicación con calculadoras HP Prime (G1 / G2)",
    )
    parser.add_argument(
        "-d", "--device",
        help="Ruta explícita al nodo hidraw (ej: /dev/hidraw1)",
        default=None,
    )

    subparsers = parser.add_subparsers(dest="command", help="Comandos disponibles")

    # Command: info
    info_parser = subparsers.add_parser("info", help="Muestra información del modelo, firmware y serie")
    info_parser.set_defaults(func=cmd_info)

    # Command: send
    send_parser = subparsers.add_parser("send", help="Envía archivos (notas, programas) a la calculadora")
    send_subparsers = send_parser.add_subparsers(dest="subcommand", help="Tipo de elemento a enviar")

    # Command: send note
    note_parser = send_subparsers.add_parser("note", help="Envía una nota a la app de Notas")
    note_parser.add_argument("file", help="Ruta al archivo de texto a enviar como nota")
    note_parser.add_argument("-n", "--name", help="Nombre de la nota en la calculadora (opcional)", default=None)
    note_parser.set_defaults(func=cmd_send_note)

    # Command: send prgm
    prgm_parser = send_subparsers.add_parser("prgm", help="Envía un programa PPL o script MicroPython")
    prgm_parser.add_argument("file", help="Ruta al archivo (.hpprgm, .py o .txt)")
    prgm_parser.add_argument("-n", "--name", help="Nombre del programa en la calculadora (opcional)", default=None)
    prgm_parser.set_defaults(func=cmd_send_prgm)

    # Command: send image (PNG converted to a PPL viewer)
    image_parser = send_subparsers.add_parser("image", help="Convierte un PNG en visor PPL o aplicación y lo envía")
    image_parser.add_argument("file", help="Ruta a la imagen PNG")
    image_parser.add_argument("-n", "--name", help="Nombre del programa (opcional)", default=None)
    image_parser.add_argument("--width", type=int, default=160, help="Ancho máximo en píxeles (1–320)")
    image_parser.add_argument("--height", type=int, default=120, help="Alto máximo en píxeles (1–240)")
    image_parser.add_argument("--app", action="store_true", help="Instala el visor como aplicación en Apps")
    image_parser.add_argument("--output", help="Carpeta donde guardar el paquete .hpappdir (opcional)")
    image_parser.set_defaults(func=cmd_send_image)

    # Command: send gallery (Native Gallery application)
    gallery_parser = send_subparsers.add_parser(
        "gallery",
        help="Crea y envía una aplicación de Galería nativa con una o varias imágenes (PNG/JPG/BMP)",
    )
    gallery_parser.add_argument("name", help="Nombre de la aplicación de galería en la calculadora")
    gallery_parser.add_argument(
        "images",
        nargs="+",
        help="Uno o más archivos o directorios de imágenes (.png, .jpg, .jpeg, .bmp)",
    )
    gallery_parser.add_argument(
        "--max-pixels",
        type=int,
        default=SAFE_MAX_PIXELS,
        help=f"Límite máximo de píxeles por imagen (default: {SAFE_MAX_PIXELS})",
    )
    gallery_parser.add_argument(
        "--no-limit",
        action="store_true",
        help="Desactiva el reescalado automático de seguridad",
    )
    gallery_parser.add_argument("--icon", help="Ruta a un archivo PNG opcional para el icono de la app", default=None)
    gallery_parser.add_argument("-o", "--output", help="Carpeta donde guardar el paquete .hpappdir generado (opcional)", default=None)
    gallery_parser.set_defaults(func=cmd_send_gallery)

    # Command: send pdf (Render PDFs and send as Native Gallery application)
    pdf_parser = send_subparsers.add_parser(
        "pdf",
        help="Convierte uno o más PDFs a PNG optimizado y los envía como aplicación de Galería",
    )
    pdf_parser.add_argument("name", help="Nombre de la aplicación en la calculadora")
    pdf_parser.add_argument("pdfs", nargs="+", help="Uno o más archivos PDF de entrada")
    pdf_parser.add_argument(
        "--dpi",
        type=int,
        default=DEFAULT_PDF_DPI,
        help=f"Resolución de renderizado en DPI (default: {DEFAULT_PDF_DPI})",
    )
    pdf_parser.add_argument(
        "--max-pixels",
        type=int,
        default=SAFE_MAX_PIXELS,
        help=f"Límite máximo de píxeles por página (default: {SAFE_MAX_PIXELS})",
    )
    pdf_parser.add_argument(
        "--no-limit",
        action="store_true",
        help="Desactiva el reescalado de seguridad por límite de píxeles",
    )
    pdf_parser.add_argument(
        "--color",
        action="store_true",
        help="Mantiene color RGB en lugar de escala de grises",
    )
    pdf_parser.add_argument(
        "--no-trim",
        action="store_true",
        help="Desactiva el recorte automático de márgenes blancos",
    )
    pdf_parser.add_argument("--icon", help="Ruta a un archivo PNG opcional para el icono de la app", default=None)
    pdf_parser.add_argument("-o", "--output", help="Carpeta donde guardar el paquete .hpappdir generado (opcional)", default=None)
    pdf_parser.add_argument(
        "-d", "--device",
        default=argparse.SUPPRESS,
        help="Ruta explícita al nodo hidraw (ej: /dev/hidraw1)",
    )
    pdf_parser.set_defaults(func=cmd_send_pdf)

    # Command: list
    list_parser = subparsers.add_parser("list", help="Lista objetos almacenados en la memoria de la calculadora")
    list_parser.add_argument(
        "type",
        nargs="?",
        choices=["notes", "prgms", "apps", "all"],
        default="all",
        help="Tipo de elementos a listar (notes, prgms, apps, all)",
    )
    list_parser.set_defaults(func=cmd_list)

    # Command: get
    get_parser = subparsers.add_parser("get", help="Obtiene y muestra o descarga un archivo de la calculadora")
    get_subparsers = get_parser.add_subparsers(dest="subcommand", help="Tipo de elemento a obtener")

    # Command: get note
    get_note_parser = get_subparsers.add_parser("note", help="Obtiene el contenido de una nota")
    get_note_parser.add_argument("name", help="Nombre de la nota en la calculadora")
    get_note_parser.add_argument("-o", "--output", help="Ruta al archivo de salida donde guardar la nota", default=None)
    get_note_parser.set_defaults(func=cmd_get_note)

    # Command: delete
    del_parser = subparsers.add_parser("delete", help="Elimina/vacía un elemento en la memoria de la calculadora")
    del_subparsers = del_parser.add_subparsers(dest="subcommand", help="Tipo de elemento a eliminar")

    # Command: delete note
    del_note_parser = del_subparsers.add_parser("note", help="Elimina/vacía una nota")
    del_note_parser.add_argument("name", help="Nombre de la nota a eliminar")
    del_note_parser.set_defaults(func=cmd_delete_note)

    args = parser.parse_args(argv)

    if not args.command:
        parser.print_help()
        return 1

    if args.command == "send" and not getattr(args, "subcommand", None):
        send_parser.print_help()
        return 1

    if args.command == "get" and not getattr(args, "subcommand", None):
        get_parser.print_help()
        return 1

    if args.command == "delete" and not getattr(args, "subcommand", None):
        del_parser.print_help()
        return 1

    return args.func(args)



if __name__ == "__main__":
    sys.exit(main())
