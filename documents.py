"""Turn an uploaded file into a list of text "pages" (PDF page, slide, sheet, or a ~3000-character block)."""
import re
from html.parser import HTMLParser
from pathlib import Path

PAGE_CHARS = 3000


class DocumentError(Exception):
    """A readable message shown to the user."""


MAX_CHARS = 3_000_000          # text kept per document: more than ~1500 pages of prose
MAX_PDF_PAGES = 1500
MAX_UNZIPPED = 250 * 1024 * 1024


def paginate(text, size=PAGE_CHARS):
    """Split a long text into blocks of about `size` characters, cutting at paragraph breaks."""
    text = text.replace("\r\n", "\n").replace("\r", "\n").strip()[:MAX_CHARS]
    if not text:
        return []
    pages, current = [], ""
    for para in re.split(r"\n\s*\n", text):
        pos = 0
        while len(para) - pos > size:  # one huge paragraph: walk along it (no repeated copying of the rest)
            cut = para.rfind(" ", pos + size // 2, pos + size)
            cut = cut if cut != -1 else pos + size
            if current:
                pages.append(current)
                current = ""
            pages.append(para[pos:cut].strip())
            pos = cut
        para = para[pos:].strip()
        if not para:
            continue
        if current and len(current) + len(para) + 2 > size:
            pages.append(current)
            current = ""
        current = f"{current}\n\n{para}" if current else para
    if current:
        pages.append(current)
    return [p for p in pages if p.strip()]


def _check_zip(path):
    """.docx / .pptx / .xlsx are zip files: refuse ones that would unpack to something enormous (zip bombs)."""
    import zipfile

    try:
        with zipfile.ZipFile(path) as z:
            if sum(i.file_size for i in z.infolist()) > MAX_UNZIPPED:
                raise DocumentError("This file unpacks to an enormous size, so it was not opened.")
    except zipfile.BadZipFile:
        raise DocumentError("This file is damaged or is not really an Office document.")


# ---------------------------------------------------------------- PDF
def _pdf(path):
    from pypdf import PdfReader

    try:
        reader = PdfReader(path)
        if reader.is_encrypted:
            try:
                reader.decrypt("")
            except Exception:
                raise DocumentError("This PDF is password protected.")
        pages = [(p.extract_text() or "") for p in reader.pages[:MAX_PDF_PAGES]]
    except DocumentError:
        raise
    except Exception as e:
        raise DocumentError(f"Could not read this PDF ({e.__class__.__name__}).")
    if not any(p.strip() for p in pages):
        raise DocumentError("This PDF has no selectable text (it is probably a scan).")
    return pages


# ---------------------------------------------------------------- Word
def _docx(path):
    import docx

    _check_zip(path)
    try:
        d = docx.Document(path)
    except Exception:
        raise DocumentError("Could not open this Word file.")
    parts = [p.text for p in d.paragraphs]
    for table in d.tables:
        for row in table.rows:
            cells = [c.text.strip() for c in row.cells if c.text.strip()]
            if cells:
                parts.append(" | ".join(cells))
    return paginate("\n\n".join(x for x in parts if x.strip()))


# ---------------------------------------------------------------- PowerPoint
def _pptx(path):
    from pptx import Presentation

    _check_zip(path)
    try:
        prs = Presentation(path)
    except Exception:
        raise DocumentError("Could not open this PowerPoint file.")

    def shape_text(shape):
        out = []
        if shape.has_text_frame:
            out.append(shape.text_frame.text)
        if getattr(shape, "has_table", False) and shape.has_table:
            for row in shape.table.rows:
                out.append(" | ".join(c.text for c in row.cells if c.text.strip()))
        if shape.shape_type == 6:  # group
            for s in shape.shapes:
                out.extend(shape_text(s))
        return out

    slides = []
    for slide in prs.slides:
        parts = []
        for shape in slide.shapes:
            parts.extend(shape_text(shape))
        if slide.has_notes_slide and slide.notes_slide.notes_text_frame is not None:
            notes = slide.notes_slide.notes_text_frame.text
            if notes.strip():
                parts.append("Notes: " + notes)
        slides.append("\n".join(p for p in parts if p.strip()))
    return slides


# ---------------------------------------------------------------- Excel
def _xlsx(path):
    from openpyxl import load_workbook

    _check_zip(path)
    try:
        wb = load_workbook(path, read_only=True, data_only=True)
    except Exception:
        raise DocumentError("Could not open this Excel file.")
    pages = []
    for ws in wb.worksheets:
        lines = [f"Sheet: {ws.title}"]
        for row in ws.iter_rows(values_only=True):
            cells = [str(c) for c in row if c is not None and str(c).strip()]
            if cells:
                lines.append(" | ".join(cells))
        pages.extend(paginate("\n".join(lines)))
    return pages


# ---------------------------------------------------------------- HTML / RTF / plain text
class _Strip(HTMLParser):
    SKIP = {"script", "style", "noscript", "head"}

    def __init__(self):
        super().__init__()
        self.out, self.skip = [], 0

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self.skip += 1
        elif tag in {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6"}:
            self.out.append("\n")

    def handle_endtag(self, tag):
        if tag in self.SKIP and self.skip:
            self.skip -= 1

    def handle_data(self, data):
        if not self.skip:
            self.out.append(data)


def _decode(raw):
    if b"\x00" in raw[:4096]:
        raise DocumentError("This file is binary, so no text could be read from it.")
    for enc in ("utf-8-sig", "utf-16", "cp1252", "latin-1"):
        try:
            text = raw.decode(enc)
            break
        except (UnicodeDecodeError, UnicodeError):
            continue
    else:
        raise DocumentError("Could not decode this file as text.")
    sample = text[:5000]
    if sample and sum(ch.isprintable() or ch in "\n\r\t" for ch in sample) / len(sample) < 0.85:
        raise DocumentError("This file does not look like readable text.")
    return text


def _text(path, ext):
    text = _decode(Path(path).read_bytes())
    if ext in {".html", ".htm", ".xhtml"}:
        p = _Strip()
        p.feed(text)
        text = "".join(p.out)
    elif ext == ".rtf":
        text = re.sub(r"\\'[0-9a-f]{2}|\\[a-z]+-?\d* ?|[{}]", "", text)
    return paginate(text)


# ---------------------------------------------------------------- entry point
LEGACY = {".doc": ".docx", ".ppt": ".pptx", ".xls": ".xlsx"}
SEPARATE_PAGES = {"pdf", "pptx"}  # formats with real pages: repeated headers/footers can be removed


def extract_pages(path, filename):
    """Return (pages, kind). Raises DocumentError with a readable message."""
    ext = Path(filename).suffix.lower()
    if ext in LEGACY:
        raise DocumentError(f"Old {ext} files are not supported. Save it as {LEGACY[ext]} and upload it again.")
    if ext == ".pdf":
        pages, kind = _pdf(path), "pdf"
    elif ext == ".docx":
        pages, kind = _docx(path), "docx"
    elif ext == ".pptx":
        pages, kind = _pptx(path), "pptx"
    elif ext in {".xlsx", ".xlsm"}:
        pages, kind = _xlsx(path), "xlsx"
    else:
        pages, kind = _text(path, ext), "text"
    if not any(p.strip() for p in pages):
        raise DocumentError("No readable text was found in this file.")
    return pages, kind
