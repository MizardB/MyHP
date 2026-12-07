"""PDF-to-PNG rendering and HP Prime pixel-limit safeguards."""

from __future__ import annotations

import math
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

from myhp.apps import collect_gallery_images
from myhp.images import image_dimensions, resize_png_bytes

DEFAULT_PDF_DPI = 100
SAFE_MAX_PIXELS = 1_150_000


@dataclass
class PdfRenderResult:
    """Result summary for rendered PDF pages."""

    image_paths: list[Path]
    page_count: int
    backend: str
    max_width: int
    max_height: int
    downscaled_count: int


def _import_python_backend():
    """Return (pypdfium2, Image, ImageChops, ImageOps) if installed, else None."""
    try:
        import pypdfium2
        from PIL import Image, ImageChops, ImageOps

        return pypdfium2, Image, ImageChops, ImageOps
    except ImportError:
        return None


def _import_pillow():
    """Return PIL.Image if installed, else None."""
    try:
        from PIL import Image

        return Image
    except ImportError:
        return None


def _find_magick() -> str | None:
    """Locate ImageMagick binary in PATH if installed."""
    return shutil.which("magick") or shutil.which("convert")


def _detect_backend(backend: str = "auto") -> str:
    """Select an available PDF rendering backend ('python' or 'system')."""
    if backend not in ("auto", "python", "system"):
        raise ValueError(f"Backend PDF no reconocido: {backend}")

    if backend in ("auto", "python") and _import_python_backend() is not None:
        return "python"

    if backend in ("auto", "system") and shutil.which("pdftoppm"):
        return "system"

    if backend == "python":
        raise RuntimeError(
            "El backend Python de PDF requiere 'pypdfium2' y 'pillow'. "
            'Instálalos con: pip install "myhp[pdf]"'
        )
    if backend == "system":
        raise RuntimeError(
            "El backend del sistema requiere 'pdftoppm' (poppler-utils) en PATH."
        )

    raise RuntimeError(
        "No se encontró ningún motor de conversión PDF disponible.\n"
        'Instala los extras opcionales: pip install "myhp[pdf]"\n'
        "o instala las herramientas del sistema: poppler-utils (pdftoppm) e imagemagick (magick)."
    )


def _scaled_dimensions(width: int, height: int, max_pixels: int) -> tuple[int, int]:
    """Compute proportional (new_w, new_h) guaranteeing new_w * new_h <= max_pixels."""
    scale = math.sqrt(max_pixels / (width * height))
    new_w = max(1, int(width * scale))
    new_h = max(1, int(height * scale))
    return new_w, new_h


def _page_filename(
    pdf_index: int,
    total_pdfs: int,
    page_index: int,
    total_pages: int,
) -> str:
    """Build lexicographically sortable PNG filename compatible with Gallery.hpp sort()."""
    page_pad = max(2, len(str(total_pages)))
    if total_pdfs == 1:
        return f"p{page_index:0{page_pad}d}.png"
    pdf_pad = max(2, len(str(total_pdfs)))
    return f"{pdf_index:0{pdf_pad}d}_p{page_index:0{page_pad}d}.png"


def _render_with_python(
    pdf_paths: list[Path],
    output_dir: Path,
    dpi: int,
    max_pixels: int | None,
    color: bool,
    trim: bool,
) -> tuple[list[Path], int, int, int]:
    pypdfium2, Image, ImageChops, ImageOps = _import_python_backend()
    resample = getattr(getattr(Image, "Resampling", Image), "LANCZOS", getattr(Image, "BICUBIC", 3))
    scale = dpi / 72.0

    image_paths: list[Path] = []
    max_w = 0
    max_h = 0
    downscaled_count = 0
    total_pdfs = len(pdf_paths)

    for pdf_idx, pdf_path in enumerate(pdf_paths, start=1):
        doc = pypdfium2.PdfDocument(str(pdf_path))
        try:
            total_pages = len(doc)
            for page_idx in range(total_pages):
                page = doc[page_idx]
                bitmap = page.render(scale=scale)
                img = bitmap.to_pil()
                if color:
                    img = img.convert("RGB")
                    bg_color: int | tuple[int, int, int] = (255, 255, 255)
                else:
                    img = img.convert("L")
                    bg_color = 255

                if trim:
                    diff = ImageChops.difference(img, Image.new(img.mode, img.size, bg_color))
                    mask = diff.convert("L").point(lambda v: 255 if v > 5 else 0)
                    bbox = mask.getbbox()
                    if bbox:
                        img = ImageOps.expand(img.crop(bbox), border=10, fill=bg_color)

                w, h = img.size
                if max_pixels is not None and w * h > max_pixels:
                    new_w, new_h = _scaled_dimensions(w, h, max_pixels)
                    img = img.resize((new_w, new_h), resample)
                    w, h = img.size
                    downscaled_count += 1

                out_name = _page_filename(pdf_idx, total_pdfs, page_idx + 1, total_pages)
                out_path = output_dir / out_name
                img.save(out_path, format="PNG", optimize=True)
                image_paths.append(out_path)
                max_w = max(max_w, w)
                max_h = max(max_h, h)
        finally:
            close_fn = getattr(doc, "close", None)
            if callable(close_fn):
                close_fn()

    return image_paths, max_w, max_h, downscaled_count


def _page_sort_key(path: Path) -> int:
    stem = path.stem
    suffix = stem.rsplit("-", 1)[-1]
    return int(suffix) if suffix.isdigit() else 0


def _render_with_system(
    pdf_paths: list[Path],
    output_dir: Path,
    dpi: int,
    max_pixels: int | None,
    color: bool,
    trim: bool,
) -> tuple[list[Path], int, int, int]:
    pdftoppm_bin = shutil.which("pdftoppm")
    if not pdftoppm_bin:
        raise RuntimeError("No se encontró 'pdftoppm' en PATH.")
    magick_bin = _find_magick()
    color_type = "2" if color else "0"

    image_paths: list[Path] = []
    max_w = 0
    max_h = 0
    downscaled_count = 0
    total_pdfs = len(pdf_paths)

    with tempfile.TemporaryDirectory() as raw_root:
        for pdf_idx, pdf_path in enumerate(pdf_paths, start=1):
            raw_dir = Path(raw_root) / f"pdf_{pdf_idx}"
            raw_dir.mkdir(parents=True, exist_ok=True)
            cmd = [pdftoppm_bin, "-png"]
            if not color:
                cmd.append("-gray")
            cmd.extend(["-r", str(dpi), str(pdf_path), str(raw_dir / "page")])
            subprocess.run(cmd, check=True, capture_output=True, text=True)

            raw_pages = sorted(raw_dir.glob("page-*.png"), key=_page_sort_key)
            total_pages = len(raw_pages)
            for page_idx, raw_page in enumerate(raw_pages, start=1):
                out_name = _page_filename(pdf_idx, total_pdfs, page_idx, total_pages)
                out_path = output_dir / out_name

                if magick_bin:
                    m_cmd = [magick_bin, str(raw_page)]
                    if trim:
                        m_cmd.extend(["-fuzz", "2%", "-trim", "+repage", "-bordercolor", "white", "-border", "10"])
                    m_cmd.extend([
                        "-strip",
                        "-interlace", "none",
                        "-define", "png:bit-depth=8",
                        "-define", f"png:color-type={color_type}",
                        str(out_path),
                    ])
                    subprocess.run(m_cmd, check=True, capture_output=True, text=True)
                else:
                    shutil.copy2(raw_page, out_path)

                dims = image_dimensions(out_path)
                if dims is not None:
                    w, h = dims
                    if max_pixels is not None and w * h > max_pixels:
                        new_w, new_h = _scaled_dimensions(w, h, max_pixels)
                        if magick_bin:
                            r_cmd = [
                                magick_bin,
                                str(out_path),
                                "-resize", f"{new_w}x{new_h}!",
                                "-strip",
                                "-interlace", "none",
                                "-define", "png:bit-depth=8",
                                "-define", f"png:color-type={color_type}",
                                str(out_path),
                            ]
                            subprocess.run(r_cmd, check=True, capture_output=True, text=True)
                        else:
                            out_path.write_bytes(resize_png_bytes(out_path.read_bytes(), new_w, new_h))
                        downscaled_count += 1
                        dims = image_dimensions(out_path)
                        if dims is not None:
                            w, h = dims
                    max_w = max(max_w, w)
                    max_h = max(max_h, h)

                image_paths.append(out_path)

    return image_paths, max_w, max_h, downscaled_count


def render_pdfs_to_images(
    pdf_paths: Sequence[str | Path],
    output_dir: str | Path,
    dpi: int = DEFAULT_PDF_DPI,
    max_pixels: int | None = SAFE_MAX_PIXELS,
    color: bool = False,
    trim: bool = True,
    backend: str = "auto",
) -> PdfRenderResult:
    """Render one or more PDFs into sorted, HP Prime-safe PNG images."""
    if dpi <= 0:
        raise ValueError("El valor de --dpi debe ser mayor que 0")
    if max_pixels is not None and max_pixels <= 0:
        raise ValueError("El límite --max-pixels debe ser mayor que 0")
    if not pdf_paths:
        raise ValueError("Se requiere al menos un archivo PDF")

    resolved_pdfs: list[Path] = []
    for item in pdf_paths:
        pdf_path = Path(item)
        if not pdf_path.is_file():
            raise FileNotFoundError(f"No existe el archivo PDF: '{pdf_path}'")
        resolved_pdfs.append(pdf_path)

    selected_backend = _detect_backend(backend)
    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    if selected_backend == "python":
        image_paths, max_w, max_h, downscaled = _render_with_python(
            resolved_pdfs, out_dir, dpi, max_pixels, color, trim
        )
    else:
        image_paths, max_w, max_h, downscaled = _render_with_system(
            resolved_pdfs, out_dir, dpi, max_pixels, color, trim
        )

    return PdfRenderResult(
        image_paths=image_paths,
        page_count=len(image_paths),
        backend=selected_backend,
        max_width=max_w,
        max_height=max_h,
        downscaled_count=downscaled,
    )


def enforce_image_pixel_limit(
    images_input: str | Path | list[str | Path],
    work_dir: str | Path,
    max_pixels: int | None = SAFE_MAX_PIXELS,
) -> tuple[list[Path], int]:
    """Ensure gallery images stay within max_pixels, downscaling copies into work_dir if needed."""
    collected = collect_gallery_images(images_input)
    if max_pixels is None:
        return collected, 0
    if max_pixels <= 0:
        raise ValueError("El límite --max-pixels debe ser mayor que 0")

    work_path = Path(work_dir)
    pil_image = _import_pillow()
    magick_bin = _find_magick()

    result_paths: list[Path] = []
    downscaled_count = 0

    for idx, img_path in enumerate(collected):
        dims = image_dimensions(img_path)
        if dims is None and pil_image is not None:
            try:
                with pil_image.open(img_path) as im:
                    dims = im.size
            except Exception:
                dims = None

        if dims is None or dims[0] * dims[1] <= max_pixels:
            result_paths.append(img_path)
            continue

        new_w, new_h = _scaled_dimensions(dims[0], dims[1], max_pixels)
        dest_dir = work_path if not (work_path / img_path.name).exists() else work_path / f"img_{idx:03d}"
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / img_path.name

        if pil_image is not None:
            resample = getattr(getattr(pil_image, "Resampling", pil_image), "LANCZOS", getattr(pil_image, "BICUBIC", 3))
            with pil_image.open(img_path) as im:
                resized = im.resize((new_w, new_h), resample)
                resized.save(dest)
            result_paths.append(dest)
            downscaled_count += 1
        elif magick_bin:
            subprocess.run(
                [magick_bin, str(img_path), "-resize", f"{new_w}x{new_h}!", "-interlace", "none", str(dest)],
                check=True,
                capture_output=True,
                text=True,
            )
            result_paths.append(dest)
            downscaled_count += 1
        elif img_path.suffix.lower() == ".png":
            try:
                dest.write_bytes(resize_png_bytes(img_path.read_bytes(), new_w, new_h))
                result_paths.append(dest)
                downscaled_count += 1
            except Exception as exc:
                print(
                    f"Aviso: no se pudo reescalar '{img_path.name}' ({dims[0]}×{dims[1]} > {max_pixels} px): {exc}",
                    file=sys.stderr,
                )
                result_paths.append(img_path)
        else:
            print(
                f"Aviso: '{img_path.name}' ({dims[0]}×{dims[1]} px) supera {max_pixels} px, "
                "pero no hay Pillow ni ImageMagick para reescalar JPG/BMP; se enviará sin cambios.",
                file=sys.stderr,
            )
            result_paths.append(img_path)

    return result_paths, downscaled_count
