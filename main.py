#!/usr/bin/env python3

"""
NOTHI
PDF Preprocessing + Imposition / Collage Tool

Requirements:
    pip install pymupdf reportlab pillow tqdm

Pipeline:
    Input PDF(s)
        |
        +-- (batch) merge inputs OR process each separately
        |
        +-- Auto/custom crop margins (optional)
        +-- Rotate pages: none / auto / fixed angle (optional)
        +-- Color mode: color / grayscale / black & white
        +-- Dark-mode conversion: full invert / smart (dark slides only)
        +-- Contrast boost (optional)
        |
        +-- N-up imposition (grid, presets, centered, spacing, border, binding margin)
        +-- Page numbers / header / footer (optional)
        +-- Cover page (optional)
        +-- Compress + preserve metadata
        |
    Output PDF(s)

Notes / known limitations:
    - "Smart dark-mode" and any pixel effect (invert/grayscale/BW/contrast) rasterizes
      the affected pages at an adaptively-chosen DPI (see adaptive_raster_dpi()).
      Pages that need no pixel effect stay vector (crisper, smaller file) and are
      placed with PyMuPDF's show_pdf_page.
    - Booklet mode here is a page-reordering step for 2-up saddle-stitch printing;
      it assumes a 1x2 (or 2x1) grid. It does not attempt full n-up/booklet fusion.
    - OCR re-insertion after rasterization is NOT implemented (would require a real
      OCR pass with pytesseract + rebuilding an invisible text layer; left out to
      keep this a single dependable script). If you rasterize pages, the text
      becomes unselectable/unsearchable on those pages.

    MEMORY MODEL (this is the part that matters for big jobs):
      1. Source files are never physically merged into one big in-memory
         document. SourceCollection resolves a global page index to
         (file, local index) on demand, and only keeps a small, bounded
         number of source PDFs open at once (an LRU cache, see
         MAX_OPEN_SOURCE_DOCS) instead of opening every file in a chapter
         up front and holding all of them open for the whole job.
      2. Pages are rendered one at a time, right when imposition needs them,
         and dropped immediately after being placed (render_prepared_page /
         impose()).
      3. Rasterized pages are rendered at an *adaptive* DPI: a source page
         that ends up shrunk into a small n-up cell is rendered at roughly
         the resolution it will actually be shown at, not at a fixed DPI
         regardless of final size (adaptive_raster_dpi()). Grayscale/BW
         pages are also kept in their native low-bit-depth PIL mode instead
         of being round-tripped through RGB, and color pages are stored as
         JPEG instead of PNG -- both cut the size of each in-flight image
         substantially with no visible quality loss at these DPIs.
      4. The output PDF is NOT built as a single ever-growing in-memory
         fitz.Document. BatchedPdfWriter accumulates only a bounded number
         of finished sheets in memory, flushes them to a small temp PDF on
         disk, closes that in-memory document, and starts a fresh one for
         the next batch. This is what actually bounds peak RAM for the
         *output* side regardless of how many total pages the job produces
         -- previously the whole job's output (every embedded raster image)
         stayed resident in one Document object until the single final
         save() at the very end.
      5. Batches are stitched into the real output file one at a time
         (write to disk, close, reopen, append next batch, save, close,
         reopen...) rather than merging every batch into one more big
         in-memory document -- so the merge step doesn't just move the
         same problem to the end of the job.
      6. gc.collect() alone only unlinks Python objects; on glibc/Linux the
         process's malloc arenas often keep freed memory rather than
         returning it to the OS, which is exactly why RSS in tools like
         htop/glances can stay high even after objects are collected.
         _trim_memory() also calls malloc_trim(0) via ctypes after every
         batch flush and periodically during rasterization, so freed
         memory is actually handed back to the OS (safely a no-op on
         non-glibc platforms).

      Net effect: peak RAM for a job is bounded by roughly "one batch of
      sheets" + "a handful of open source PDFs" + "one page being rendered",
      not by the total size of the job -- a 10-page input and a 10,000-page
      input should show roughly the same peak RSS.

Presets:
    - "monon": A4 landscape, 2x2 grid, high contrast, smart auto-invert.
      Also runs a batch workflow: scans a folder for PDFs, groups them by
      chapter/series, strips the first and last page from each file, merges
      same-chapter files, and exports one processed PDF per chapter.

      Chapter + sequence number are detected across several real-world
      naming conventions seen in scan folders, e.g.:
        Chapter_BV_01_Annotated.pdf              (BV before the number)
        Chapter_01_BV_Annotated.pdf              (number before BV)
        CODE_01_Title text here_BV_Annotated.pdf (short code + title, e.g. F27_..)
        Chapter 01_Annotated.pdf                 (space-separated, no BV tag)
      Any file whose name already carries this tool's own output marker
      ("_nothi_", see build_output_name() below) is recognized as a
      previous run's output and skipped rather than re-imposed.
"""

import io
import os
import gc
import ctypes
import math
import re
import sys
import glob
import shutil
import uuid
import tempfile
from pathlib import Path

import fitz  # PyMuPDF
from reportlab.pdfgen import canvas
from reportlab.lib.pagesizes import A4, A5, LETTER, LEGAL, landscape

from PIL import Image, ImageOps, ImageEnhance

try:
    from tqdm import tqdm
    HAVE_TQDM = True
except ImportError:
    HAVE_TQDM = False

try:
    import resource
    HAVE_RESOURCE = True
except ImportError:  # not available on Windows
    HAVE_RESOURCE = False


# ==========================================================
# CONSTANTS
# ==========================================================

PAGE_SIZES = {
    "A4": A4,
    "A5": A5,
    "LETTER": LETTER,
    "LEGAL": LEGAL,
}

MM_TO_PT = 72.0 / 25.4

GRID_PRESETS = {
    "1": (1, 2),   # 2 slides/page
    "2": (2, 2),   # 4 slides/page
    "3": (2, 3),   # 6 slides/page
    "4": (2, 4),   # 8 slides/page
}

# "monon" preset: A4, grayscale, high contrast, smart auto-invert.
# rows/cols/orientation/dark_mode are overridden per-run in run_monon_preset()
# depending on the Print/Display choice below; these are just shared
# defaults (grayscale + contrast + binding margin + page numbers).
MONON_OPTS = dict(
    rows=2, cols=2, orientation="landscape", paper_size="A4",
    crop="none", crop_margin_pt=0,
    rotate="none", rotate_angle=0,
    color_mode="grayscale", dark_mode="smart", contrast=140,
    spacing_pt=2 * MM_TO_PT, outer_margin_pt=10 * MM_TO_PT,
    binding_margin_pt=10 * MM_TO_PT,
    border=False, booklet=False,
    page_numbers=True, header="", footer="",
    raster_dpi=200,
)

# --- Memory-management tuning ---------------------------------------------
# How many source PDFs are allowed to be open at once (LRU-evicted beyond
# this). Booklet mode jumps between front/back pages of the same file, so
# this needs to be >= 2 to avoid thrashing; a handful more gives headroom
# for multi-file chapters without ever holding *every* file in the chapter
# open simultaneously.
MAX_OPEN_SOURCE_DOCS = 4

# Roughly how many rasterized cell-images we want resident across an
# in-progress output batch before we flush it to disk. Expressed as a
# target image count rather than a fixed sheet count so a dense grid
# (e.g. 2x4 = 8 images/sheet) still flushes after a similar amount of
# actual image data as a sparse grid (e.g. 1x2 = 2 images/sheet).
TARGET_RASTER_IMAGES_PER_BATCH = 80

# How often (in rasterized pages) to force a real gc.collect() + malloc_trim
# while rendering, on top of the batch-flush trims.
RASTER_TRIM_EVERY = 10


# ==========================================================
# MEMORY HELPERS
# ==========================================================

def _trim_memory():
    """
    gc.collect() only unlinks Python objects; on glibc-based Linux the
    process's malloc arenas frequently keep the freed memory around rather
    than handing it back to the OS. That's exactly why RSS in htop/glances
    can keep climbing (or plateau high) even though objects were freed.
    malloc_trim(0) asks glibc to release unused heap pages back to the OS.
    Safe no-op on platforms without glibc (macOS, Windows, musl, etc).
    """
    gc.collect()
    try:
        ctypes.CDLL("libc.so.6").malloc_trim(0)
    except (OSError, AttributeError):
        pass


def current_peak_rss_mb():
    """Peak resident set size so far, in MB. Stdlib only, no extra deps."""
    if not HAVE_RESOURCE:
        return None
    peak_kb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    # ru_maxrss is KB on Linux, bytes on macOS -- normalize the common case.
    return peak_kb / 1024 if sys.platform.startswith("linux") else peak_kb / (1024 * 1024)


def report_memory(prefix=""):
    peak = current_peak_rss_mb()
    if peak is not None:
        print(f"{prefix}Peak RAM so far: {peak:.0f} MB")


# ==========================================================
# SMALL HELPERS
# ==========================================================

def progress(iterable, total=None, desc=""):
    """Progress bar wrapper; falls back to a plain percentage printer."""
    if HAVE_TQDM:
        yield from tqdm(iterable, total=total, desc=desc)
        return

    total = total or len(iterable)
    for i, item in enumerate(iterable):
        pct = int((i + 1) / total * 100)
        bar = "#" * (pct // 4) + "-" * (25 - pct // 4)
        print(f"\r{desc} [{bar}] {pct}%", end="", flush=True)
        yield item
    print()


def get_pagesize(name, orientation):
    base = PAGE_SIZES.get(name.upper(), A4)
    return base if orientation == "portrait" else landscape(base)


def fit_and_center(outer, src_w, src_h):
    """Return a fitz.Rect inside `outer` that preserves src aspect ratio, centered."""
    ow, oh = outer.width, outer.height
    if src_w <= 0 or src_h <= 0:
        return outer

    scale = min(ow / src_w, oh / src_h)
    w = src_w * scale
    h = src_h * scale
    x0 = outer.x0 + (ow - w) / 2
    y0 = outer.y0 + (oh - h) / 2
    return fitz.Rect(x0, y0, x0 + w, y0 + h)


def inset_rect(rect, amount):
    return fitz.Rect(rect.x0 + amount, rect.y0 + amount, rect.x1 - amount, rect.y1 - amount)


# ==========================================================
# COVER PAGE
# ==========================================================

def create_cover_page(title, subtitle="", note="", pagesize=A4, binding_margin_pt=0):
    """
    The cover counts as page 1, the same "side" as other odd-numbered
    sheets (see impose()'s alternating binding margin), so its text is
    optically centered within the binding-margin-adjusted usable width
    rather than the full page width -- otherwise it'd look off-center
    once the binding margin is punched/stapled on one side.
    """
    temp_file = tempfile.NamedTemporaryFile(delete=False, suffix=".pdf")

    c = canvas.Canvas(temp_file.name, pagesize=pagesize)
    width, height = pagesize
    center_x = (width + binding_margin_pt) / 2

    c.setTitle(title or "Untitled")

    c.setFont("Helvetica-Bold", 28)
    c.drawCentredString(center_x, height * 0.65, title)

    if subtitle.strip():
        c.setFont("Helvetica", 16)
        c.drawCentredString(center_x, height * 0.58, subtitle)

    if note.strip():
        c.setFont("Helvetica", 11)
        c.drawCentredString(center_x, height * 0.50, note)

    c.save()
    return temp_file.name


# ==========================================================
# CROPPING
# ==========================================================

def auto_crop_box(page, dpi=100, threshold=248, padding_pt=4):
    """
    Render the page, find the bounding box of non-background content,
    map it back to PDF point-space, and return a fitz.Rect crop box.
    Falls back to the full page rect if nothing meaningful is found.
    """
    pix = page.get_pixmap(dpi=dpi, colorspace=fitz.csGRAY, alpha=False)
    img = Image.frombytes("L", (pix.width, pix.height), pix.samples)
    del pix

    # Binarize: anything darker than threshold counts as "content"
    binarized = img.point(lambda p: 0 if p < threshold else 255)
    bbox = ImageOps.invert(binarized).getbbox()

    page_rect = page.rect

    if not bbox:
        return page_rect

    scale_x = page_rect.width / img.width
    scale_y = page_rect.height / img.height

    x0 = page_rect.x0 + bbox[0] * scale_x - padding_pt
    y0 = page_rect.y0 + bbox[1] * scale_y - padding_pt
    x1 = page_rect.x0 + bbox[2] * scale_x + padding_pt
    y1 = page_rect.y0 + bbox[3] * scale_y + padding_pt

    crop = fitz.Rect(x0, y0, x1, y1) & page_rect
    if crop.is_empty or crop.width < 10 or crop.height < 10:
        return page_rect
    return crop


def custom_crop_box(page, margin_pt):
    r = page.rect
    crop = fitz.Rect(r.x0 + margin_pt, r.y0 + margin_pt, r.x1 - margin_pt, r.y1 - margin_pt)
    return crop if not crop.is_empty else r


# ==========================================================
# PIXEL-LEVEL PAGE PROCESSING (rasterized path)
# ==========================================================

def needs_rasterization(opts):
    return (
        opts["color_mode"] in ("grayscale", "bw")
        or opts["dark_mode"] in ("invert", "smart")
        or opts["contrast"] != 100
    )


def adaptive_raster_dpi(crop_rect, cell_rect, opts, rotation, min_dpi=96):
    """
    Only render as many pixels as the final placement can actually show.

    A page that's being shrunk into a small n-up cell doesn't need to be
    rasterized at the full `raster_dpi` requested -- rendering it near the
    resolution it will actually be displayed at uses much less memory per
    page (and produces a much smaller embedded image) with no visible
    quality loss, while a page that maps close to 1:1 onto its cell still
    gets the full requested DPI. `raster_dpi` acts as a ceiling, never a
    fixed value; `min_dpi` is a floor so tiny cells don't turn to mush.
    """
    cw, ch = crop_rect.width, crop_rect.height
    if rotation in (90, 270):
        cw, ch = ch, cw  # placement fit is checked post-rotation

    if cw <= 0 or ch <= 0:
        return opts["raster_dpi"]

    scale = min(cell_rect.width / cw, cell_rect.height / ch, 1.0)
    # small headroom above exact pixel-fit so downstream scaling isn't
    # ever slightly short of the cell's native resolution
    needed = opts["raster_dpi"] * scale * 1.15
    return max(min_dpi, min(opts["raster_dpi"], needed))


def render_processed_image(page, opts, dpi):
    """
    Render a page to a PIL image and apply color/contrast/dark-mode effects.
    Returns a PIL.Image (mode varies: RGB, L, or 1 depending on color_mode --
    keeping grayscale/BW pages in their native low-bit-depth mode instead of
    round-tripping through RGB roughly halves-to-8x's their in-memory and
    encoded size, with no visual difference).
    """
    pix = page.get_pixmap(dpi=dpi, colorspace=fitz.csRGB, alpha=False)
    img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
    del pix  # samples are copied into img now; drop the raw C buffer right away

    # Dark-mode handling
    if opts["dark_mode"] == "invert":
        img = ImageOps.invert(img)
    elif opts["dark_mode"] == "smart":
        gray = img.convert("L")
        histogram = gray.histogram()
        pixels = sum(histogram)
        avg_brightness = sum(i * c for i, c in enumerate(histogram)) / pixels
        if avg_brightness < 70:
            img = ImageOps.invert(img)
        del gray

    # Contrast (applied before any final grayscale/BW quantization below --
    # doing it after BW thresholding, as before, was a no-op since the image
    # is already pure black/white by that point)
    if opts["contrast"] != 100:
        img = ImageEnhance.Contrast(img).enhance(opts["contrast"] / 100)

    # Color mode -- keep the smallest mode that preserves what the setting asked for
    if opts["color_mode"] == "grayscale":
        img = img.convert("L")
    elif opts["color_mode"] == "bw":
        img = img.convert("L").point(lambda p: 0 if p < 140 else 255).convert("1")

    return img


def pil_to_image_bytes(img):
    """
    Encode for embedding. 1-bit/8-bit (BW/grayscale) pages are already small
    and lossless -- keep them as PNG. Full-color pages are encoded as JPEG,
    which is a large, safe memory/file-size win over PNG for scanned/photo
    content at these DPIs; PyMuPDF's insert_image accepts JPEG bytes directly.
    """
    buf = io.BytesIO()
    if img.mode in ("1", "L"):
        img.save(buf, format="PNG", optimize=True)
    else:
        img.save(buf, format="JPEG", quality=85, optimize=True)
    return buf.getvalue()


# ==========================================================
# PAGE PREP: lazy, non-duplicating source access + on-demand rendering
# ==========================================================
#
# SourceCollection keeps only a bounded (LRU-capped) number of source docs
# open (cheap structural opens, evicted least-recently-used) and maps a
# global page index to (doc, local index) on demand. render_prepared_page()
# renders exactly one page at a time, right when impose() is about to place
# it, and the caller drops the reference immediately after. So memory for
# page content is bounded by "one page" (plus a handful of open-but-idle
# source docs), no matter how many pages or files the job covers.

class PreparedPage:
    """
    Either a reference to a (source_doc, page_index, crop_rect, rotation) for
    vector placement, or raw image bytes + (w, h) for raster placement.
    """
    __slots__ = ("mode", "source_doc", "page_index", "crop_rect", "rotation",
                 "img_bytes", "img_w", "img_h")

    def __init__(self):
        self.mode = None  # "vector" or "raster"


class SourceCollection:
    """
    A logical, concatenated view over one or more source PDFs, without ever
    physically merging their pages into a new document, and without ever
    holding more than `max_open` source PDFs open at once.

    The old approach opened every file in a chapter up front and kept all of
    them open for the entire chapter's imposition -- fine for one file, but
    for a chapter with e.g. 17 files that's 17 simultaneously open
    fitz.Documents sitting around for the whole job. Here, docs are opened
    lazily on first access and the least-recently-used one is closed
    whenever more than `max_open` are open -- normal sequential access
    barely ever evicts a doc it still needs, and booklet mode (which jumps
    between the front and back of the file list) still gets a small working
    set instead of everything at once.
    """

    def __init__(self, paths, strip_first_last=False, max_open=MAX_OPEN_SOURCE_DOCS):
        self.paths = list(paths)
        self.strip_first_last = strip_first_last
        self.max_open = max(2, max_open)  # >=2 so booklet mode doesn't thrash
        self._open_docs = {}   # path -> fitz.Document
        self._lru = []         # paths, most-recently-used at the end
        self.metadata = None

        self._offsets = []
        total = 0
        for p in self.paths:
            n = self._peek_page_count(p)
            self._offsets.append(total)
            total += n
        self.total_pages = total

    def _peek_page_count(self, path):
        """Cheap structural open just to get the (post-trim) page count."""
        d = fitz.open(path)
        if self.metadata is None:
            self.metadata = d.metadata
        n = len(d)
        if self.strip_first_last and n > 2:
            n -= 2
        d.close()
        return n

    def _get_doc(self, path):
        if path in self._open_docs:
            self._lru.remove(path)
            self._lru.append(path)
            return self._open_docs[path]

        d = fitz.open(path)
        if self.strip_first_last:
            strip_first_and_last_page(d)
        self._open_docs[path] = d
        self._lru.append(path)

        while len(self._lru) > self.max_open:
            oldest = self._lru.pop(0)
            self._open_docs.pop(oldest).close()

        return d

    def get_page(self, global_idx):
        for i in range(len(self.paths) - 1, -1, -1):
            if global_idx >= self._offsets[i]:
                doc = self._get_doc(self.paths[i])
                return doc, global_idx - self._offsets[i]
        raise IndexError(f"page index {global_idx} out of range")

    def close(self):
        for d in self._open_docs.values():
            d.close()
        self._open_docs = {}
        self._lru = []


def render_prepared_page(collection, global_idx, opts, cell_rect):
    """Build the PreparedPage for exactly one page, right now, on demand."""
    doc, local_idx = collection.get_page(global_idx)
    page = doc[local_idx]

    # --- crop ---
    if opts["crop"] == "auto":
        crop_rect = auto_crop_box(page)
    elif opts["crop"] == "custom":
        crop_rect = custom_crop_box(page, opts["crop_margin_pt"])
    else:
        crop_rect = page.rect

    # --- rotation ---
    rotation = 0
    if opts["rotate"] == "fixed":
        rotation = opts["rotate_angle"]
    elif opts["rotate"] == "auto":
        is_landscape_page = crop_rect.width > crop_rect.height
        target_landscape = opts["orientation"] == "landscape"
        if is_landscape_page != target_landscape:
            rotation = 90

    pp = PreparedPage()

    if needs_rasterization(opts):
        page.set_cropbox(crop_rect)
        dpi = adaptive_raster_dpi(crop_rect, cell_rect, opts, rotation)
        img = render_processed_image(page, opts, dpi=dpi)
        if rotation:
            img = img.rotate(-rotation, expand=True)
        pp.mode = "raster"
        pp.img_bytes = pil_to_image_bytes(img)
        pp.img_w, pp.img_h = img.size
        del img  # decoded bitmap is now just encoded bytes; drop the bitmap
    else:
        pp.mode = "vector"
        pp.source_doc = doc
        pp.page_index = local_idx
        pp.crop_rect = crop_rect
        pp.rotation = rotation

    return pp


# ==========================================================
# BOOKLET REORDERING (2-up saddle stitch)
# ==========================================================

def booklet_order(n_pages):
    """
    Standard booklet imposition order for sheets printed 2-up, double-sided.
    Pads to a multiple of 4 with blanks (represented as None).
    Returns a flat list of page indices (or None for blank) in sheet order.
    """
    padded = n_pages
    if padded % 4 != 0:
        padded += 4 - (padded % 4)

    pages = list(range(n_pages)) + [None] * (padded - n_pages)

    order = []
    lo, hi = 0, padded - 1
    while lo < hi:
        order.append(pages[hi])
        order.append(pages[lo])
        order.append(pages[lo + 1])
        order.append(pages[hi - 1])
        lo += 2
        hi -= 2

    return order


# ==========================================================
# BATCHED / STREAMING OUTPUT WRITER
# ==========================================================

class BatchedPdfWriter:
    """
    Builds the output PDF in bounded-size batches instead of one huge,
    ever-growing in-memory fitz.Document.

    Previously, `impose()` created a single fitz.open() at the start of the
    job and every single page (and every embedded raster image) stayed in
    that one Document object until one final output.save() call at the very
    end -- so peak memory scaled with the *entire job's* total output size.

    Here, only up to `flush_every` finished sheets are held in memory at
    once. Once that many are done, they're saved out to their own small
    temp PDF on disk and the in-memory document backing them is closed and
    dropped, freeing that memory before the next batch starts. finalize()
    then stitches the batch files (plus an optional cover) into the real
    output file one at a time -- write to disk, close, reopen, append the
    next batch, save, close, reopen -- so the merge step doesn't just move
    the same "hold everything in RAM" problem to the end of the job.

    Header/footer/page-number text is applied per-page at flush time
    (rather than in a separate pass over the whole finished document
    afterward, which required the whole thing to exist in memory at once).
    """

    def __init__(self, tmp_dir, opts, flush_every, page_number_offset=0):
        self.tmp_dir = tmp_dir
        self.opts = opts
        self.flush_every = max(1, flush_every)
        self._batch_doc = fitz.open()
        self._batch_files = []
        self._sheets_in_batch = 0
        self._sheet_offset = 0  # sheets already flushed, for page numbering
        # Extra pages (e.g. cover + a following blank page) that come before
        # the first imposed sheet in the final document, so page numbers
        # printed on content sheets continue on from those instead of
        # restarting at 1.
        self._page_number_offset = page_number_offset

    def new_page(self, width, height):
        if self._sheets_in_batch >= self.flush_every:
            self._flush_batch()
        page = self._batch_doc.new_page(width=width, height=height)
        self._sheets_in_batch += 1
        return page

    def _annotate(self, page, sheet_number):
        """
        Header goes top-center. Footer and the page number each get their
        own corner along the bottom edge (footer bottom-left, page number
        bottom-right) so long footer text never collides with the page
        number, regardless of which/how many of the three are enabled.
        """
        opts = self.opts
        w, h = page.rect.width, page.rect.height
        bottom_y = h - 15
        margin_x = 24

        if opts["header"]:
            page.insert_text((w / 2 - len(opts["header"]) * 2.5, 20), opts["header"],
                              fontsize=9, color=(0.35, 0.35, 0.35))
        if opts["footer"]:
            page.insert_text((margin_x, bottom_y), opts["footer"],
                              fontsize=9, color=(0.35, 0.35, 0.35))
        if opts["page_numbers"]:
            label = str(sheet_number)
            page.insert_text((w - margin_x - len(label) * 5, bottom_y), label,
                              fontsize=9, color=(0.2, 0.2, 0.2))

    def _flush_batch(self):
        if len(self._batch_doc) == 0:
            return

        if self.opts["page_numbers"] or self.opts["header"] or self.opts["footer"]:
            for local_i in range(len(self._batch_doc)):
                page_number = self._page_number_offset + self._sheet_offset + local_i + 1
                self._annotate(self._batch_doc[local_i], page_number)

        path = str(Path(self.tmp_dir) / f"batch_{uuid.uuid4().hex}.pdf")
        self._batch_doc.save(path, garbage=4, deflate=True, clean=True)
        self._sheet_offset += len(self._batch_doc)
        self._batch_doc.close()
        self._batch_files.append(path)

        self._batch_doc = fitz.open()
        self._sheets_in_batch = 0
        _trim_memory()

    def finalize(self, output_path, metadata=None, cover_pdf=None):
        self._flush_batch()  # flush whatever's left in the current batch

        blank_after_cover = None
        if cover_pdf:
            # Cover = page 1. A blank page right after it (marked "2") is
            # standard practice for print-shop jobs -- it keeps the first
            # real content page landing on the correct recto/verso side
            # once the booklet is duplex-printed and bound.
            cover_doc = fitz.open(cover_pdf)
            cover_rect = cover_doc[0].rect
            cover_doc.close()
            blank_after_cover = str(Path(self.tmp_dir) / f"blank_{uuid.uuid4().hex}.pdf")
            blank_doc = fitz.open()
            blank_page = blank_doc.new_page(width=cover_rect.width, height=cover_rect.height)
            self._annotate(blank_page, 2)
            blank_doc.save(blank_after_cover)
            blank_doc.close()

        pieces = ([cover_pdf, blank_after_cover] if cover_pdf else []) + self._batch_files

        if not pieces:
            empty = fitz.open()
            empty.save(output_path)
            empty.close()
            return

        # Seed the running output with the first piece, then append the
        # rest one at a time, saving to disk and reopening between each --
        # this bounds memory to "running file so far" + "one piece", never
        # "every piece at once".
        shutil.copy(pieces[0], output_path)

        for piece in pieces[1:]:
            running = fitz.open(output_path)
            addition = fitz.open(piece)
            running.insert_pdf(addition)
            addition.close()

            tmp_out = output_path + ".tmp"
            running.save(tmp_out, garbage=4, deflate=True, clean=True)
            running.close()
            os.replace(tmp_out, output_path)
            _trim_memory()

        if metadata:
            final_doc = fitz.open(output_path)
            final_doc.set_metadata(metadata)
            final_doc.saveIncr()
            final_doc.close()

        for p in self._batch_files:
            try:
                os.remove(p)
            except OSError:
                pass


# ==========================================================
# MAIN IMPOSING LOGIC
# ==========================================================

def impose(collection, output_pdf, opts, cover_pdf=None):
    rows, cols = opts["rows"], opts["cols"]
    capacity = rows * cols

    page_w, page_h = get_pagesize(opts["paper_size"], opts["orientation"])

    outer_margin = opts["outer_margin_pt"]
    spacing = opts["spacing_pt"]
    binding_margin = opts["binding_margin_pt"]

    if opts["booklet"]:
        index_order = booklet_order(collection.total_pages)
    else:
        index_order = list(range(collection.total_pages))

    total_cells = len(index_order)

    # Flush more often for dense grids (many images/sheet), less often for
    # sparse ones, so batches hold roughly the same amount of image data.
    flush_every = max(5, TARGET_RASTER_IMAGES_PER_BATCH // max(1, capacity))

    tmp_dir = tempfile.mkdtemp(prefix="nothi_batches_")
    # Cover page = 1, the blank page right after it = 2, so content sheets
    # start counting from 3 when a cover is present.
    page_number_offset = 2 if cover_pdf else 0
    writer = BatchedPdfWriter(tmp_dir, opts, flush_every=flush_every,
                              page_number_offset=page_number_offset)

    try:
        current_page = None
        sheet_number = 0
        raster_count = 0
        usable = cell_w = cell_h = None

        for slot_pos in progress(range(total_cells), desc="Imposing"):
            idx = index_order[slot_pos]

            if slot_pos % capacity == 0:
                current_page = writer.new_page(page_w, page_h)
                sheet_number += 1

                # binding margin: alternate sides for duplex printing
                extra_left = binding_margin if (sheet_number % 2 == 1) else 0
                extra_right = binding_margin if (sheet_number % 2 == 0) else 0

                usable = fitz.Rect(
                    outer_margin + extra_left,
                    outer_margin,
                    page_w - outer_margin - extra_right,
                    page_h - outer_margin,
                )

                cell_w = (usable.width - spacing * (cols - 1)) / cols
                cell_h = (usable.height - spacing * (rows - 1)) / rows

            if idx is None:
                continue  # blank slot (booklet padding)

            slot = slot_pos % capacity
            row = slot // cols
            col = slot % cols

            cell_x0 = usable.x0 + col * (cell_w + spacing)
            cell_y0 = usable.y0 + row * (cell_h + spacing)
            cell_rect = fitz.Rect(cell_x0, cell_y0, cell_x0 + cell_w, cell_y0 + cell_h)

            if opts["border"]:
                current_page.draw_rect(cell_rect, color=(0, 0, 0), width=0.75)
                cell_rect = inset_rect(cell_rect, 2)

            # Render this one page right now -- nothing for any other page is
            # held in memory before or after this call.
            pp = render_prepared_page(collection, idx, opts, cell_rect)

            if pp.mode == "vector":
                src_rect = pp.crop_rect
                target = fit_and_center(cell_rect, src_rect.width, src_rect.height)
                pp.source_doc[pp.page_index].set_cropbox(src_rect)
                current_page.show_pdf_page(
                    target,
                    pp.source_doc,
                    pp.page_index,
                    rotate=pp.rotation,
                    keep_proportion=True,
                )
            else:
                target = fit_and_center(cell_rect, pp.img_w, pp.img_h)
                current_page.insert_image(target, stream=pp.img_bytes, keep_proportion=True)
                raster_count += 1
                if raster_count % RASTER_TRIM_EVERY == 0:
                    _trim_memory()

            del pp  # drop the (possibly large) image bytes now that they're placed

        writer.finalize(output_pdf, metadata=collection.metadata, cover_pdf=cover_pdf)

    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        _trim_memory()


# ==========================================================
# OUTPUT NAMING
# ==========================================================

def build_output_name(stem, opts):
    tags = [f"{opts['rows']}x{opts['cols']}"]

    if opts["color_mode"] == "grayscale":
        tags.append("gray")
    elif opts["color_mode"] == "bw":
        tags.append("bw")

    if opts["dark_mode"] == "invert":
        tags.append("inv")
    elif opts["dark_mode"] == "smart":
        tags.append("smartinv")

    if opts["crop"] != "none":
        tags.append("crop")

    if opts["booklet"]:
        tags.append("booklet")

    return f"{stem}_nothi_" + "_".join(tags) + ".pdf"


# ==========================================================
# CHAPTER GROUPING (used by the "monon" batch preset)
# ==========================================================

# Marks this tool's own output (see build_output_name() and the output_name
# line in run_monon_preset()) so a folder re-scan never re-ingests a
# previous run's already-imposed PDF as if it were fresh source material.
OWN_OUTPUT_RE = re.compile(r'_nothi_', re.IGNORECASE)

# Real scan folders mix several filename conventions for the same kind of
# source file. Each entry below is (label, regex); every regex exposes
# "chapter" + "num" named groups. Tried in order, most specific first, so a
# short CODE (e.g. "F27") is never mistaken for a fragment of a longer,
# spaced-out chapter title, and vice versa.
NAMING_PATTERNS = [
    # "BOD-COD_BV_01_Annotated.pdf" / "Quantitative Chemistry_BV_03_..."
    ("bv_then_num", re.compile(
        r'^(?P<chapter>.+?)_BV_(?P<num>\d+)', re.IGNORECASE)),
    # "F27_01_Oxidation Number_BV_Annotated.pdf" -> chapter="F27"
    # (chapter here must be a bare letters(+digits) code, no spaces, so this
    # never fires on a spaced-out title like "Environmental Chemistry")
    ("code_num_title", re.compile(
        r'^(?P<chapter>[A-Za-z]+\d*)_(?P<num>\d+)_(?P<title>.+?)_BV', re.IGNORECASE)),
    # "Environmental Chemistry_01_BV_Annotated.pdf" (number before BV)
    ("num_then_bv", re.compile(
        r'^(?P<chapter>.+?)_(?P<num>\d+)_BV', re.IGNORECASE)),
    # "Solution & Solubility 01_Annotated.pdf" (space-separated, no BV tag)
    ("space_num", re.compile(
        r'^(?P<chapter>.+?)\s+(?P<num>\d+)(?:_Annotated)?$', re.IGNORECASE)),
]


def parse_chapter_and_class(path):
    """
    Detects chapter name + sequence number from a filename, trying each
    convention in NAMING_PATTERNS in turn. Examples:

        BOD-COD_BV_01_Annotated.pdf                -> ("BOD-COD", "01", "bv_then_num")
        Environmental Chemistry_01_BV_Annotated... -> ("Environmental Chemistry", "01", "num_then_bv")
        F27_01_Oxidation Number_BV_Annotated...    -> ("F27", "01", "code_num_title")
        Solution & Solubility 01_Annotated.pdf     -> ("Solution & Solubility", "01", "space_num")

    Returns (chapter, classnum, kind):
      - kind is "own_output" if the filename carries this tool's own
        "_nothi_" marker (classnum is None; not a new source file).
      - kind is "unrecognized" if no convention matched (classnum is None;
        the whole stem is used as a standalone chapter, same as before).
      - otherwise kind is the matching label from NAMING_PATTERNS above.
    """
    stem = Path(path).stem

    if OWN_OUTPUT_RE.search(stem):
        return stem.strip(), None, "own_output"

    for label, pattern in NAMING_PATTERNS:
        m = pattern.match(stem)
        if m:
            return m.group("chapter").strip(), m.group("num"), label

    return stem.strip(), None, "unrecognized"


def group_pdfs_by_chapter(paths):
    """
    Groups file paths by chapter name (case-insensitive), preserving first-seen
    order of chapters. Files within a chapter are sorted by class number
    (numeric) when available, falling back to filename order.

    Files recognized as this tool's own earlier output (see
    parse_chapter_and_class) are excluded from the groups entirely and
    returned separately, so a folder re-scan can't feed a previous run's
    output back in as new source material.

    Returns (result, skipped):
      - result is a list of (chapter_display_name, [file_paths...], kinds)
        tuples, where kinds is the set of naming-convention labels ("own
        output" cases aside) seen for that chapter's files.
      - skipped is a list of file paths recognized as own-output.
    """
    groups = {}
    order = []
    skipped = []

    for p in paths:
        chapter, classnum, kind = parse_chapter_and_class(p)

        if kind == "own_output":
            skipped.append(p)
            continue

        key = chapter.lower()
        if key not in groups:
            groups[key] = {"display_name": chapter, "files": [], "kinds": set()}
            order.append(key)
        groups[key]["files"].append((classnum, p))
        groups[key]["kinds"].add(kind)

    def sort_key(item):
        cn, p = item
        try:
            return (0, int(cn))
        except (TypeError, ValueError):
            return (1, p)

    result = []
    for key in order:
        files = sorted(groups[key]["files"], key=sort_key)
        result.append((groups[key]["display_name"], [p for _, p in files], groups[key]["kinds"]))
    return result, skipped


def strip_first_and_last_page(doc):
    """
    Removes the first and last page of a document in place (via doc.select,
    so indices don't shift mid-removal). If the document has 2 or fewer
    pages, it's left untouched (nothing safe to trim) and a warning is
    printed.
    """
    n = len(doc)
    if n > 2:
        doc.select(list(range(1, n - 1)))
    else:
        print(f"    Warning: only {n} page(s) in this file; skipping first/last-page trim.")
    return doc


def safe_filename_stem(name):
    cleaned = re.sub(r'[^A-Za-z0-9 _-]', '', name).strip()
    cleaned = re.sub(r'\s+', '_', cleaned)
    return cleaned or "chapter"


# ==========================================================
# MONON PRESET: batch-by-chapter workflow
# ==========================================================

def run_monon_preset():
    """
    Monon preset workflow:
      1. Ask Print vs Display (see below), which decides the grid and
         whether dark slides get auto-inverted.
      2. Scan a folder for PDFs.
      3. Skip any file that's already this tool's own output (see
         parse_chapter_and_class / OWN_OUTPUT_RE).
      4. Group the rest by chapter/series name, detected across several
         naming conventions (see NAMING_PATTERNS); anything unrecognized
         is kept as its own standalone group rather than silently merged.
      5. For each file, strip the first and last page.
      6. Merge all files within a chapter into one document.
      7. Impose: A4, grayscale, high contrast (140%). Each chapter gets its
         own cover page (chapter name as title, binding margin baked in).

    Print vs Display:
      - Print: one output PDF per chapter, multi-up grid for physical
        printing, smart auto-invert on for dark slides.
        Portrait -> 2 cols x 3 rows/page. Landscape -> 2 cols x 2 rows/page.
      - Display: all chapters squeezed into a single combined output file,
        1 slide per page (full-size, for reading on a screen), colors left
        as-is (no invert -- a screen doesn't need the toner-saving trick
        printing does).
    """
    print("\n--- Monon preset: grayscale, high contrast ---")

    output_type = ask_choice(
        "Output type",
        {"1": "Print (multi-up grid, per-chapter files)",
         "2": "Display (1 slide/page, all chapters combined into one file)"},
        default_key="1",
    )

    if output_type == "1":
        orientation_choice = ask_choice(
            "Print orientation",
            {"1": "Portrait (2 cols x 3 rows/page)",
             "2": "Landscape (2 cols x 2 rows/page)"},
            default_key="2",
        )
        if orientation_choice == "1":
            orientation, rows, cols = "portrait", 3, 2
        else:
            orientation, rows, cols = "landscape", 2, 2
        dark_mode = "smart"
        # Grayscale + contrast boost + binding margin are a Print-only
        # thing (they're about saving toner and surviving a physical
        # bind); Display is meant to be read on a screen as-is.
        color_mode = "grayscale"
        contrast = 140
        binding_margin_pt = 10 * MM_TO_PT
    else:
        orientation, rows, cols = "portrait", 1, 1
        dark_mode = "none"
        color_mode = "color"
        contrast = 100
        binding_margin_pt = 0

    folder = ask("PDF folder to scan (Enter for current directory): ", ".")
    all_pdfs = sorted(glob.glob(str(Path(folder).expanduser() / "*.pdf")))

    if not all_pdfs:
        print(f"\nNo PDFs found in '{folder}'.")
        return

    print(f"\nFound {len(all_pdfs)} PDF(s).")
    chapters, skipped = group_pdfs_by_chapter(all_pdfs)

    if skipped:
        print(f"\nSkipping {len(skipped)} file(s) that already carry this tool's "
              f"own output marker (\"_nothi_\") -- looks like earlier monon output:")
        for p in skipped:
            print(f"  - {Path(p).name}")

    print(f"\nDetected {len(chapters)} chapter group(s):")
    for chapter, files, kinds in chapters:
        names = ", ".join(Path(f).name for f in files)
        note = "  [no numbering pattern recognized - treated as standalone]" \
            if kinds == {"unrecognized"} else ""
        print(f"  - {chapter}  ({len(files)} file(s): {names}){note}")

    if not ask_yes_no("\nProceed with this grouping?", "y"):
        print("Cancelled.")
        return

    base_opts = dict(MONON_OPTS)
    base_opts.update(orientation=orientation, rows=rows, cols=cols, dark_mode=dark_mode)
    pagesize_tuple = get_pagesize(base_opts["paper_size"], orientation)

    if output_type == "1":
        # Print: one cover + one output file per chapter. Header carries the
        # chapter name so loose printed sheets can still be identified;
        # footer is left for the reader's own notes (e.g. a class code),
        # kept out of the page number's corner (see BatchedPdfWriter._annotate).
        for chapter, files, _kinds in chapters:
            print(f"\n=== Processing chapter: {chapter} ===")
            collection = SourceCollection(files, strip_first_last=True)

            if collection.total_pages == 0:
                print(f"  No pages left for '{chapter}' after trimming; skipping.")
                collection.close()
                continue

            opts = dict(base_opts, header=chapter)
            cover_pdf_path = create_cover_page(
                title=chapter,
                subtitle=f"{len(files)} file(s) merged",
                note="",
                pagesize=pagesize_tuple,
                binding_margin_pt=base_opts["binding_margin_pt"],
            )

            output_name = f"{safe_filename_stem(chapter)}_nothi_monon.pdf"
            impose(collection, output_name, opts, cover_pdf=cover_pdf_path)
            collection.close()
            os.remove(cover_pdf_path)
            _trim_memory()
            print(f"  Saved: {output_name}")
            report_memory(prefix="  ")

        print("\nAll chapters processed.")

    else:
        # Display: everything squeezed into one combined file with one cover.
        all_files = [p for _chapter, files, _kinds in chapters for p in files]
        collection = SourceCollection(all_files, strip_first_last=True)

        if collection.total_pages == 0:
            print("\nNo pages left after trimming; nothing to export.")
            collection.close()
            return

        chapter_names = ", ".join(chapter for chapter, _files, _kinds in chapters)
        opts = dict(base_opts, header="")
        cover_pdf_path = create_cover_page(
            title="Combined",
            subtitle=f"{len(chapters)} chapter(s)",
            note=chapter_names,
            pagesize=pagesize_tuple,
            binding_margin_pt=base_opts["binding_margin_pt"],
        )

        output_name = "combined_nothi_monon_display.pdf"
        impose(collection, output_name, opts, cover_pdf=cover_pdf_path)
        collection.close()
        os.remove(cover_pdf_path)
        _trim_memory()
        print(f"\nSaved: {output_name}")
        report_memory()


# ==========================================================
# USER INPUT HELPERS
# ==========================================================

def ask(prompt, default=None):
    val = input(prompt).strip()
    return val if val else default


def ask_choice(prompt, choices, default_key=None):
    """choices: dict key -> label"""
    print(f"\n{prompt}")
    for k, v in choices.items():
        marker = " (default)" if k == default_key else ""
        print(f"  {k}. {v}{marker}")
    while True:
        c = input("Select: ").strip() or default_key
        if c in choices:
            return c
        print("Invalid choice.")


def ask_yes_no(prompt, default="n"):
    val = input(f"{prompt} (y/n) [{default}]: ").strip().lower() or default
    return val == "y"


def ask_positive_int(prompt, default=None):
    while True:
        raw = input(prompt).strip()
        if not raw and default is not None:
            return default
        try:
            value = int(raw)
            if value > 0:
                return value
        except ValueError:
            pass
        print("Enter a positive integer.")


def ask_float(prompt, default):
    raw = input(f"{prompt} [{default}]: ").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def resolve_input_paths(raw):
    """
    Accepts comma-separated paths and/or glob patterns, returns a de-duplicated,
    order-preserved list of existing file paths.
    """
    paths = []
    seen = set()
    for chunk in raw.split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        matches = glob.glob(chunk) if any(c in chunk for c in "*?[]") else [chunk]
        for m in matches:
            p = str(Path(m).expanduser())
            if p not in seen and Path(p).exists():
                seen.add(p)
                paths.append(p)
    return paths


# ==========================================================
# BANNER
# ==========================================================

def banner():
    print()
    print("====================================")
    print("            NOTHI")
    print("  PDF Preprocessing + Imposition")
    print("====================================")


# ==========================================================
# WIZARD
# ==========================================================

def run_wizard():
    banner()

    setup_choice = ask_choice(
        "Setup mode",
        {
            "1": "Manual setup (customize every option)",
            "2": "Presets",
        },
        default_key="1",
    )
    if setup_choice == "2":
        preset_choice = ask_choice(
            "Presets",
            {
                "1": "Monon (only one as of now)",
            },
            default_key="1",
        )
        if preset_choice == "1":
            run_monon_preset()
        return

    raw_paths = ask("\nSource PDF(s) (comma-separated, globs like *.pdf allowed): ")
    input_paths = resolve_input_paths(raw_paths)

    if not input_paths:
        print("\nNo valid files found.")
        return

    print(f"\nFound {len(input_paths)} file(s):")
    for p in input_paths:
        print(f"  - {p}")

    batch_mode = "single"
    if len(input_paths) > 1:
        batch_mode = ask_choice(
            "Multiple files selected. How should they be handled?",
            {
                "1": "Merge all inputs first, then process as one document -> single output file",
                "2": "Process each input separately (same settings), then merge the results -> single output file",
                "3": "Process each input separately (same settings), keep as separate output files",
            },
            default_key="1",
        )
        batch_mode = {"1": "merge_inputs", "2": "process_then_merge", "3": "process_separate"}[batch_mode]

    # ---------------- shared settings ----------------

    grid_choice = ask_choice(
        "Grid preset",
        {**GRID_PRESETS_LABELS(), "5": "Custom"},
        default_key="1",
    )
    if grid_choice == "5":
        rows = ask_positive_int("Rows: ")
        cols = ask_positive_int("Columns: ")
    else:
        rows, cols = GRID_PRESETS[grid_choice]

    auto_orientation = ask_yes_no("Auto-detect orientation from grid shape?", "y")
    if auto_orientation:
        orientation = "portrait" if rows >= cols else "landscape"
        print(f"  -> using {orientation}")
    else:
        orientation = ask_choice("Orientation", {"1": "Portrait", "2": "Landscape"}, "1")
        orientation = "portrait" if orientation == "1" else "landscape"

    paper_choice = ask_choice(
        "Paper size", {"1": "A4", "2": "A5", "3": "Letter", "4": "Legal"}, "1"
    )
    paper_size = {"1": "A4", "2": "A5", "3": "LETTER", "4": "LEGAL"}[paper_choice]

    crop_choice = ask_choice(
        "Crop margins", {"1": "None", "2": "Auto (detect content bbox)", "3": "Custom"}, "1"
    )
    crop = {"1": "none", "2": "auto", "3": "custom"}[crop_choice]
    crop_margin_pt = 0
    if crop == "custom":
        crop_margin_pt = ask_float("Custom crop margin (mm)", 10) * MM_TO_PT

    rotate_choice = ask_choice(
        "Rotate pages",
        {"1": "Keep original", "2": "Auto (match target orientation)", "3": "Fixed angle"},
        "1",
    )
    rotate = {"1": "none", "2": "auto", "3": "fixed"}[rotate_choice]
    rotate_angle = 0
    if rotate == "fixed":
        angle_choice = ask_choice("Angle", {"1": "90", "2": "180", "3": "270"}, "1")
        rotate_angle = {"1": 90, "2": 180, "3": 270}[angle_choice]

    color_choice = ask_choice(
        "Color mode", {"1": "Color", "2": "Grayscale", "3": "Black & White"}, "1"
    )
    color_mode = {"1": "color", "2": "grayscale", "3": "bw"}[color_choice]

    dark_choice = ask_choice(
        "Dark background handling",
        {"1": "None", "2": "Full invert (all pages)", "3": "Smart (dark slides only)"},
        "1",
    )
    dark_mode = {"1": "none", "2": "invert", "3": "smart"}[dark_choice]

    contrast_choice = ask_choice("Contrast boost", {"1": "100%", "2": "120%", "3": "140%"}, "1")
    contrast = {"1": 100, "2": 120, "3": 140}[contrast_choice]

    spacing_mm = ask_float("Spacing between slides (mm)", 2)
    outer_margin_mm = ask_float("Outer page margin (mm)", 10)
    binding_margin_mm = ask_float("Extra binding margin, alternating sides (mm, 0 to disable)", 0)

    border = ask_yes_no("Draw a border around each slide?", "n")
    booklet = ask_yes_no("Booklet mode (2-up saddle-stitch page reordering)?", "n")
    if booklet and (rows, cols) not in [(1, 2), (2, 1)]:
        print("  Note: booklet mode is designed for a 1x2 / 2x1 grid; proceeding anyway.")

    page_numbers = ask_yes_no("Add page numbers?", "n")
    header = ask("Header text (optional): ", "")
    footer = ask("Footer text (optional): ", "")

    cover_choice = ask_yes_no("Add a cover page?", "n")
    cover_title = cover_subtitle = cover_note = ""
    if cover_choice:
        cover_title = ask("  Title: ", "")
        cover_subtitle = ask("  Subtitle (optional): ", "")
        cover_note = ask("  Extra text (optional): ", "")

    raster_dpi = 200

    opts = dict(
        rows=rows, cols=cols, orientation=orientation, paper_size=paper_size,
        crop=crop, crop_margin_pt=crop_margin_pt,
        rotate=rotate, rotate_angle=rotate_angle,
        color_mode=color_mode, dark_mode=dark_mode, contrast=contrast,
        spacing_pt=spacing_mm * MM_TO_PT, outer_margin_pt=outer_margin_mm * MM_TO_PT,
        binding_margin_pt=binding_margin_mm * MM_TO_PT,
        border=border, booklet=booklet,
        page_numbers=page_numbers, header=header, footer=footer,
        raster_dpi=raster_dpi,
    )

    pagesize_tuple = get_pagesize(paper_size, orientation)

    cover_pdf_path = None
    if cover_choice:
        cover_pdf_path = create_cover_page(
            cover_title, cover_subtitle, cover_note, pagesize_tuple,
            binding_margin_pt=binding_margin_mm * MM_TO_PT,
        )

    # ---------------- run pipeline per batch mode ----------------

    if batch_mode in ("single", "merge_inputs"):
        run_single_output(input_paths, opts, cover_pdf_path)

    elif batch_mode == "process_then_merge":
        temp_outputs = []
        for p in input_paths:
            out_name = build_output_name(Path(p).stem, opts)
            tmp_out = str(Path(tempfile.gettempdir()) / out_name)
            run_single_output([p], opts, cover_pdf_path, output_override=tmp_out)
            temp_outputs.append(tmp_out)

        # Stream the per-file outputs together the same bounded-memory way,
        # rather than inserting every one of them into a single in-memory
        # fitz.Document before the final save.
        final_name = f"nothi_merged_{len(input_paths)}files.pdf"
        shutil.copy(temp_outputs[0], final_name)
        for t in temp_outputs[1:]:
            running = fitz.open(final_name)
            addition = fitz.open(t)
            running.insert_pdf(addition)
            addition.close()
            tmp_out = final_name + ".tmp"
            running.save(tmp_out, garbage=4, deflate=True, clean=True)
            running.close()
            os.replace(tmp_out, final_name)
            _trim_memory()
        for t in temp_outputs:
            try:
                os.remove(t)
            except OSError:
                pass
        print(f"\nDone.\nSaved merged output: {final_name}")
        report_memory()

    elif batch_mode == "process_separate":
        for p in input_paths:
            run_single_output([p], opts, cover_pdf_path)

    else:
        raise ValueError(f"Unknown batch mode: {batch_mode}")


def GRID_PRESETS_LABELS():
    return {
        "1": "2 slides/page (1x2)",
        "2": "4 slides/page (2x2)",
        "3": "6 slides/page (2x3)",
        "4": "8 slides/page (2x4)",
    }


def run_single_output(paths, opts, cover_pdf_path, output_override=None):
    """
    Build one output PDF from one or more source paths.
    If more than one path is given, their pages are treated as one
    concatenated sequence (this is the 'merge inputs, process once'
    behavior) -- without physically copying every source page into a new
    in-memory document; see SourceCollection.
    """
    collection = SourceCollection(paths)

    if collection.total_pages == 0:
        print(f"\nNo pages found in the given input(s); skipping.")
        collection.close()
        return

    if output_override:
        output_name = output_override
    elif len(paths) == 1:
        output_name = build_output_name(Path(paths[0]).stem, opts)
    else:
        output_name = build_output_name("combined", opts)

    impose(collection, output_name, opts, cover_pdf=cover_pdf_path)
    collection.close()
    _trim_memory()

    if not output_override:
        print(f"\nDone.\nSaved: {output_name}")
        report_memory()


# ==========================================================
# MAIN
# ==========================================================

def main():
    try:
        run_wizard()
    except KeyboardInterrupt:
        print("\n\nCancelled.")
        sys.exit(1)


if __name__ == "__main__":
    main()