"""Page 1 of a resume PDF as a PNG, for previews on any device (#230).

Phone browsers don't show a PDF inside a page, so the tailoring page shows an
image instead, drawn on the server with PDFium (``pypdfium2``, the engine in
Chrome). It needs no system packages, so the feed server can do it too.
"""

from __future__ import annotations

import struct
import threading
import zlib
from functools import lru_cache

WIDTH = 1000  # px: sharp at the preview's size, about 150-250 KB as PNG

_LOCK = threading.Lock()  # PDFium isn't thread-safe; routes run in a pool


class PreviewError(ValueError):
    """The PDF can't be drawn (damaged, encrypted, no pages)."""


def first_page_png(data: bytes, *, width: int = WIDTH) -> bytes:
    """Page 1 of the PDF ``data``, ``width`` pixels wide, as a PNG."""
    return _render(bytes(data), width)


@lru_cache(maxsize=16)
def _render(data: bytes, width: int) -> bytes:
    import pypdfium2 as pdfium

    with _LOCK:
        try:
            doc = pdfium.PdfDocument(data)
        except pdfium.PdfiumError as exc:
            raise PreviewError(f"not a readable PDF: {exc}") from exc
        try:
            if len(doc) == 0:
                raise PreviewError("the PDF has no pages")
            page = doc[0]
            page_width, _ = page.get_size()
            bitmap = page.render(
                scale=width / page_width, rev_byteorder=True, draw_annots=True
            )
            if bitmap.n_channels != 3:  # opaque white fill gives RGB
                raise PreviewError(f"unexpected pixel format {bitmap.mode}")
            pixels = bytes(bitmap.buffer)
            size, stride = (bitmap.width, bitmap.height), bitmap.stride
        finally:
            doc.close()
    return png(pixels, size, stride)


def png(rgb: bytes, size: tuple[int, int], stride: int) -> bytes:
    """Encode 8-bit RGB rows (``stride`` bytes apart) as a PNG."""
    width, height = size
    rows = b"".join(
        b"\x00" + rgb[y * stride : y * stride + width * 3] for y in range(height)
    )

    def chunk(kind: bytes, body: bytes) -> bytes:
        return (
            struct.pack(">I", len(body))
            + kind
            + body
            + struct.pack(">I", zlib.crc32(kind + body))
        )

    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)  # 8-bit RGB
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(rows, 6))
        + chunk(b"IEND", b"")
    )
