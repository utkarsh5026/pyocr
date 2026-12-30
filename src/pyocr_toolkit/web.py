"""Server-rendered HTML pages.

Each page is a normal URL you can bookmark, share or open in a new tab. The
templates render the layout and anything cheap to compute; interactive parts
(running OCR/LLMs, diffs, search) are small per-page scripts talking to the
JSON API in :mod:`pyocr_toolkit.api`.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from . import __version__
from .brands import brand
from .config import Settings
from .documents import DocumentError, DocumentStore
from .jobs import JobManager
from .llm import catalog
from .service import Services
from .workspaces import WorkspaceStore

TEMPLATES = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))


def _filesize(n: int) -> str:
    size = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{n} B"


def _datetime(ts: float) -> str:
    import datetime as dt

    return dt.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")


TEMPLATES.env.filters["filesize"] = _filesize
TEMPLATES.env.filters["datetime"] = _datetime
TEMPLATES.env.globals["version"] = __version__
TEMPLATES.env.globals["brand_of"] = brand


def render_error(request: Request, status: int, message: str) -> HTMLResponse:
    return TEMPLATES.TemplateResponse(request, "error.html", {"status": status, "message": message, "nav": ""},
                                      status_code=status)


def build_web(settings: Settings, store: DocumentStore, services: Services, jobs: JobManager,
              workspaces: WorkspaceStore) -> APIRouter:
    web = APIRouter(include_in_schema=False)

    def page(request: Request, template: str, nav: str, **ctx) -> HTMLResponse:
        return TEMPLATES.TemplateResponse(request, template, {"nav": nav, **ctx})

    def summary(doc_id: str, memberships: dict | None = None) -> dict:
        doc = store.get(doc_id)
        n = doc.meta.page_count
        # page_stats() is cached in pages.json, so this stays cheap on large documents.
        native = {p for p, s in enumerate(doc.page_stats()) if not s["looks_scanned"]}
        ocr = {p for p in range(n) if doc.ocr_engines_cached(p)}
        llm = {p for p in range(n) if doc.list_llm_results(p)}
        missing = n - len(native | ocr | llm)  # pages with no text from any source
        status = "complete" if missing == 0 else "scanned" if not native else "partial"
        if memberships is None:
            memberships = workspaces.memberships()
        in_ws = [{"id": w.id, "name": w.name} for w in memberships.get(doc_id, [])]
        return {**doc.meta.__dict__, "native_pages": len(native), "ocr_pages": len(ocr),
                "llm_pages": len(llm), "missing_pages": missing, "status": status, "workspaces": in_ws}

    def summaries(doc_ids, memberships: dict) -> list[dict]:
        """For listings: skips a document that was deleted while the page was being built."""
        out = []
        for doc_id in doc_ids:
            try:
                out.append(summary(doc_id, memberships))
            except DocumentError:
                continue
        return out

    def ws_summary(ws, memberships: dict) -> dict:
        docs = summaries(ws.doc_ids, memberships)
        return {"id": ws.id, "name": ws.name, "created_at": ws.created_at, "updated_at": ws.updated_at,
                "docs": docs, "page_count": sum(d["page_count"] for d in docs),
                "missing_pages": sum(d["missing_pages"] for d in docs),
                "size_bytes": sum(d["size_bytes"] for d in docs)}

    @web.get("/", response_class=HTMLResponse)
    def home(request: Request):
        memberships = workspaces.memberships()
        recent = summaries([m.id for m in store.list()[:6]], memberships)
        recent_ws = [ws_summary(w, memberships) for w in workspaces.list()[:4]]
        configured = [p for p in services.providers.values() if p.configured]
        return page(request, "home.html", "home", recent=recent, configured=configured,
                    providers=list(services.providers.values()),
                    tesseract=shutil.which("tesseract") is not None, total_docs=len(store.list()),
                    recent_ws=recent_ws, ocr_engines=list(services.ocr_engines.values()))

    @web.get("/documents", response_class=HTMLResponse)
    def library(request: Request):
        memberships = workspaces.memberships()
        return page(request, "library.html", "library", docs=summaries([m.id for m in store.list()], memberships),
                    spaces=workspaces.list())

    @web.get("/workspaces", response_class=HTMLResponse)
    def workspaces_view(request: Request):
        memberships = workspaces.memberships()
        return page(request, "workspaces.html", "workspaces",
                    spaces=[ws_summary(w, memberships) for w in workspaces.list()])

    @web.get("/workspaces/{ws_id}", response_class=HTMLResponse)
    def workspace_detail(request: Request, ws_id: str):
        memberships = workspaces.memberships()
        return page(request, "workspace_detail.html", "workspaces",
                    ws=ws_summary(workspaces.get(ws_id), memberships))

    @web.get("/documents/{doc_id}", response_class=HTMLResponse)
    def overview(request: Request, doc_id: str):
        doc = store.get(doc_id)
        return page(request, "document.html", "library", doc=summary(doc_id),
                    sources=services.list_sources(doc), doc_tab="overview")

    @web.get("/documents/{doc_id}/pages/{page_no}", response_class=HTMLResponse)
    def workspace(request: Request, doc_id: str, page_no: int):
        doc = store.get(doc_id)
        page_no = max(1, min(page_no, doc.meta.page_count))
        return page(request, "workspace.html", "library", doc=summary(doc_id), page_no=page_no,
                    doc_tab="pages")

    @web.get("/documents/{doc_id}/pages")
    def workspace_first(doc_id: str):
        store.get(doc_id)
        return RedirectResponse(f"/documents/{doc_id}/pages/1")

    @web.get("/documents/{doc_id}/text", response_class=HTMLResponse)
    def reader(request: Request, doc_id: str):
        doc = store.get(doc_id)
        return page(request, "reader.html", "library", doc=summary(doc_id),
                    sources=services.list_sources(doc), doc_tab="text")

    @web.get("/documents/{doc_id}/compare", response_class=HTMLResponse)
    def compare_view(request: Request, doc_id: str):
        doc = store.get(doc_id)
        return page(request, "compare.html", "library", doc=summary(doc_id),
                    sources=services.list_sources(doc), doc_tab="compare")

    @web.get("/search", response_class=HTMLResponse)
    def search_view(request: Request, q: str = ""):
        return page(request, "search.html", "search", q=q)

    @web.get("/jobs", response_class=HTMLResponse)
    def jobs_view(request: Request):
        names = {m.id: m.filename for m in store.list()}
        return page(request, "jobs.html", "jobs", jobs=[j.to_json() for j in jobs.list()], names=names)

    @web.get("/providers", response_class=HTMLResponse)
    def providers_view(request: Request):
        tesseract = shutil.which("tesseract")
        langs: list[str] = []
        version = ""
        if tesseract:
            try:
                out = subprocess.run([tesseract, "--list-langs"], capture_output=True, text=True, timeout=10)
                langs = [ln.strip() for ln in out.stdout.splitlines()[1:] if ln.strip()]
                ver = subprocess.run([tesseract, "--version"], capture_output=True, text=True, timeout=10)
                version = (ver.stdout or ver.stderr).splitlines()[0] if (ver.stdout or ver.stderr) else ""
            except (OSError, subprocess.SubprocessError):
                pass
        provs = list(services.providers.values())
        return page(request, "providers.html", "providers", providers=provs,
                    cred_status={o.id: services.credentials.status(o) for o in [*provs, *services.ocr_engines.values()]},
                    credentials_path=services.credentials.path,
                    engines=[e.describe() for e in services.ocr_engines.values()],
                    tesseract=tesseract, tesseract_langs=langs, tesseract_version=version, settings=settings)

    @web.get("/models", response_class=HTMLResponse)
    def models_view(request: Request, provider: str = "", q: str = ""):
        provs = list(services.providers.values())
        return page(request, "models.html", "models", providers=provs, provider=provider, q=q,
                    ratings=catalog.RATINGS, sources=catalog.SOURCES, updated=catalog.CATALOG_UPDATED)

    @web.get("/leaderboard", response_class=HTMLResponse)
    def leaderboard_view(request: Request, workspace: str = ""):
        return page(request, "leaderboard.html", "leaderboard", spaces=workspaces.list(), workspace=workspace)

    @web.get("/help", response_class=HTMLResponse)
    def help_view(request: Request):
        return page(request, "help.html", "help")

    return web
