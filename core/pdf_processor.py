import io

import fitz  # PyMuPDF
from PIL import Image

# Minimum PyMuPDF-extracted characters to trust it over OCR
_MIN_PYMUPDF_TEXT = 20


def _render_page(page, dpi: int) -> Image.Image:
    """Render a PyMuPDF page to a PIL Image."""
    zoom = dpi / 72.0
    mat = fitz.Matrix(zoom, zoom)
    pix = page.get_pixmap(matrix=mat, colorspace=fitz.csRGB)
    return Image.open(io.BytesIO(pix.tobytes('png'))).convert('RGB')


def _crop_top(image: Image.Image, pct: float) -> Image.Image:
    """Return the top `pct` fraction of an image (e.g. 0.20 = top 20%)."""
    w, h = image.size
    return image.crop((0, 0, w, max(1, int(h * pct))))


def page_count(pdf_path: str) -> int:
    """Return the number of pages in a PDF."""
    try:
        doc = fitz.open(pdf_path)
        n = len(doc)
        doc.close()
        return n
    except Exception:
        return 0

