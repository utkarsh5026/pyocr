"""Document storage and everything that touches PyMuPDF.

A "document" is any file PyMuPDF can open: PDF, XPS, EPUB, CBZ, FB2, MOBI,
SVG and raster images (PNG, JPEG, TIFF, BMP, GIF, ...). Raster images open as
a single-page document (multi-frame TIFFs as several pages), so the rest of
the app never needs to special-case them.

On disk, each upload lives in its own folder::

    data/documents/<doc_id>/
        meta.json          # filename, page count, ...
        pages.json         # per-page facts (size, text-layer chars, ...); derived, rebuilt if missing
        source.<ext>       # the original bytes, untouched
        ocr/<page>.json    # cached Tesseract result (text + word boxes)
        ocr/<engine>/<page>.json  # cached result of another OCR engine (EasyOCR, ...)
        llm/<page>/<key>.json   # cached LLM transcriptions
        native/<library>/<page>.json  # text layer as another PDF library reads it (pypdf, ...)

Page numbers are **0-based** everywhere in the Python/HTTP API; the UI adds 1
when displaying them.

PyMuPDF objects are not thread-safe, and FastAPI runs sync endpoints in a
thread pool, so every access to an open ``pymupdf.Document`` goes through a
per-document lock.
"""

from __future__ import annotations

import hashlib
import logging
import queue
import re
import shutil
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Iterable, Iterator
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import pymupdf

from .jsonfile import clean_text, read_cache, read_json, write_json

# Extensions PyMuPDF understands. Used to give the file a proper suffix so
# PyMuPDF picks the right parser, and to reject obviously wrong uploads early.
SUPPORTED_EXTENSIONS = {
    ".pdf", ".xps", ".oxps", ".epub", ".cbz", ".cbr", ".fb2", ".mobi", ".svg", ".txt",
    ".png", ".jpg", ".jpeg", ".jpx", ".jp2", ".bmp", ".gif", ".tif", ".tiff",
    ".pnm", ".pgm", ".pbm", ".ppm", ".pam", ".psd", ".webp",
}

log = logging.getLogger(__name__)

_DOC_ID_RE = re.compile(r"^[0-9a-f]{32}$")

#: Tesseract (through MuPDF's Leptonica) has process-wide state: two OCR calls on
#: *different* documents still collide ("Attempt to use Leptonica from 2 threads
#: at once"), so the per-document lock is not enough. One Tesseract call at a time.
TESSERACT_LOCK = threading.Lock()


class DocumentError(Exception):
    """Raised for user-facing problems (bad file, unknown id, bad page)."""


class OCRUnavailableError(DocumentError):
    """Raised when an OCR engine can't run here (not installed / not configured)."""


#: The engine whose results live in ``ocr/<page>.json`` (the original layout).
DEFAULT_OCR_ENGINE = "tesseract"
_ENGINE_ID_RE = re.compile(r"^[a-z0-9_]+$")

#: Keys every saved text layer has (see TextLayer.to_json).
_LAYER_KEYS = ("source", "text", "words")

#: Bump when the fields in ``pages.json`` change; older files are then recomputed.
_PAGE_STATS_VERSION = 1
#: What page_stats() reports for a page that can't be read (missing or damaged file).
_UNREADABLE_PAGE = {"width": 612.0, "height": 792.0, "rotation": 0, "native_chars": 0, "image_count": 0,
                    "looks_scanned": True}


@dataclass
class DocumentMeta:
    id: str
    filename: str
    page_count: int
    filetype: str
    is_pdf: bool
    size_bytes: int
    created_at: float
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class Word:
    x0: float
    y0: float
    x1: float
    y1: float
    text: str
    block: int
    line: int

    @property
    def rect(self) -> list[float]:
        return [round(self.x0, 2), round(self.y0, 2), round(self.x1, 2), round(self.y1, 2)]


@dataclass
class TextLayer:
    """Text of one page from one engine, plus word boxes in PDF points."""

    source: str  # "native" | "native:<library>" | "ocr" (Tesseract) | "ocr:<engine>"
    text: str
    words: list[Word]
    elapsed_ms: float | None = None
    #: engine details worth showing: engine id/label, model, language, warnings
    meta: dict[str, Any] = field(default_factory=dict)

    def to_json(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "text": self.text,
            "elapsed_ms": self.elapsed_ms,
            "meta": self.meta,
            "words": [[*w.rect, w.text, w.block, w.line] for w in self.words],
        }

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> TextLayer:
        words = [Word(*row[:4], text=row[4], block=row[5], line=row[6]) for row in data["words"]]
        return cls(source=data["source"], text=data["text"], words=words, elapsed_ms=data.get("elapsed_ms"),
                   meta=data.get("meta") or {})


@dataclass
class RenderedImage:
    """A rasterised page plus the sizes needed to map pixel boxes back to PDF points."""

    data: bytes
    mime: str  # "image/png" | "image/jpeg" | "raw" (packed RGB samples)
    width_px: int
    height_px: int
    page_width: float  # PDF points
    page_height: float


def _words_from_page(page: pymupdf.Page, textpage: pymupdf.TextPage | None = None) -> list[Word]:
    raw = page.get_text("words", textpage=textpage, sort=True)
    return [Word(x0, y0, x1, y1, text, block, line) for (x0, y0, x1, y1, text, block, line, _wno) in raw]


class OpenDocument:
    """A stored document with a lazily opened PyMuPDF handle."""

    def __init__(self, folder: Path, meta: DocumentMeta) -> None:
        self.folder = folder
        self.meta = meta
        self._lock = threading.RLock()
        self._doc: pymupdf.Document | None = None
        self._page_stats: list[dict[str, Any]] | None = None
        # Guards computing page_stats() only, so a long pass doesn't hold the PyMuPDF lock (and block renders).
        self._stats_lock = threading.Lock()

    # -- lifecycle -----------------------------------------------------------
    @property
    def source_path(self) -> Path:
        path = next(self.folder.glob("source.*"), None)
        if path is None:
            raise DocumentError(f"the stored file of '{self.meta.filename}' is missing; delete the document and "
                                "upload it again")
        return path

    @property
    def deleted(self) -> bool:
        """Whether the document is gone from disk. Checked there because a job can outlive this object's store entry."""
        return not (self.folder / "meta.json").exists()

    def _writable(self, folder: Path) -> Path:
        """``folder``, created if needed, unless the document was deleted: a late result must not bring it back."""
        if self.deleted:
            raise DocumentError("the document was deleted")
        folder.mkdir(parents=True, exist_ok=True)
        return folder

    def _handle(self) -> pymupdf.Document:
        if self._doc is None or self._doc.is_closed:
            path, problem = self.source_path, None
            try:
                self._doc = pymupdf.open(path)
            except Exception as exc:  # PyMuPDF raises several exception types here
                problem = str(exc)
            if problem is not None:
                # Raised here, not chained: PyMuPDF's exception keeps the file open for as long as it lives, and
                # Windows can't delete an open file, so the damaged document couldn't be removed.
                raise DocumentError(f"the stored file of '{self.meta.filename}' can't be opened ({problem})")
        return self._doc

    def close(self) -> None:
        with self._lock:
            if self._doc is not None and not self._doc.is_closed:
                self._doc.close()
            self._doc = None

    def _page(self, number: int) -> pymupdf.Page:
        if not 0 <= number < self.meta.page_count:
            raise DocumentError(f"page {number} out of range (document has {self.meta.page_count} pages)")
        doc = self._handle()
        try:
            return doc[number]
        except Exception as exc:  # a damaged page; the other pages may be fine
            raise DocumentError(f"page {number + 1} can't be read: the file is damaged ({exc})") from exc

    # -- page info / rendering ----------------------------------------------
    @property
    def _page_stats_path(self) -> Path:
        return self.folder / "pages.json"

    def page_stats(self) -> list[dict[str, Any]]:
        """Facts about every page that never change for a stored file (size, text-layer chars, images).

        Reading them takes a full text extraction per page (seconds for a few thousand pages), so they are
        computed once and kept in ``pages.json``. The file is derived data: a missing, stale or damaged one is
        simply rebuilt, so folders from older versions keep working.
        """
        if self._page_stats is not None:
            return self._page_stats
        with self._stats_lock:  # a second caller waits for the first pass instead of repeating it
            if self._page_stats is not None:
                return self._page_stats
            stats = self._load_page_stats()
            if stats is None:
                stats, readable = [], True
                for n in range(self.meta.page_count):
                    # Lock per page, not for the whole pass: page renders interleave with a
                    # background pass over a large document instead of waiting for all of it.
                    with self._lock:
                        try:
                            stats.append(self._compute_page_stats(self._page(n)))
                        except Exception as exc:  # it counts as empty, so it can't hide the rest of the library
                            log.warning("page %d of %s can't be read: %s", n + 1, self.meta.id, exc)
                            stats.append(dict(_UNREADABLE_PAGE))
                            readable = False
                    time.sleep(0)  # let a waiting render take the lock; re-acquiring at once would starve it
                if self.deleted:
                    raise DocumentError("unknown document")
                if readable:  # else try again next time: the file may have been put back
                    write_json(self._page_stats_path, {"version": _PAGE_STATS_VERSION, "pages": stats},
                               separators=(",", ":"))
            self._page_stats = stats
            return stats

    def _load_page_stats(self) -> list[dict[str, Any]] | None:
        try:
            data = read_json(self._page_stats_path)
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        pages = data.get("pages")
        if data.get("version") != _PAGE_STATS_VERSION or not isinstance(pages, list) \
                or len(pages) != self.meta.page_count:
            return None
        return pages

    @staticmethod
    def _compute_page_stats(page: pymupdf.Page) -> dict[str, Any]:
        native_chars = len(page.get_text().strip())
        image_count = len(page.get_images(full=False))
        return {
            "width": round(page.rect.width, 2),
            "height": round(page.rect.height, 2),
            "rotation": page.rotation,
            "native_chars": native_chars,
            "image_count": image_count,
            # A page with images but (almost) no text layer is almost
            # certainly a scan and needs OCR to be searchable. Raster
            # uploads (PNG/JPEG/...) never have a text layer.
            "looks_scanned": (native_chars < 20 and image_count > 0) or native_chars == 0,
        }

    def page_info(self, number: int) -> dict[str, Any]:
        if not 0 <= number < self.meta.page_count:
            raise DocumentError(f"page {number} out of range (document has {self.meta.page_count} pages)")
        return self.page_infos()[number]

    def page_infos(self) -> list[dict[str, Any]]:
        """:meth:`page_stats` plus which caches each page has, for every page.

        Scans the ``ocr/`` and ``llm/`` folders once instead of probing them page by page.
        """
        stats = self.page_stats()
        ocr: dict[int, list[str]] = {}
        ocr_root = self.folder / "ocr"
        if ocr_root.is_dir():
            for f in ocr_root.glob("*.json"):  # Tesseract, the original layout
                if f.stem.isdigit():
                    ocr.setdefault(int(f.stem), []).append(DEFAULT_OCR_ENGINE)
            for d in sorted(e for e in ocr_root.iterdir() if e.is_dir()):
                for f in d.glob("*.json"):
                    if f.stem.isdigit():
                        ocr.setdefault(int(f.stem), []).append(d.name)
        llm: dict[int, int] = {}
        llm_root = self.folder / "llm"
        if llm_root.is_dir():
            for d in llm_root.iterdir():
                if d.is_dir() and d.name.isdigit():
                    llm[int(d.name)] = sum(1 for _ in d.glob("*.json"))
        return [
            {"number": n, **s, "has_ocr_cache": DEFAULT_OCR_ENGINE in ocr.get(n, ()),
             "ocr_engines": ocr.get(n, []), "llm_results": llm.get(n, 0)}
            for n, s in enumerate(stats)
        ]

    def render(self, number: int, dpi: int, fmt: str = "png", max_edge_px: int | None = None,
               jpg_quality: int = 90) -> bytes:
        """Rasterise a page. ``fmt`` is ``png``, ``jpeg`` or ``ppm`` (uncompressed, for further processing)."""
        return self.render_image(number, dpi, fmt, max_edge_px, jpg_quality).data

    def render_image(self, number: int, dpi: int, fmt: str = "png", max_edge_px: int | None = None,
                     jpg_quality: int = 90) -> RenderedImage:
        """Like :meth:`render`, plus pixel and page sizes. ``fmt`` may also be ``raw`` (RGB samples)."""
        with self._lock:
            page = self._page(number)
            if max_edge_px:
                # Pick the largest DPI <= requested that keeps the long edge in bounds.
                long_edge_pt = max(page.rect.width, page.rect.height)
                dpi = max(36, min(dpi, int(max_edge_px * 72 / long_edge_pt)))
            try:
                pix = page.get_pixmap(dpi=dpi, alpha=False, colorspace=pymupdf.csRGB)
            except Exception as exc:  # e.g. a page too large to rasterise at this DPI
                raise DocumentError(f"page {number + 1} can't be rendered at {dpi} DPI ({exc})") from exc
            if fmt == "jpeg":
                data, mime = pix.tobytes("jpeg", jpg_quality=jpg_quality), "image/jpeg"
            elif fmt == "ppm":
                data, mime = pix.tobytes("ppm"), "image/x-portable-pixmap"
            elif fmt == "raw":
                data, mime = bytes(pix.samples), "raw"
            else:
                data, mime = pix.tobytes("png"), "image/png"
            return RenderedImage(data, mime, pix.width, pix.height, page.rect.width, page.rect.height)

    # -- text layers ----------------------------------------------------------
    def native_text(self, number: int) -> TextLayer:
        """Text that is already embedded in the file (no OCR)."""
        with self._lock:
            page = self._page(number)
            t0 = time.perf_counter()
            text = page.get_text("text", sort=True)
            words = _words_from_page(page)
            return TextLayer("native", text, words, elapsed_ms=round((time.perf_counter() - t0) * 1000, 1),
                             meta={"library": "pymupdf", "label": "PyMuPDF", "version": pymupdf.VersionBind})

    def _ocr_cache_path(self, number: int, engine: str = DEFAULT_OCR_ENGINE) -> Path:
        if engine == DEFAULT_OCR_ENGINE:
            return self.folder / "ocr" / f"{number}.json"
        if not _ENGINE_ID_RE.match(engine):
            raise DocumentError(f"bad OCR engine id '{engine}'")
        return self.folder / "ocr" / engine / f"{number}.json"

    def ocr_engines_cached(self, number: int) -> list[str]:
        """Ids of the OCR engines that have a cached result for this page."""
        engines = [DEFAULT_OCR_ENGINE] if self._ocr_cache_path(number).exists() else []
        root = self.folder / "ocr"
        if root.is_dir():
            engines += sorted(d.name for d in root.iterdir() if d.is_dir() and (d / f"{number}.json").exists())
        return engines

    def save_ocr_layer(self, number: int, engine: str, layer: TextLayer) -> None:
        cache = self._ocr_cache_path(number, engine)
        self._writable(cache.parent)
        write_json(cache, layer.to_json())

    def ocr_text(self, number: int, *, dpi: int, language: str, force: bool = False) -> TextLayer:
        """Tesseract OCR via PyMuPDF. Results are cached on disk because OCR is slow."""
        cache = self._ocr_cache_path(number)
        if not force and (data := read_cache(cache, *_LAYER_KEYS)) is not None:
            return TextLayer.from_json(data)
        with self._lock:
            page = self._page(number)
            t0 = time.perf_counter()
            try:
                # full=True OCRs the whole page image, ignoring any existing text
                # layer: that is what we want when judging OCR quality.
                with TESSERACT_LOCK:
                    tp = page.get_textpage_ocr(full=True, dpi=dpi, language=language)
            except RuntimeError as exc:  # raised when tesseract / tessdata is missing
                raise OCRUnavailableError(
                    f"Tesseract OCR is not available ({exc}). Install tesseract-ocr and the "
                    f"'{language}' language pack, or set TESSDATA_PREFIX."
                ) from exc
            text = page.get_text("text", textpage=tp, sort=True)
            words = _words_from_page(page, textpage=tp)
            layer = TextLayer("ocr", text, words, elapsed_ms=round((time.perf_counter() - t0) * 1000, 1),
                              meta={"engine": DEFAULT_OCR_ENGINE, "language": language, "dpi": dpi})
        self.save_ocr_layer(number, DEFAULT_OCR_ENGINE, layer)
        return layer

    def cached_ocr_text(self, number: int, engine: str = DEFAULT_OCR_ENGINE) -> TextLayer | None:
        data = read_cache(self._ocr_cache_path(number, engine), *_LAYER_KEYS)
        return TextLayer.from_json(data) if data is not None else None

    # -- other PDF libraries (see pdftext.py) --------------------------------
    def _native_cache_path(self, number: int, library: str) -> Path:
        if not _ENGINE_ID_RE.match(library):
            raise DocumentError(f"bad PDF library id '{library}'")
        return self.folder / "native" / library / f"{number}.json"

    def cached_native_layer(self, number: int, library: str) -> TextLayer | None:
        data = read_cache(self._native_cache_path(number, library), *_LAYER_KEYS)
        return TextLayer.from_json(data) if data is not None else None

    def save_native_layer(self, number: int, library: str, layer: TextLayer) -> None:
        cache = self._native_cache_path(number, library)
        self._writable(cache.parent)
        write_json(cache, layer.to_json())

    # -- LLM result cache -----------------------------------------------------
    def _llm_dir(self, number: int) -> Path:
        return self.folder / "llm" / str(number)

    @staticmethod
    def llm_cache_key(provider: str, model: str, prompt: str, preprocess: str = "", schema: str = "") -> str:
        """Stable id of one LLM configuration, identical on every page of a document.

        ``preprocess`` is the canonical image-preprocessing spec and ``schema`` the
        canonical JSON of a structured-extraction schema. Each is only mixed into the
        digest when non-empty, so plain transcriptions keep the keys they had before
        those features existed (no orphaned caches).
        """
        material = (f"{provider}\0{model}\0{prompt}" + (f"\0{preprocess}" if preprocess else "")
                    + (f"\0schema={schema}" if schema else ""))
        digest = hashlib.sha256(material.encode()).hexdigest()[:16]
        safe_model = re.sub(r"[^A-Za-z0-9._-]+", "_", model)[:60]
        return f"{provider}__{safe_model}__{digest}"

    def save_llm_result(self, number: int, key: str, result: dict[str, Any]) -> None:
        folder = self._writable(self._llm_dir(number))
        write_json(folder / f"{key}.json", result, indent=1)

    def load_llm_result(self, number: int, key: str) -> dict[str, Any] | None:
        return read_cache(self._llm_dir(number) / f"{key}.json", "text")

    def list_llm_results(self, number: int) -> list[dict[str, Any]]:
        results = []
        for path in self._llm_dir(number).glob("*.json"):
            data = read_cache(path, "text")
            if data is None:
                continue
            data["key"] = path.stem
            results.append(data)
        return sorted(results, key=lambda r: r.get("created_at", 0), reverse=True)

    # -- Jsonify designs (see jsonify.py) -------------------------------------
    # Only the structure and its reasons live here; the values are an ordinary LLM result, found through the
    # schema's cache key. The page a design was made from matters, so designs are stored per page.
    def _design_dir(self, number: int) -> Path:
        return self.folder / "jsonify" / str(int(number))

    def save_design(self, number: int, key: str, design: dict[str, Any]) -> None:
        write_json(self._writable(self._design_dir(number)) / f"{key}.json", design, indent=1)

    def load_design(self, number: int, key: str) -> dict[str, Any] | None:
        return read_cache(self._design_dir(number) / f"{key}.json", "schema", "fields", "provider", "requested_model")

    def list_designs(self, number: int) -> list[dict[str, Any]]:
        """This page's designs, newest first."""
        designs = [{**d, "key": path.stem} for path in self._design_dir(number).glob("*.json")
                   if (d := self.load_design(number, path.stem)) is not None]
        return sorted(designs, key=lambda d: d.get("created_at", 0), reverse=True)

    # -- corrected text (reviewed by a person) --------------------------------
    # A person's verdict on what the page says, built on the Compare page's
    # Review panel. It is the only source that is ground truth rather than a
    # reading, so it is stored apart from the engine caches: corrected/<page>.json.
    def _corrected_path(self, number: int) -> Path:
        return self.folder / "corrected" / f"{int(number)}.json"

    def load_corrected(self, number: int) -> dict[str, Any] | None:
        path = self._corrected_path(number)
        if not path.exists():
            return None
        try:
            return read_json(path)
        except ValueError as exc:  # a person's work: say so instead of hiding it like a cache
            raise DocumentError(f"the corrected text of page {number + 1} is damaged ({path}): repair that file, "
                                "or delete the corrected text") from exc

    def save_corrected(self, number: int, text: str, based_on: list[str] | None = None) -> dict[str, Any]:
        record = {"text": clean_text(text), "updated_at": time.time(), "based_on": list(based_on or [])}
        path = self._corrected_path(number)
        self._writable(path.parent)
        write_json(path, record, indent=1)  # atomic: a half-written file would lose the user's work
        return record

    def delete_corrected(self, number: int) -> bool:
        path = self._corrected_path(number)
        if not path.exists():
            return False
        path.unlink()
        return True

    def corrected_pages(self) -> list[int]:
        folder = self.folder / "corrected"
        if not folder.is_dir():
            return []
        return sorted(int(p.stem) for p in folder.glob("*.json") if p.stem.isdigit())

    def iter_pages(self) -> Iterator[int]:
        return iter(range(self.meta.page_count))


class DocumentStore:
    """Persists uploads under ``root`` and hands out :class:`OpenDocument` objects."""

    def __init__(self, root: Path, max_open: int = 16) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self._open: OrderedDict[str, OpenDocument] = OrderedDict()
        self._max_open = max_open
        self._lock = threading.Lock()
        self._warm_queue: queue.Queue[str] = queue.Queue()
        self._warm_thread: threading.Thread | None = None

    def add(self, filename: str, data: bytes) -> DocumentMeta:
        ext = Path(filename).suffix.lower() or ".pdf"
        if ext not in SUPPORTED_EXTENSIONS:
            raise DocumentError(f"unsupported file type '{ext}'")
        try:
            doc = pymupdf.open(stream=data, filetype=ext.lstrip("."))
        except Exception as exc:  # PyMuPDF raises several exception types here
            raise DocumentError(f"could not open '{filename}': {exc}") from exc
        try:
            if doc.needs_pass:
                raise DocumentError("document is password protected")
            if doc.page_count == 0:
                raise DocumentError("document has no pages")
            if not doc.is_pdf and doc.page_count == 1:
                doc.load_page(0)  # a truncated image opens fine and only fails here
            meta = DocumentMeta(
                id=uuid.uuid4().hex,
                filename=Path(filename).name,
                page_count=doc.page_count,
                filetype=ext.lstrip("."),
                is_pdf=doc.is_pdf,
                size_bytes=len(data),
                created_at=time.time(),
                metadata={k: v for k, v in (doc.metadata or {}).items() if v},
            )
        except DocumentError:
            raise
        except Exception as exc:
            raise DocumentError(f"could not read '{filename}': the file is damaged ({exc})") from exc
        finally:
            doc.close()
        folder = self.root / meta.id
        folder.mkdir(parents=True)
        (folder / f"source{ext}").write_bytes(data)
        write_json(folder / "meta.json", asdict(meta), indent=1)
        return meta

    def get(self, doc_id: str) -> OpenDocument:
        if not _DOC_ID_RE.match(doc_id):
            raise DocumentError("unknown document")
        with self._lock:
            if doc_id in self._open:
                self._open.move_to_end(doc_id)
                return self._open[doc_id]
            folder = self.root / doc_id
            meta_path = folder / "meta.json"
            if not meta_path.exists():
                raise DocumentError("unknown document")
            try:
                doc = OpenDocument(folder, DocumentMeta(**read_json(meta_path)))
            except (OSError, ValueError, TypeError) as exc:
                raise DocumentError(f"this document's {meta_path} is damaged") from exc
            self._open[doc_id] = doc
            while len(self._open) > self._max_open:
                _, evicted = self._open.popitem(last=False)
                evicted.close()
            return doc

    def warm_page_stats(self, doc_id: str) -> None:
        """Queue building ``pages.json`` ahead of the first Overview visit; returns at once.

        One daemon worker does the queued documents in order, outside any request, so a batch upload doesn't
        start a thread per file and a slow pass never holds up the next request on the uploader's connection.
        Best effort: if the document is deleted meanwhile, or anything else fails, the next visit computes it.
        """
        with self._lock:
            if self._warm_thread is None:
                self._warm_thread = threading.Thread(target=self._warm_worker, name="pyocr-page-stats", daemon=True)
                self._warm_thread.start()
        self._warm_queue.put(doc_id)

    def wait_for_warmups(self) -> None:
        """Block until every queued :meth:`warm_page_stats` has finished (for tests and the CLI)."""
        self._warm_queue.join()

    def _warm_worker(self) -> None:
        while True:
            doc_id = self._warm_queue.get()
            try:
                self.get(doc_id).page_stats()
            except Exception:  # noqa: BLE001 - a warm-up must never surface as an error
                log.debug("could not precompute page stats for %s", doc_id, exc_info=True)
            finally:
                self._warm_queue.task_done()

    def existing(self, doc_ids: Iterable[str]) -> Iterator[OpenDocument]:
        """The documents that can still be opened, for listings: one deleted a moment ago must not fail the page."""
        for doc_id in doc_ids:
            try:
                yield self.get(doc_id)
            except DocumentError:
                continue

    def list(self) -> list[DocumentMeta]:
        metas = []
        for meta_path in self.root.glob("*/meta.json"):
            try:
                metas.append(DocumentMeta(**read_json(meta_path)))
            except (OSError, ValueError, TypeError):
                continue
        return sorted(metas, key=lambda m: m.created_at, reverse=True)

    def delete(self, doc_id: str) -> None:
        doc = self.get(doc_id)
        with self._lock:
            self._open.pop(doc_id, None)
        doc.close()
        # The source goes first: on Windows it can't be deleted while something reads it, and then nothing else
        # has been touched and the document stays in the library.
        try:
            for source in doc.folder.glob("source.*"):
                source.unlink(missing_ok=True)
        except PermissionError as exc:
            raise DocumentError(f"'{doc.meta.filename}' is in use; wait for running jobs or downloads to finish and "
                                "delete it again") from exc
        # Then meta.json: from here on the document is unknown and running jobs can't write to it.
        (doc.folder / "meta.json").unlink(missing_ok=True)
        shutil.rmtree(doc.folder, ignore_errors=True)
        if doc.folder.exists():
            log.warning("some files of the deleted document %s are still in use; remove %s by hand", doc_id, doc.folder)
