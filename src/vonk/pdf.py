"""PDF download, sha256 and `pdftotext -layout` text extraction, with an OCR fallback.

OCR text of an image-only PDF is never extracted from: it only serves as a weak guard on
the vision transcript (``vonk.vision``), which reads the pages rendered by ``render_pages``.
"""

from __future__ import annotations

import hashlib
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

import httpx

from vonk.ingest import ALLOWED_HOSTS, check_url, describe_http_error

MAX_PDF_BYTES = 25 * 1024 * 1024
"""Upper bound for one vonk PDF; Canva exports are a few MB at most."""

DOWNLOAD_TIMEOUT = 60.0
PDFTOTEXT_TIMEOUT = 60.0
OCR_TIMEOUT = 120.0
OCR_LONG_EDGE = 3508
"""Long edge in px of a page rendered for OCR: A4 at 300 dpi. Image-only vonks are low-res
JPEG exports; tesseract needs them upscaled to read them. A fixed size and not a dpi, because
the declared page size is not to be trusted: ImageMagick made an A4 poster of 1240x1754 pt,
which took pdftoppm 304 MB at 300 dpi and 82 MB at this size (2026-12-23)."""
OCR_LANG = "nld"
OCR_PSM = "11"
"""Sparse text: posters scatter words over the page instead of writing lines."""
RENDER_DPI = 150
"""Resolution of the page images sent to the vision model."""
RENDER_TIMEOUT = 120.0


class PdfError(RuntimeError):
    """Download or text extraction of a PDF failed."""


class EmptyPdfError(PdfError):
    """The PDF has no text layer and OCR found no text either."""

    def __init__(self, message: str, sha256: str | None = None, data: bytes = b"") -> None:
        super().__init__(message)
        self.sha256 = sha256
        """sha256 of the downloaded PDF, so the vision path can still take it."""
        self.data = data
        """The PDF itself, for a vision transcription in the poll (Claude fallback)."""


@dataclass(frozen=True, slots=True)
class PdfText:
    """A downloaded PDF: its sha256 (hex) and its ``pdftotext -layout`` (or OCR) output."""

    sha256: str
    text: str
    ocr: bool = False
    data: bytes = field(default=b"", repr=False)
    """The PDF bytes of an image-only PDF (for a vision transcription in the poll)."""


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def download(
    client: httpx.Client,
    url: str,
    *,
    max_bytes: int = MAX_PDF_BYTES,
    timeout: float = DOWNLOAD_TIMEOUT,
    allowed_hosts: frozenset[str] = ALLOWED_HOSTS,
) -> bytes:
    """Stream ``url`` into memory, aborting once more than ``max_bytes`` arrive.

    Only https URLs on ``allowed_hosts`` are fetched; redirect hops are checked by the
    client's ``host_guard`` hook. Errors name the host and status only.
    """
    try:
        check_url(url, allowed_hosts)
        host = httpx.URL(url).host
        with client.stream("GET", url, timeout=timeout, follow_redirects=True) as resp:
            resp.raise_for_status()
            declared = resp.headers.get("Content-Length")
            if declared and declared.isdigit() and int(declared) > max_bytes:
                raise PdfError(f"{host}: Content-Length {declared} exceeds {max_bytes} bytes")
            chunks: list[bytes] = []
            size = 0
            for chunk in resp.iter_bytes():
                size += len(chunk)
                if size > max_bytes:
                    raise PdfError(f"{host}: body exceeds {max_bytes} bytes")
                chunks.append(chunk)
    except httpx.HTTPError as exc:
        raise PdfError(f"download failed: {describe_http_error(exc)}") from exc
    data = b"".join(chunks)
    if not data.startswith(b"%PDF"):
        raise PdfError(f"{host}: not a PDF (missing %PDF header)")
    return data


def pdftotext(data: bytes, *, timeout: float = PDFTOTEXT_TIMEOUT) -> str:
    """Run ``pdftotext -layout`` on ``data`` in a private temp dir; returns UTF-8 text."""
    with tempfile.TemporaryDirectory(prefix="vonk-pdf-") as tmp:
        src = Path(tmp) / "in.pdf"
        dst = Path(tmp) / "out.txt"
        src.write_bytes(data)
        try:
            proc = subprocess.run(
                ["pdftotext", "-layout", "-enc", "UTF-8", str(src), str(dst)],
                capture_output=True,
                timeout=timeout,
                check=False,
            )
        except FileNotFoundError as exc:
            raise PdfError("pdftotext not found (install poppler-utils)") from exc
        except subprocess.TimeoutExpired as exc:
            raise PdfError(f"pdftotext timed out after {timeout}s") from exc
        if proc.returncode != 0:
            stderr = proc.stderr.decode("utf-8", "replace").strip()
            raise PdfError(f"pdftotext exited {proc.returncode}: {stderr}")
        if not dst.exists():
            raise PdfError("pdftotext produced no output file")
        return dst.read_text(encoding="utf-8")


def _run(cmd: list[str], timeout: float, package: str) -> None:
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=timeout, check=False)
    except FileNotFoundError as exc:
        raise PdfError(f"{cmd[0]} not found (install {package})") from exc
    except subprocess.TimeoutExpired as exc:
        raise PdfError(f"{cmd[0]} timed out after {timeout}s") from exc
    if proc.returncode != 0:
        stderr = proc.stderr.decode("utf-8", "replace").strip()
        raise PdfError(f"{cmd[0]} exited {proc.returncode}: {stderr}")


def ocr(data: bytes, *, long_edge: int = OCR_LONG_EDGE, lang: str = OCR_LANG,
        timeout: float = OCR_TIMEOUT) -> str:  # fmt: skip
    """Render every page with ``pdftoppm`` and read it with ``tesseract``; pages split by \\f."""
    with tempfile.TemporaryDirectory(prefix="vonk-ocr-") as tmp:
        src = Path(tmp) / "in.pdf"
        src.write_bytes(data)
        _run(["pdftoppm", "-scale-to", str(long_edge), "-png", str(src),
              str(Path(tmp) / "page")], timeout, "poppler-utils")  # fmt: skip
        pages = []
        for png in sorted(Path(tmp).glob("page-*.png")):
            out = png.with_suffix("")
            _run(["tesseract", str(png), str(out), "-l", lang, "--psm", OCR_PSM], timeout,
                 f"tesseract-ocr and tesseract-ocr-{lang}")  # fmt: skip
            pages.append(out.with_suffix(".txt").read_text(encoding="utf-8"))
        return "\f".join(pages)


def png_size(png: bytes) -> tuple[int, int]:
    """(width, height) from a PNG's IHDR chunk."""
    if png[:8] != b"\x89PNG\r\n\x1a\n" or png[12:16] != b"IHDR":
        raise PdfError("pdftoppm produced no PNG")
    return int.from_bytes(png[16:20], "big"), int.from_bytes(png[20:24], "big")


def render_pages(data: bytes, *, dpi: int = RENDER_DPI, gray: bool = False,
                 max_edge: int | None = None,
                 timeout: float = RENDER_TIMEOUT) -> list[bytes]:  # fmt: skip
    """Render every page of ``data`` to PNG with ``pdftoppm`` (``gray``: greyscale); one PNG
    per page, in order. ``max_edge``: a page whose long edge exceeds it at ``dpi`` is
    rendered again scaled down to fit (aspect kept); smaller pages stay as they are."""
    with tempfile.TemporaryDirectory(prefix="vonk-render-") as tmp:
        src = Path(tmp) / "in.pdf"
        src.write_bytes(data)
        mode = ["-gray"] if gray else []
        _run(["pdftoppm", "-r", str(dpi), "-png", *mode, str(src), str(Path(tmp) / "page")],
             timeout, "poppler-utils")  # fmt: skip
        pages = [png.read_bytes() for png in sorted(Path(tmp).glob("page-*.png"))]
        if not pages:
            raise PdfError("pdftoppm rendered no pages")
        if max_edge is not None:
            for number, png in enumerate(pages, 1):
                if max(png_size(png)) <= max_edge:
                    continue
                out = Path(tmp) / f"scaled-{number}"
                _run(["pdftoppm", "-f", str(number), "-l", str(number), "-scale-to",
                      str(max_edge), "-png", *mode, "-singlefile", str(src), str(out)],
                     timeout, "poppler-utils")  # fmt: skip
                pages[number - 1] = out.with_suffix(".png").read_bytes()
    return pages


def fetch_text(
    client: httpx.Client, url: str, allowed_hosts: frozenset[str] = ALLOWED_HOSTS
) -> PdfText:
    """Download ``url`` and return its sha256 and layout text.

    A PDF without a text layer (a scan or image export) goes through OCR instead; when
    that finds nothing either, ``EmptyPdfError`` is raised.
    """
    data = download(client, url, allowed_hosts=allowed_hosts)
    sha256 = sha256_hex(data)
    text = pdftotext(data)
    if text.strip():
        return PdfText(sha256=sha256, text=text)
    text = ocr(data)
    if not text.strip():
        raise EmptyPdfError("PDF has no text layer and OCR found no text", sha256, data)
    return PdfText(sha256=sha256, text=text, ocr=True, data=data)
