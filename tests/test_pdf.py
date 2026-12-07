"""Unit tests for PDF-to-Gallery conversion, hybrid backends, and pixel safeguards."""

from __future__ import annotations

import struct
import tempfile
import unittest
import zlib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from myhp.apps import build_app_packet
from myhp.cli import main
from myhp.images import encode_png, image_dimensions
from myhp.pdf import (
    DEFAULT_PDF_DPI,
    SAFE_MAX_PIXELS,
    _detect_backend,
    enforce_image_pixel_limit,
    render_pdfs_to_images,
)


def _make_png_file(path: Path, width: int, height: int, gray: bool = True) -> None:
    if gray:
        row = bytes([0]) + bytes([200] * width)
        data = encode_png(width, height, [row] * height, color_type=0)
    else:
        row = bytes([0]) + bytes([10, 20, 30] * width)
        data = encode_png(width, height, [row] * height, color_type=2)
    path.write_bytes(data)


class _FakePilImage:
    class Resampling:
        LANCZOS = 1

    def __init__(self, width: int, height: int, mode: str = "RGB"):
        self.size = (width, height)
        self.mode = mode

    def convert(self, mode: str) -> "_FakePilImage":
        return _FakePilImage(self.size[0], self.size[1], mode=mode)

    def crop(self, bbox: tuple[int, int, int, int]) -> "_FakePilImage":
        return _FakePilImage(max(1, bbox[2] - bbox[0]), max(1, bbox[3] - bbox[1]), mode=self.mode)

    def resize(self, size: tuple[int, int], resample=None) -> "_FakePilImage":
        return _FakePilImage(size[0], size[1], mode=self.mode)

    def point(self, fn) -> "_FakePilImage":
        return self

    def getbbox(self) -> tuple[int, int, int, int]:
        return (10, 10, max(11, self.size[0] - 10), max(11, self.size[1] - 10))

    def save(self, out_path: Path, format: str = "PNG", optimize: bool = True) -> None:
        _make_png_file(Path(out_path), self.size[0], self.size[1], gray=(self.mode == "L"))


class _FakeImageModule:
    Resampling = _FakePilImage.Resampling

    @staticmethod
    def new(mode: str, size: tuple[int, int], color) -> _FakePilImage:
        return _FakePilImage(size[0], size[1], mode=mode)


class _FakeImageChops:
    @staticmethod
    def difference(a: _FakePilImage, b: _FakePilImage) -> _FakePilImage:
        return _FakePilImage(a.size[0], a.size[1], mode=a.mode)


class _FakeImageOps:
    @staticmethod
    def expand(img: _FakePilImage, border: int = 0, fill=0) -> _FakePilImage:
        return _FakePilImage(img.size[0] + 2 * border, img.size[1] + 2 * border, mode=img.mode)


class _FakePdfPage:
    def __init__(self, width: int, height: int):
        self.width = width
        self.height = height

    def render(self, scale: float = 1.0):
        return SimpleNamespace(to_pil=lambda: _FakePilImage(self.width, self.height))


class _FakePdfDocument:
    def __init__(self, pages: list[tuple[int, int]]):
        self._pages = [_FakePdfPage(w, h) for w, h in pages]

    def __len__(self) -> int:
        return len(self._pages)

    def __getitem__(self, idx: int) -> _FakePdfPage:
        return self._pages[idx]


class TestPdfSupport(unittest.TestCase):
    def test_backend_detection_priority_and_error(self):
        fake_py = (object(), object(), object(), object())
        with patch("myhp.pdf._import_python_backend", return_value=fake_py), \
             patch("myhp.pdf.shutil.which", return_value="/usr/bin/pdftoppm"):
            self.assertEqual(_detect_backend("auto"), "python")

        with patch("myhp.pdf._import_python_backend", return_value=None), \
             patch("myhp.pdf.shutil.which", return_value="/usr/bin/pdftoppm"):
            self.assertEqual(_detect_backend("auto"), "system")

        with patch("myhp.pdf._import_python_backend", return_value=None), \
             patch("myhp.pdf.shutil.which", return_value=None):
            with self.assertRaises(RuntimeError) as ctx:
                _detect_backend("auto")
            self.assertIn("myhp[pdf]", str(ctx.exception))
            self.assertIn("pdftoppm", str(ctx.exception))

    def test_single_and_multi_pdf_naming_and_pixel_guard(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            pdf1 = tmp / "doc1.pdf"
            pdf2 = tmp / "doc2.pdf"
            pdf1.write_bytes(b"%PDF-1.4\n")
            pdf2.write_bytes(b"%PDF-1.4\n")

            fake_pypdfium = SimpleNamespace(
                PdfDocument=lambda path: _FakePdfDocument(
                    [(2000, 2000), (800, 1000)] if str(path).endswith("doc1.pdf") else [(600, 900)]
                )
            )
            fake_backend = (fake_pypdfium, _FakeImageModule, _FakeImageChops, _FakeImageOps)

            # 1) Single PDF with pixel guard enabled
            out1 = tmp / "out1"
            with patch("myhp.pdf._import_python_backend", return_value=fake_backend):
                res1 = render_pdfs_to_images([pdf1], out1, dpi=100, max_pixels=1_000_000, trim=False)
            self.assertEqual(res1.backend, "python")
            self.assertEqual(res1.page_count, 2)
            self.assertEqual([p.name for p in res1.image_paths], ["p01.png", "p02.png"])
            self.assertEqual(res1.downscaled_count, 1)
            dims_p1 = image_dimensions(out1 / "p01.png")
            self.assertIsNotNone(dims_p1)
            self.assertLessEqual(dims_p1[0] * dims_p1[1], 1_000_000)

            # 2) Multiple PDFs -> 01_p01.png.. + no-limit keeps 2000x2000
            out2 = tmp / "out2"
            with patch("myhp.pdf._import_python_backend", return_value=fake_backend):
                res2 = render_pdfs_to_images([pdf1, pdf2], out2, dpi=100, max_pixels=None, trim=False)
            self.assertEqual([p.name for p in res2.image_paths], ["01_p01.png", "01_p02.png", "02_p01.png"])
            self.assertEqual(res2.downscaled_count, 0)
            self.assertEqual(image_dimensions(out2 / "01_p01.png"), (2000, 2000))

    def test_system_backend_renders_and_enforces_limit(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            pdf = tmp / "exam.pdf"
            pdf.write_bytes(b"%PDF-1.4\n")
            out_dir = tmp / "out_sys"

            def fake_run(cmd, check=True, capture_output=True, text=True):
                # pdftoppm writes page-01.png .. page-10.png into raw_dir
                prefix = Path(cmd[-1])
                for idx in range(1, 11):
                    w, h = (1400, 1400) if idx == 1 else (700, 900)
                    _make_png_file(prefix.parent / f"page-{idx:02d}.png", w, h, gray=True)
                return SimpleNamespace(returncode=0)

            with patch("myhp.pdf._import_python_backend", return_value=None), \
                 patch("myhp.pdf.shutil.which", side_effect=lambda name: "/usr/bin/pdftoppm" if name == "pdftoppm" else None), \
                 patch("myhp.pdf.subprocess.run", side_effect=fake_run):
                res = render_pdfs_to_images([pdf], out_dir, dpi=100, max_pixels=1_000_000, trim=False)

            self.assertEqual(res.backend, "system")
            self.assertEqual(res.page_count, 10)
            self.assertEqual(res.image_paths[0].name, "p01.png")
            self.assertEqual(res.image_paths[-1].name, "p10.png")
            self.assertEqual(res.downscaled_count, 1)
            dims_p1 = image_dimensions(out_dir / "p01.png")
            self.assertIsNotNone(dims_p1)
            self.assertLessEqual(dims_p1[0] * dims_p1[1], 1_000_000)

    def test_enforce_image_pixel_limit_pure_python_and_cli_gallery(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            big_png = tmp / "giant.png"
            _make_png_file(big_png, 200, 200, gray=True)  # 40,000 px
            work = tmp / "work"

            with patch("myhp.pdf._import_pillow", return_value=None), \
                 patch("myhp.pdf._find_magick", return_value=None):
                paths, downscaled = enforce_image_pixel_limit([big_png], work, max_pixels=10_000)
            self.assertEqual(downscaled, 1)
            dims = image_dimensions(paths[0])
            self.assertIsNotNone(dims)
            self.assertLessEqual(dims[0] * dims[1], 10_000)

            # CLI send gallery --max-pixels offline
            out_dir = tmp / "gal_out"
            with patch("myhp.cli.find_prime_devices", return_value=[]), \
                 patch("myhp.pdf._import_pillow", return_value=None), \
                 patch("myhp.pdf._find_magick", return_value=None):
                rc = main(["send", "gallery", "BIGGAL", str(big_png), "--max-pixels", "10000", "--output", str(out_dir)])
            self.assertEqual(rc, 0)
            packaged_dims = image_dimensions(out_dir / "BIGGAL.hpappdir" / "giant.png")
            self.assertIsNotNone(packaged_dims)
            self.assertLessEqual(packaged_dims[0] * packaged_dims[1], 10_000)

            # CLI send gallery --no-limit preserves 200x200
            out_dir_nolim = tmp / "gal_out_nolim"
            with patch("myhp.cli.find_prime_devices", return_value=[]):
                rc2 = main(["send", "gallery", "BIGGAL2", str(big_png), "--max-pixels", "10000", "--no-limit", "--output", str(out_dir_nolim)])
            self.assertEqual(rc2, 0)
            self.assertEqual(image_dimensions(out_dir_nolim / "BIGGAL2.hpappdir" / "giant.png"), (200, 200))

    def test_cli_send_pdf_offline_and_flags(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            pdf = tmp / "examen.pdf"
            pdf.write_bytes(b"%PDF-1.4\n")
            out_dir = tmp / "out_cli"

            captured = {}

            def fake_render(pdf_paths, output_dir, dpi, max_pixels, color, trim):
                captured.update(
                    dpi=dpi,
                    max_pixels=max_pixels,
                    color=color,
                    trim=trim,
                    pdfs=[str(p) for p in pdf_paths],
                )
                p1 = Path(output_dir) / "p01.png"
                p2 = Path(output_dir) / "p02.png"
                _make_png_file(p1, 700, 900, gray=not color)
                _make_png_file(p2, 700, 900, gray=not color)
                from myhp.pdf import PdfRenderResult
                return PdfRenderResult(
                    image_paths=[p1, p2],
                    page_count=2,
                    backend="python",
                    max_width=700,
                    max_height=900,
                    downscaled_count=0,
                )

            with patch("myhp.cli.render_pdfs_to_images", side_effect=fake_render), \
                 patch("myhp.cli.find_prime_devices", return_value=[]):
                rc = main(["send", "pdf", "PC4_23_1A", str(pdf), "--output", str(out_dir)])
            self.assertEqual(rc, 0)
            self.assertEqual(captured["dpi"], DEFAULT_PDF_DPI)
            self.assertEqual(captured["max_pixels"], SAFE_MAX_PIXELS)
            self.assertFalse(captured["color"])
            self.assertTrue(captured["trim"])

            app_dir = out_dir / "PC4_23_1A.hpappdir"
            self.assertTrue((app_dir / "p01.png").is_file())
            self.assertTrue((app_dir / "p02.png").is_file())
            pkt = build_app_packet("PC4_23_1A", app_dir)
            self.assertEqual(pkt[:2], b"\xF7\x03")

            # Custom flags: --dpi 125 --color --no-trim --no-limit
            with patch("myhp.cli.render_pdfs_to_images", side_effect=fake_render), \
                 patch("myhp.cli.find_prime_devices", return_value=[]):
                rc2 = main([
                    "send", "pdf", "PC4_CUSTOM", str(pdf),
                    "--dpi", "125", "--color", "--no-trim", "--no-limit",
                    "-o", str(out_dir),
                ])
            self.assertEqual(rc2, 0)
            self.assertEqual(captured["dpi"], 125)
            self.assertIsNone(captured["max_pixels"])
            self.assertTrue(captured["color"])
            self.assertFalse(captured["trim"])


if __name__ == "__main__":
    unittest.main()
