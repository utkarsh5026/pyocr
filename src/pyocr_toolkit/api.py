"""JSON API (under ``/api``) and the application factory.

Run with ``pyocr serve`` (or ``uvicorn pyocr_toolkit.api:app``), then open
http://127.0.0.1:8000. Interactive API docs live at ``/docs``.
"""

from __future__ import annotations

import json
import re
import shutil
from dataclasses import asdict
from pathlib import Path
from typing import Literal
from urllib.parse import quote

import pymupdf
from fastapi import APIRouter, FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import __version__, compare, export, extract, search
from .brands import brands_json
from .config import Settings, get_settings
from .documents import DEFAULT_OCR_ENGINE, DocumentError, DocumentStore, OCRUnavailableError, OpenDocument
from .hosts import host_allowed
from .jobs import JobManager
from .llm import MAX_PAGES_PER_REQUEST, PROMPT_MODES, ProviderError, build_providers, catalog
from .ocr import build_ocr_engines
from .pdftext import DEFAULT_TEXT_LIBRARY, native_source_id
from .preprocess import Preprocess, presets_json, process_bytes
from .remote import MAX_LOCATIONS, import_remote
from .service import LLMSpec, Services, ocr_source_id, parse_pages
from .workspaces import WorkspaceStore, ingest, suggest_names

STATIC_DIR = Path(__file__).parent / "static"


# ---------------------------------------------------------------- bodies
class LLMRunBody(BaseModel):
    provider: str
    model: str | None = None
    prompt_mode: str = "verbatim"
    custom_prompt: str | None = None
    preprocess: str | None = Field(None, description="image preprocessing, e.g. 'gray;contrast=1.5' or a preset id")
    pages_per_request: int = Field(1, ge=1, le=MAX_PAGES_PER_REQUEST,
                                   description="pages sent together in one LLM request (1 = one page per request)")
    extract_schema: str | dict | None = Field(
        None, description="for prompt_mode 'extract' or 'jsonify': a preset id ('invoice', 'receipt', 'form') or a JSON Schema")
    force: bool = False

    def spec(self) -> LLMSpec:
        schema = self.extract_schema
        if isinstance(schema, dict):
            schema = json.dumps(schema, ensure_ascii=False)
        return LLMSpec(self.provider, self.model, self.prompt_mode, self.custom_prompt,
                       preprocess=self.preprocess or "", pages_per_request=self.pages_per_request,
                       extract_schema=schema or "")


class JsonifyBody(BaseModel):
    provider: str
    model: str | None = None
    preprocess: str | None = Field(None, description="image preprocessing, e.g. 'gray;contrast=1.5' or a preset id")
    goal: str = Field("", max_length=2000, description="what the data is for, in plain words (optional); it steers the design")
    fill: bool = Field(True, description="also fill the structure from the page (a second model call)")
    force: bool = False


class DraftSchemaBody(BaseModel):
    description: str = Field(..., max_length=4000, description="what to extract, in plain words")
    provider: str
    model: str | None = None
    current_schema: str | None = Field(None, max_length=50_000, description="change this schema instead of starting over")
    doc_id: str | None = Field(None, description="show the model a page of this document")
    page: int = Field(0, ge=0, description="0-based page of doc_id")


class SchemaCheckBody(BaseModel):
    extract_schema: str | dict
    provider: str | None = Field(None, description="add a note on how this provider/model handles the schema")
    model: str | None = None


class TextRef(BaseModel):
    source: Literal["native", "ocr", "llm", "corrected"]
    #: for ``llm``: cache key of a stored result (``None`` -> most recent one)
    key: str | None = None
    #: for ``ocr``: engine id (``None`` -> Tesseract)
    engine: str | None = None
    #: for ``native``: PDF library id (``None`` -> PyMuPDF; see /api/config ``text_libraries``)
    library: str | None = None

    @property
    def source_id(self) -> str:
        if self.source == "native":
            return native_source_id(self.library or DEFAULT_TEXT_LIBRARY)
        if self.source == "ocr":
            return ocr_source_id(self.engine or DEFAULT_OCR_ENGINE)
        return f"llm:{self.key}" if self.source == "llm" and self.key else self.source


class CorrectedBody(BaseModel):
    text: str = Field(..., description="the page's text as a person confirmed it")
    based_on: list[str] = Field(default_factory=list, description="source ids it was reviewed from")


class CompareBody(BaseModel):
    reference: TextRef = Field(default_factory=lambda: TextRef(source="llm"))
    hypothesis: TextRef = Field(default_factory=lambda: TextRef(source="ocr"))
    ignore_case: bool = False
    ignore_punctuation: bool = False
    diff: bool = True


class JobBody(BaseModel):
    kind: Literal["ocr", "llm"]
    pages: str | None = Field(None, description="1-based page ranges like '1-3,7'; empty = all pages")
    force: bool = False
    llm: LLMRunBody | None = None
    engine: str = Field(DEFAULT_OCR_ENGINE, description="OCR engine id for kind=ocr (see /api/config)")


class WorkspaceBody(BaseModel):
    name: str | None = Field(None, description="empty = a suggested name such as 'festive-albattani'")
    doc_ids: list[str] = Field(default_factory=list)


class WorkspaceRenameBody(BaseModel):
    name: str


class WorkspaceDocsBody(BaseModel):
    doc_ids: list[str]


class SuggestNamesBody(BaseModel):
    filenames: list[str] = Field(default_factory=list)
    count: int = Field(4, ge=1, le=12)


class ProviderTestBody(BaseModel):
    model: str | None = None


class ImportBody(BaseModel):
    #: s3://bucket/key, s3://bucket/folder/ or http(s):// links (S3 presigned URLs work)
    urls: list[str] = Field(..., min_length=1, max_length=MAX_LOCATIONS)
    workspace_id: str | None = None
    #: create a workspace with this name for what was imported (only if something was)
    workspace_name: str | None = Field(None, max_length=80)


class CredentialsBody(BaseModel):
    #: env var name -> new value; empty / missing = keep the current value
    values: dict[str, str | None] = Field(default_factory=dict)
    #: env var names to forget, falling back to the environment / built-in default
    clear: list[str] = Field(default_factory=list)


def _require_same_origin(request: Request) -> None:
    """Refuse cross-site writes. There's no auth (localhost only), so without this any web
    page open in the same browser could POST new endpoints/keys to the local server."""
    origin = request.headers.get("origin") or request.headers.get("referer")
    if origin:
        from urllib.parse import urlsplit

        if urlsplit(origin).netloc != request.headers.get("host"):
            raise HTTPException(403, "cross-origin request refused; open pyocr in this browser tab instead")
    if not (request.headers.get("content-type") or "").startswith("application/json"):
        raise HTTPException(415, "send JSON (Content-Type: application/json)")


def _safe_stem(filename: str) -> str:
    # ASCII-only filename: HTTP headers are latin-1 and quotes would break them.
    return re.sub(r"[^A-Za-z0-9._-]+", "_", Path(filename).stem) or "document"


def build_api(settings: Settings, store: DocumentStore, services: Services, jobs: JobManager,
              workspaces: WorkspaceStore) -> APIRouter:
    api = APIRouter(prefix="/api")
    providers = services.providers
    engines = services.ocr_engines

    def get_doc(doc_id: str) -> OpenDocument:
        return store.get(doc_id)

    def parse_pre(spec: str | None) -> Preprocess:
        try:
            return Preprocess.parse(spec)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    def doc_summary(doc: OpenDocument) -> dict:
        """Meta + extraction coverage, used by the library and overview pages."""
        n = doc.meta.page_count
        ocr_pages = llm_pages = 0
        for p in range(n):
            ocr_pages += bool(doc.ocr_engines_cached(p))
            llm_pages += bool(doc.list_llm_results(p))
        return {**doc.meta.__dict__, "ocr_pages": ocr_pages, "llm_pages": llm_pages}

    # ------------------------------------------------------------------ config
    @api.get("/config", tags=["config"])
    def config():
        return {
            "version": __version__,
            "providers": [p.describe() for p in providers.values()],
            "prompt_modes": [{"id": k, "label": v["label"], "prompt": v["system"]} for k, v in PROMPT_MODES.items()],
            "max_pages_per_request": MAX_PAGES_PER_REQUEST,
            "tesseract_available": shutil.which("tesseract") is not None,
            "ocr_engines": [e.describe() for e in engines.values()],
            "text_libraries": [{"id": DEFAULT_TEXT_LIBRARY, "source_id": "native", "label": "PyMuPDF",
                                "description": "The app's own PDF engine (MuPDF).", "available": True,
                                "problem": None, "has_boxes": True, "version": pymupdf.VersionBind},
                               *(lib.describe() for lib in services.text_libraries.values())],
            "brands": brands_json(),
            "tesseract_language": settings.tesseract_language,
            "max_upload_mb": settings.max_upload_mb,
            "preview_dpi": settings.preview_dpi,
            "llm_dpi": settings.llm_dpi,
            "llm_max_edge_px": settings.llm_max_edge_px,
            "ocr_dpi": settings.ocr_dpi,
            "preprocess_presets": presets_json(),
            "extract_presets": extract.presets_json(),
        }

    @api.get("/models", tags=["models"])
    def search_models(q: str = "", provider: str | None = None, rating: str | None = None,
                      include_deprecated: bool = True):
        """Search the built-in catalog of vision models, rated for page transcription."""
        return {
            "updated": catalog.CATALOG_UPDATED,
            "usd_inr_rate": settings.usd_inr_rate,  # prices are USD; the page also shows them in ₹
            "ratings": {k: v[0] for k, v in catalog.RATINGS.items()},
            "sources": [{"label": a, "url": b} for a, b in catalog.SOURCES],
            "models": [m.to_json() for m in catalog.search(q, provider, rating, include_deprecated)],
        }

    @api.get("/models/lookup", tags=["models"])
    def lookup_model(name: str, provider: str | None = None):
        """How well a (possibly custom) model name suits transcription."""
        return catalog.lookup(name, provider)

    @api.get("/providers/{provider_id}/models", tags=["models"])
    async def provider_models(provider_id: str, live: bool = True):
        """Catalog models for a provider plus, where the API allows, the models your key can use."""
        try:
            return await services.provider_models(provider_id, live)
        except ValueError as exc:
            raise HTTPException(404, str(exc)) from exc

    @api.get("/providers/{provider_id}/credentials", tags=["config"])
    def get_credentials(provider_id: str):
        p = providers.get(provider_id)
        if p is None:
            raise HTTPException(404, f"unknown provider '{provider_id}'")
        return {"provider": p.describe(), "settings": services.credentials.status(p)}

    @api.post("/providers/{provider_id}/credentials", tags=["config"])
    def save_credentials(provider_id: str, body: CredentialsBody, request: Request):
        """Save provider settings from the UI (stored in DATA_DIR/credentials.json, never echoed back)."""
        _require_same_origin(request)
        try:
            services.credentials.update(provider_id, body.values, body.clear)
        except ValueError as exc:
            status = 404 if "unknown provider" in str(exc) else 400
            raise HTTPException(status, str(exc)) from exc
        return get_credentials(provider_id)

    @api.get("/ocr-engines/{engine_id}/credentials", tags=["config"])
    def get_engine_credentials(engine_id: str):
        e = engines.get(engine_id)
        if e is None:
            raise HTTPException(404, f"unknown OCR engine '{engine_id}'")
        d = e.describe()
        # same shape as the provider endpoint, so the Providers page handles both
        return {"provider": {**d, "configured": d["available"]}, "settings": services.credentials.status(e)}

    @api.post("/ocr-engines/{engine_id}/credentials", tags=["config"])
    def save_engine_credentials(engine_id: str, body: CredentialsBody, request: Request):
        """Save OCR engine settings from the UI (stored in DATA_DIR/credentials.json, never echoed back)."""
        _require_same_origin(request)
        if engine_id not in engines:
            raise HTTPException(404, f"unknown OCR engine '{engine_id}'")
        try:
            services.credentials.update(engine_id, body.values, body.clear)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return get_engine_credentials(engine_id)

    @api.post("/providers/{provider_id}/test", tags=["config"])
    async def test_provider(provider_id: str, body: ProviderTestBody):
        try:
            return await services.test_provider(provider_id, body.model)
        except ValueError as exc:
            raise HTTPException(404, str(exc)) from exc

    @api.post("/ocr-engines/{engine_id}/test", tags=["config"])
    async def test_ocr_engine(engine_id: str):
        """OCR a small generated image with one engine and report what it read."""
        if engine_id not in engines:
            raise HTTPException(404, f"unknown OCR engine '{engine_id}'")
        return await services.test_ocr_engine(engine_id)

    # --------------------------------------------------------------- documents
    @api.get("/documents", tags=["documents"])
    def list_documents(details: bool = False):
        metas = store.list()
        if not details:
            return [m.__dict__ for m in metas]
        return [doc_summary(doc) for doc in store.existing(m.id for m in metas)]

    @api.post("/documents", status_code=201, tags=["documents"])
    async def upload(file: UploadFile = File(...)):
        data = await file.read()
        if len(data) > settings.max_upload_mb * 1024 * 1024:
            raise HTTPException(413, f"file larger than {settings.max_upload_mb} MB")
        meta = await run_in_threadpool(store.add, file.filename or "upload.pdf", data)
        store.warm_page_stats(meta.id)  # build pages.json now, so the first Overview visit doesn't wait for it
        return meta.__dict__

    @api.post("/uploads", status_code=201, tags=["documents"])
    async def upload_batch(files: list[UploadFile] = File(...), workspace_id: str | None = Form(None)):
        """Upload several files at once; ``.zip`` archives are unpacked. Optionally add them to a workspace.

        Files that can't be opened are reported in ``skipped`` instead of failing the whole batch.
        """
        if workspace_id:
            workspaces.get(workspace_id)  # fail before storing anything
        max_bytes = settings.max_upload_mb * 1024 * 1024
        named = []
        for f in files:
            data = await f.read(max_bytes + 1)
            named.append((f.filename or "upload.pdf", data))
        result = await run_in_threadpool(ingest, store, named, max_bytes=max_bytes)
        for meta in result.documents:
            store.warm_page_stats(meta.id)
        body = result.to_json()
        if workspace_id and result.documents:
            ws = await run_in_threadpool(workspaces.add_documents, workspace_id, [m.id for m in result.documents])
            body["workspace"] = asdict(ws)
        elif workspace_id:
            body["workspace"] = asdict(workspaces.get(workspace_id))
        return body

    @api.post("/imports", status_code=201, tags=["documents"])
    def import_urls(body: ImportBody, request: Request):
        """Import from S3 (``s3://bucket/key``, ``s3://bucket/folder/``) or web links; zips are unpacked.

        S3 uses the AWS_* settings or the standard AWS credential chain (profile, EC2 instance
        role, SageMaker execution role). Locations that fail are listed in ``skipped`` with why.
        Same response as ``POST /api/uploads``.
        """
        _require_same_origin(request)  # it fetches with this machine's AWS identity
        if body.workspace_id:  # fail before fetching anything
            workspaces.get(body.workspace_id)
        elif body.workspace_name and body.workspace_name.strip():
            workspaces.check_new_name(body.workspace_name)
        result = import_remote(store, body.urls, settings)
        for meta in result.documents:
            store.warm_page_stats(meta.id)
        out = result.to_json()
        ids = [m.id for m in result.documents]
        if body.workspace_id:
            ws = workspaces.add_documents(body.workspace_id, ids) if ids else workspaces.get(body.workspace_id)
            out["workspace"] = asdict(ws)
        elif body.workspace_name and body.workspace_name.strip() and ids:
            out["workspace"] = asdict(workspaces.create(body.workspace_name, ids))
        return out

    @api.get("/documents/{doc_id}", tags=["documents"])
    def document(doc_id: str):
        return doc_summary(get_doc(doc_id))

    @api.delete("/documents/{doc_id}", status_code=204, tags=["documents"])
    def delete_document(doc_id: str):
        store.delete(doc_id)
        workspaces.forget_document(doc_id)
        return Response(status_code=204)

    @api.get("/documents/{doc_id}/source", tags=["documents"])
    def source_file(doc_id: str):
        doc = get_doc(doc_id)
        return FileResponse(doc.source_path, filename=doc.meta.filename)

    @api.get("/documents/{doc_id}/pages", tags=["pages"])
    def pages(doc_id: str):
        doc = get_doc(doc_id)
        return doc.page_infos()

    @api.get("/documents/{doc_id}/pages/{page}/image", tags=["pages"])
    def page_image(doc_id: str, page: int, dpi: int = Query(None, ge=36, le=600),
                   preprocess: str | None = Query(None, description="apply image preprocessing (preview / thumbnails)")):
        """Page render for display. With ``preprocess`` the filters run at this ``dpi`` (its own ``dpi=`` step is
        ignored), which is right for thumbnails; use ``/llm-image`` to see exactly what a model receives."""
        doc, pre = get_doc(doc_id), parse_pre(preprocess)
        dpi = dpi or settings.preview_dpi
        if pre.changes_pixels:
            body, mime = process_bytes(doc.render(page, dpi, "ppm"), pre)
        else:
            body, mime = doc.render(page, dpi), "image/png"
        return Response(body, media_type=mime, headers={"Cache-Control": "max-age=3600"})

    @api.get("/documents/{doc_id}/pages/{page}/llm-image", tags=["pages"])
    def page_llm_image(doc_id: str, page: int, preprocess: str | None = None):
        """The exact image an LLM run sends for this page (LLM_DPI, LLM_MAX_EDGE_PX, PNG/JPEG choice, preprocessing).

        Headers describe it, so the UI can show size and cost-relevant facts without decoding it.
        """
        doc, pre = get_doc(doc_id), parse_pre(preprocess)
        body, mime = services.llm_image(doc, page, pre)
        return Response(body, media_type=mime, headers={
            # percent-encoded: header values are latin-1 and the label may contain × or °
            "Cache-Control": "max-age=600", "X-Preprocess": quote(str(pre)), "X-Preprocess-Label": quote(pre.describe()),
        })

    @api.get("/preprocess", tags=["pages"])
    def check_preprocess(spec: str = ""):
        """Validate and normalise a preprocessing spec (400 with a readable message if it's wrong)."""
        return parse_pre(spec).to_json()

    @api.post("/extract/check-schema", tags=["llm"])
    def check_schema(body: SchemaCheckBody):
        """Check a structured-extraction schema as it's being written (always 200; see ``ok``).

        Returns the normalized schema, an ``example`` of the output, ``notes``
        (mistakes with suggestions, what the chosen provider does with the schema),
        and for broken JSON the ``line``/``column`` plus a ``repaired`` version.
        """
        return checked_schema(body.extract_schema, body.provider, body.model)

    def checked_schema(spec: str | dict, provider_id: str | None, model: str | None) -> dict:
        result = extract.check(spec)
        provider = providers.get(provider_id or "")
        if provider is not None and result["ok"]:
            level, message = provider.schema_support((model or provider.default_model or "").strip() or None)
            result["notes"].insert(0, {"level": level, "path": "(provider)", "message": message})
        return result

    @api.post("/extract/draft-schema", tags=["llm"])
    async def draft_schema(body: DraftSchemaBody, request: Request):
        """Draft extraction fields from a plain-words description (a paid model call; not cached).

        Returns the drafted JSON Schema, the model's ``notes``, tokens and cost, and
        the same ``check`` the schema editor shows. Nothing is extracted until the
        user runs the schema on pages.
        """
        _require_same_origin(request)  # it spends money: no cross-site triggering
        doc = get_doc(body.doc_id) if body.doc_id else None
        if doc is not None and body.page >= doc.meta.page_count:
            raise DocumentError(f"page {body.page} out of range")
        try:
            draft = await services.draft_schema(body.provider, body.model, body.description, body.current_schema,
                                                doc, body.page)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        draft["check"] = checked_schema(draft["schema"], body.provider, body.model)
        return draft

    @api.get("/documents/{doc_id}/sources", tags=["text"])
    def sources(doc_id: str):
        """Text sources available for the document (native, OCR, each LLM config) with page coverage."""
        return services.list_sources(get_doc(doc_id))

    # ------------------------------------------------------------- text layers
    @api.get("/documents/{doc_id}/pages/{page}/text/native", tags=["text"])
    def native_text(doc_id: str, page: int, force: bool = False,
                    library: str = Query(DEFAULT_TEXT_LIBRARY, description="PDF library id (see /api/config)")):
        """The page's embedded text layer, read by PyMuPDF (default) or another PDF library."""
        return services.native_layer(get_doc(doc_id), page, library, force=force).to_json()

    @api.get("/documents/{doc_id}/pages/{page}/text/native/libraries", tags=["text"])
    def native_libraries(doc_id: str, page: int):
        """Read this page with every PDF library: did each get text out, how much, how fast."""
        doc = get_doc(doc_id)
        if not 0 <= page < doc.meta.page_count:
            raise DocumentError(f"page {page} out of range (document has {doc.meta.page_count} pages)")
        return services.compare_libraries(doc, page)

    @api.get("/documents/{doc_id}/pages/{page}/text/ocr", tags=["text"])
    def ocr_text(doc_id: str, page: int, force: bool = False, cached_only: bool = False,
                 engine: str = Query(DEFAULT_OCR_ENGINE, description="OCR engine id (see /api/config)")):
        """OCR one page (cached per engine). ``cached_only`` never runs the engine."""
        doc = get_doc(doc_id)
        services.ocr_engine(engine)  # 400 for an unknown engine
        if cached_only:
            layer = doc.cached_ocr_text(page, engine)
            return layer.to_json() if layer else None
        return services.run_ocr_page(doc, page, force=force, engine=engine).to_json()

    @api.get("/documents/{doc_id}/text", tags=["text"])
    def document_text(doc_id: str, source: str = "native"):
        """Every page's text from one source. Missing pages have ``text: null``."""
        doc = get_doc(doc_id)
        return {
            "source": source,
            "label": services.source_label(doc, source),
            "pages": [{"page": n, "text": services.page_text(doc, n, source)} for n in doc.iter_pages()],
        }

    # --------------------------------------------------------------------- LLM
    @api.get("/documents/{doc_id}/pages/{page}/llm", tags=["llm"])
    def llm_results(doc_id: str, page: int):
        return [services.with_cost(r) for r in get_doc(doc_id).list_llm_results(page)]

    @api.post("/documents/{doc_id}/pages/{page}/llm", tags=["llm"])
    async def run_llm(doc_id: str, page: int, body: LLMRunBody):
        doc = get_doc(doc_id)
        if not 0 <= page < doc.meta.page_count:
            raise DocumentError(f"page {page} out of range")
        try:
            services.resolve_spec(body.spec())
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return services.with_cost(await services.run_llm_page(doc, page, body.spec(), force=body.force))

    @api.get("/documents/{doc_id}/pages/{page}/jsonify", tags=["llm"])
    def jsonify_results(doc_id: str, page: int):
        """The page's stored Jsonify designs, newest first, each with its filled ``result`` and ``coverage``."""
        doc = get_doc(doc_id)
        if not 0 <= page < doc.meta.page_count:
            raise DocumentError(f"page {page} out of range")
        return services.list_jsonify(doc, page)

    @api.post("/documents/{doc_id}/pages/{page}/jsonify", tags=["llm"])
    async def jsonify_page(doc_id: str, page: int, body: JsonifyBody, request: Request):
        """Work out the best JSON structure for any page, say why, and fill it in (two paid model calls, cached).

        ``schema`` is ``null`` when there is nothing to structure, e.g. a blank page. To run the same structure on
        other pages, start a job with ``prompt_mode`` ``jsonify`` and this ``schema`` as ``extract_schema``.
        """
        _require_same_origin(request)  # it spends money: no cross-site triggering
        doc = get_doc(doc_id)
        if not 0 <= page < doc.meta.page_count:
            raise DocumentError(f"page {page} out of range")
        try:
            return await services.jsonify_page(doc, page, body.provider, body.model, body.preprocess or "", body.goal,
                                               force=body.force, fill=body.fill)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @api.delete("/documents/{doc_id}/pages/{page}/llm/{key}", status_code=204, tags=["llm"])
    def delete_llm_result(doc_id: str, page: int, key: str):
        doc = get_doc(doc_id)
        folder = (doc.folder / "llm" / str(page)).resolve()
        path = (folder / f"{key}.json").resolve()
        if path.parent != folder or not path.exists():
            raise HTTPException(404, "no such result")
        path.unlink()
        return Response(status_code=204)

    # -------------------------------------------------------------- workspaces
    def ws_json(ws, details: bool = False) -> dict:
        body = asdict(ws)
        docs = list(store.existing(ws.doc_ids))
        metas = [doc.meta for doc in docs]
        body["document_count"] = len(metas)
        body["page_count"] = sum(m.page_count for m in metas)
        if details:
            body["documents"] = [doc_summary(doc) for doc in docs]
        return body

    @api.get("/workspaces", tags=["workspaces"])
    def list_workspaces():
        return [ws_json(w) for w in workspaces.list()]

    @api.post("/workspaces", status_code=201, tags=["workspaces"])
    def create_workspace(body: WorkspaceBody):
        return ws_json(workspaces.create(body.name, body.doc_ids))

    @api.post("/workspaces/suggest-names", tags=["workspaces"])
    def suggest_workspace_names(body: SuggestNamesBody):
        """Name ideas in the ``adjective-scientist`` style, led by one taken from the file names if they share one."""
        taken = [w.name for w in workspaces.list()]
        return {"names": suggest_names(body.filenames, taken=taken, count=body.count)}

    @api.get("/workspaces/{ws_id}", tags=["workspaces"])
    def get_workspace(ws_id: str):
        return ws_json(workspaces.get(ws_id), details=True)

    @api.patch("/workspaces/{ws_id}", tags=["workspaces"])
    def rename_workspace(ws_id: str, body: WorkspaceRenameBody):
        return ws_json(workspaces.rename(ws_id, body.name))

    @api.post("/workspaces/{ws_id}/documents", tags=["workspaces"])
    def add_workspace_documents(ws_id: str, body: WorkspaceDocsBody):
        return ws_json(workspaces.add_documents(ws_id, body.doc_ids))

    @api.delete("/workspaces/{ws_id}/documents/{doc_id}", tags=["workspaces"])
    def remove_workspace_document(ws_id: str, doc_id: str):
        """Take a document out of the workspace. The document itself stays in the library."""
        return ws_json(workspaces.remove_document(ws_id, doc_id))

    @api.delete("/workspaces/{ws_id}", status_code=204, tags=["workspaces"])
    def delete_workspace(ws_id: str, delete_documents: bool = False):
        workspaces.delete(ws_id, delete_documents=delete_documents)
        return Response(status_code=204)

    # -------------------------------------------------------------------- jobs
    @api.post("/documents/{doc_id}/jobs", status_code=202, tags=["jobs"])
    async def start_job(doc_id: str, body: JobBody):
        """Extract many pages in the background (OCR or an LLM). Poll ``/api/jobs/{id}``."""
        doc = get_doc(doc_id)
        try:
            pages_list = parse_pages(body.pages, doc.meta.page_count)
            job = jobs.start(doc.meta.id, body.kind, pages_list,
                             llm=body.llm.spec() if body.llm else None, force=body.force, engine=body.engine)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return job.to_json()

    @api.get("/jobs", tags=["jobs"])
    def list_jobs(doc_id: str | None = None):
        return [j.to_json() for j in jobs.list(doc_id)]

    @api.get("/jobs/{job_id}", tags=["jobs"])
    def get_job(job_id: str):
        job = jobs.get(job_id)
        if not job:
            raise HTTPException(404, "no such job")
        return job.to_json()

    @api.post("/jobs/{job_id}/cancel", tags=["jobs"])
    def cancel_job(job_id: str):
        job = jobs.cancel(job_id)
        if not job:
            raise HTTPException(404, "no such job")
        return job.to_json()

    # ----------------------------------------------------------------- compare
    @api.post("/documents/{doc_id}/pages/{page}/compare", tags=["compare"])
    def compare_page(doc_id: str, page: int, body: CompareBody):
        doc = get_doc(doc_id)
        def text_of(ref: TextRef) -> str:
            # OCR is run on demand (and cached); LLM results must exist already.
            text = services.page_text(doc, page, ref.source_id, run_ocr=True)
            if text is None:
                raise DocumentError(f"no LLM transcription for page {page + 1} yet - run one first")
            return text

        ref_text = text_of(body.reference)
        hyp_text = text_of(body.hypothesis)
        opts = compare.NormalizeOptions(body.ignore_case, body.ignore_punctuation)
        return {
            "reference": {"label": services.source_label(doc, body.reference.source_id), **body.reference.model_dump()},
            "hypothesis": {"label": services.source_label(doc, body.hypothesis.source_id), **body.hypothesis.model_dump()},
            "metrics": compare.score(ref_text, hyp_text, opts),
            "errors": compare.error_breakdown(ref_text, hyp_text, opts),
            "numbers": compare.check_numbers(ref_text, hyp_text),
            "ladder": compare.cer_ladder(ref_text, hyp_text),
            "diff": compare.word_diff(ref_text, hyp_text, opts) if body.diff else None,
        }

    @api.get("/documents/{doc_id}/compare", tags=["compare"])
    def compare_document(doc_id: str, a: str = Query(..., description="reference source id"),
                         b: str = Query(..., description="candidate source id"),
                         ignore_case: bool = True, ignore_punctuation: bool = False):
        """Score source ``b`` against source ``a`` on every page where both exist.

        ``overall`` is micro-averaged (total edits / total reference chars), so
        long pages weigh more than short ones - the honest whole-document number.
        Each scored page also carries ``errors`` (misread / missed / added word
        counts) and ``numbers`` (digit-bearing tokens read exactly); ``overall``
        sums both.
        """
        doc = get_doc(doc_id)
        opts = compare.NormalizeOptions(ignore_case, ignore_punctuation)
        rows, tot_cd, tot_rc, tot_wd, tot_rw, tot_wf = [], 0, 0, 0, 0, 0
        errors = {"misread": 0, "missed": 0, "added": 0}
        numbers = {"total": 0, "correct": 0}
        for n in doc.iter_pages():
            ta, tb = services.page_text(doc, n, a), services.page_text(doc, n, b)
            if ta is None or tb is None:
                rows.append({"page": n, "metrics": None, "missing": [s for s, t in ((a, ta), (b, tb)) if t is None]})
                continue
            m = compare.score(ta, tb, opts)
            tot_cd += m["char_distance"]; tot_rc += m["reference_chars"]
            tot_wd += m["word_distance"]; tot_rw += m["reference_words"]
            tot_wf += m["word_distance_order_free"]
            br = compare.error_breakdown(ta, tb, opts, max_examples=0, max_confusions=0)
            err = {k: br[k] for k in errors}
            nums = compare.check_numbers(ta, tb, max_wrong=0)
            num = {"total": nums["total"], "correct": nums["correct"]}
            for k in errors:
                errors[k] += err[k]
            for k in numbers:
                numbers[k] += num[k]
            rows.append({"page": n, "metrics": m, "missing": [], "errors": err, "numbers": num})
        scored = [r for r in rows if r["metrics"]]
        overall = None
        if scored:
            overall = {
                "pages_scored": len(scored),
                "cer": round(tot_cd / tot_rc, 4) if tot_rc else None,
                "wer": round(tot_wd / tot_rw, 4) if tot_rw else None,
                "wer_order_free": round(tot_wf / tot_rw, 4) if tot_rw else None,
                "worst_page": max(scored, key=lambda r: r["metrics"]["cer"])["page"],
                "pages_over_10pct": sum(r["metrics"]["cer"] > 0.10 for r in scored),
                "pages_under_2pct": sum(r["metrics"]["cer"] <= 0.02 for r in scored),
                "errors": errors,
                "numbers": numbers,
            }
        return {"a": {"id": a, "label": services.source_label(doc, a)},
                "b": {"id": b, "label": services.source_label(doc, b)},
                "overall": overall, "pages": rows}

    MAX_CONSENSUS_SOURCES = 8

    def _consensus_sources(sources: str) -> list[str]:
        ids = list(dict.fromkeys(x.strip() for x in sources.split(",") if x.strip()))
        if len(ids) < 2:
            raise DocumentError("pick at least two sources (three or more for a meaningful vote)")
        if len(ids) > MAX_CONSENSUS_SOURCES:
            raise DocumentError(f"pick at most {MAX_CONSENSUS_SOURCES} sources")
        return ids

    def _page_texts(doc: OpenDocument, page: int, ids: list[str]) -> dict[str, str]:
        """Texts of the chosen sources on one page; a source with no text there doesn't vote."""
        out = {}
        for sid in ids:
            text = services.page_text(doc, page, sid)
            if text and text.strip():
                out[sid] = text
        return out

    @api.get("/documents/{doc_id}/pages/{page}/consensus", tags=["compare"])
    def consensus_page(doc_id: str, page: int,
                       sources: str = Query(..., description="comma-separated source ids, 2-8"),
                       ignore_case: bool = True, ignore_punctuation: bool = False):
        """Vote the chosen sources into a consensus for one page and score each against it.

        Sources with no text on the page are listed in ``missing`` and don't vote.
        ``columns`` is the word-by-word alignment (one token per voting source,
        in ``sources`` order).
        """
        doc = get_doc(doc_id)
        if not 0 <= page < doc.meta.page_count:
            raise DocumentError(f"page {page + 1} is out of range")
        ids = _consensus_sources(sources)
        texts = _page_texts(doc, page, ids)
        missing = [sid for sid in ids if sid not in texts]
        if len(texts) < 2:
            raise DocumentError(f"page {page + 1} has text from {len(texts)} of the chosen sources; "
                                "a consensus needs two or more. Extract the missing ones first.")
        res = compare.consensus(texts, compare.NormalizeOptions(ignore_case, ignore_punctuation))
        labels = {sid: services.source_label(doc, sid) for sid in ids}
        _add_boxes(doc, page, res, texts)
        info = doc.page_info(page)
        corrected = doc.load_corrected(page)
        return {"page": page, "labels": labels, "missing": missing,
                "page_size": [info["width"], info["height"]],
                "corrected": {"updated_at": corrected["updated_at"], "based_on": corrected.get("based_on", [])}
                if corrected else None, **res}

    def _add_boxes(doc: OpenDocument, page: int, res: dict, texts: dict[str, str]) -> None:
        """Give each consensus column a word box (PDF points) to highlight on the page image.

        Boxes come from the voting sources that have them (native text, OCR), preferring one
        that voted for the winner. LLM text has no boxes; a word only an LLM read borrows the
        box of the word before it (``box_approx``).
        """
        boxed: dict[str, list] = {}
        for sid in res["sources"]:
            layer = services.word_layer(doc, page, sid)
            if layer and layer.words:
                boxed[sid] = compare.map_word_boxes(texts[sid], [(w.text, w.rect) for w in layer.words])
        prev = None
        for col in res["columns"]:
            order = [i for i in range(len(res["sources"])) if i not in col["dissent"]] + col["dissent"]
            box = next((boxed[res["sources"][i]][col["pos"][i]] for i in order
                        if res["sources"][i] in boxed and col["pos"][i] >= 0
                        and boxed[res["sources"][i]][col["pos"][i]]), None)
            col["box"], col["box_approx"] = (box, False) if box else (prev, prev is not None)
            prev = box or prev

    @api.get("/documents/{doc_id}/pages/{page}/corrected", tags=["compare"])
    def get_corrected(doc_id: str, page: int):
        """The page's corrected text (saved from the Review panel), with when and from which sources."""
        record = get_doc(doc_id).load_corrected(page)
        if not record:
            raise HTTPException(404, f"page {page + 1} has no corrected text yet")
        return record

    @api.put("/documents/{doc_id}/pages/{page}/corrected", tags=["compare"])
    def put_corrected(doc_id: str, page: int, body: CorrectedBody, request: Request):
        """Save a person's verdict on what the page says. It becomes the ``corrected`` source."""
        _require_same_origin(request)
        doc = get_doc(doc_id)
        if not 0 <= page < doc.meta.page_count:
            raise DocumentError(f"page {page + 1} is out of range")
        if not body.text.strip():
            raise DocumentError("the corrected text is empty; to remove it, delete it instead")
        return doc.save_corrected(page, body.text, body.based_on)

    @api.delete("/documents/{doc_id}/pages/{page}/corrected", status_code=204, tags=["compare"])
    def delete_corrected(doc_id: str, page: int):
        if not get_doc(doc_id).delete_corrected(page):
            raise HTTPException(404, f"page {page + 1} has no corrected text")

    @api.get("/documents/{doc_id}/consensus", tags=["compare"])
    def consensus_document(doc_id: str,
                           sources: str = Query(..., description="comma-separated source ids, 2-8"),
                           ignore_case: bool = True, ignore_punctuation: bool = False):
        """Every page's consensus of the chosen sources, summed up per source.

        ``overall[source]`` is micro-averaged over the pages that source voted on
        (total edits / total consensus characters). ``matrix[a][b]`` is source
        ``b`` scored against source ``a`` over pages where both have text.
        Pages where fewer than two sources have text are not scored.
        """
        doc = get_doc(doc_id)
        ids = _consensus_sources(sources)
        opts = compare.NormalizeOptions(ignore_case, ignore_punctuation)
        zero = {"char_distance": 0, "reference_chars": 0, "word_distance": 0, "reference_words": 0,
                "word_distance_order_free": 0,
                "misread": 0, "missed": 0, "added": 0, "numbers_total": 0, "numbers_correct": 0, "pages": 0}
        tot = {sid: dict(zero) for sid in ids}
        pair = {a: {b: [0, 0] for b in ids if b != a} for a in ids}
        rows, counts = [], {"words": 0, "agree": 0, "majority": 0, "tie": 0}
        for n in doc.iter_pages():
            texts = _page_texts(doc, n, ids)
            if len(texts) < 2:
                rows.append({"page": n, "scored": False, "missing": [sid for sid in ids if sid not in texts]})
                continue
            res = compare.consensus(texts, opts)
            for k in counts:
                counts[k] += res["counts"][k]
            cer = {}
            for sid, v in res["per_source"].items():
                t, sc = tot[sid], v["score"]
                for k in ("char_distance", "reference_chars", "word_distance", "reference_words",
                          "word_distance_order_free"):
                    t[k] += sc[k]
                for k in ("misread", "missed", "added"):
                    t[k] += v["errors"][k]
                t["numbers_total"] += v["numbers"]["total"]
                t["numbers_correct"] += v["numbers"]["correct"]
                t["pages"] += 1
                cer[sid] = sc["cer"]
            for a, row in res["matrix"].items():
                for b, m in row.items():
                    if m:
                        pair[a][b][0] += m["char_distance"]
                        pair[a][b][1] += m["reference_chars"]
            rows.append({"page": n, "scored": True, "missing": [sid for sid in ids if sid not in texts],
                         "pivot": res["pivot"], "counts": res["counts"], "cer": cer})

        def rate(num: int, den: int) -> float | None:
            return round(num / den, 4) if den else None

        overall = {sid: {"pages": t["pages"], "cer": rate(t["char_distance"], t["reference_chars"]),
                         "wer": rate(t["word_distance"], t["reference_words"]),
                         "wer_order_free": rate(t["word_distance_order_free"], t["reference_words"]),
                         "errors": {k: t[k] for k in ("misread", "missed", "added")},
                         "numbers": {"total": t["numbers_total"], "correct": t["numbers_correct"]}}
                   for sid, t in tot.items()}
        matrix = {a: {b: (rate(*pair[a][b]) if b != a else None) for b in ids} for a in ids}
        return {"sources": ids, "labels": {sid: services.source_label(doc, sid) for sid in ids},
                "pages_scored": sum(r["scored"] for r in rows), "counts": counts,
                "overall": overall, "matrix": matrix, "pages": rows}

    @api.get("/leaderboard", tags=["compare"])
    def leaderboard(workspace: str | None = Query(None, description="workspace id; empty = every document"),
                    reference: Literal["auto", "corrected", "consensus"] = "auto", shared: bool = False,
                    ignore_case: bool = True, ignore_punctuation: bool = False):
        """Rank every source (OCR engines, LLM runs, PDF libraries) across documents.

        Each page is scored against corrected text where a person reviewed it, else the
        consensus of three or more independent sources (``reference`` picks). See
        ``Services.leaderboard``.
        """
        ids = workspaces.get(workspace).doc_ids if workspace else [m.id for m in store.list()]
        docs = list(store.existing(ids))
        opts = compare.NormalizeOptions(ignore_case, ignore_punctuation)
        res = services.leaderboard(docs, reference, shared, opts)
        return {"workspace": workspace, **res}

    @api.get("/documents/{doc_id}/report", tags=["compare"])
    def report(doc_id: str, ignore_case: bool = True, ignore_punctuation: bool = False):
        """Per-page overview against the most recent LLM transcription of each page."""
        doc = get_doc(doc_id)
        opts = compare.NormalizeOptions(ignore_case, ignore_punctuation)
        rows = []
        for n in doc.iter_pages():
            native = doc.native_text(n).text
            ocr = doc.cached_ocr_text(n)
            llm = doc.list_llm_results(n)
            row = {"page": n, "native_chars": len(native.strip()),
                   "ocr_chars": len(ocr.text.strip()) if ocr else None, "llm_runs": len(llm),
                   "llm_model": f"{llm[0]['provider']} / {llm[0]['model']}" if llm else None,
                   "native_vs_llm": None, "ocr_vs_llm": None, "native_vs_ocr": None}
            if llm:
                if native.strip():
                    row["native_vs_llm"] = compare.score(llm[0]["text"], native, opts)
                if ocr:
                    row["ocr_vs_llm"] = compare.score(llm[0]["text"], ocr.text, opts)
            if ocr and native.strip():
                row["native_vs_ocr"] = compare.score(native, ocr.text, opts)
            rows.append(row)
        return {"document": doc.meta.__dict__, "pages": rows}

    # ------------------------------------------------------------------ search
    def _search_doc(doc: OpenDocument, q: str, wanted: set[str], limit_per_page: int, boxes: bool = True):
        pages_out, total, ocr_missing = [], 0, 0
        for n in doc.iter_pages():
            hits = []
            if "native" in wanted:
                layer = doc.native_text(n)
                if count := search.count_matches(layer.text, q):
                    hits.append({"source": "native", "label": "Native text", "count": count,
                                 "boxes": search.find_boxes(layer.words, q) if boxes else [],
                                 "snippets": search.find_snippets(layer.text, q, limit=limit_per_page)})
            if "ocr" in wanted:
                cached = doc.ocr_engines_cached(n)
                if not cached:
                    ocr_missing += 1
                for engine in cached:
                    layer = doc.cached_ocr_text(n, engine)
                    if layer and (count := search.count_matches(layer.text, q)):
                        hits.append({"source": "ocr", "engine": engine, "label": services.ocr_label(engine),
                                     "count": count, "boxes": search.find_boxes(layer.words, q) if boxes else [],
                                     "snippets": search.find_snippets(layer.text, q, limit=limit_per_page)})
            if "llm" in wanted:
                for r in doc.list_llm_results(n):
                    if count := search.count_matches(r["text"], q):
                        hits.append({"source": "llm", "key": r["key"], "provider": r["provider"],
                                     "label": f"LLM: {r['provider']} / {r['model']}",
                                     "count": count, "boxes": [],
                                     "snippets": search.find_snippets(r["text"], q, limit=limit_per_page)})
            if hits:
                total += sum(h["count"] for h in hits)
                pages_out.append({"page": n, "hits": hits})
        return pages_out, total, ocr_missing

    @api.get("/documents/{doc_id}/search", tags=["search"])
    def search_document(doc_id: str, q: str = Query(..., min_length=1), sources: str = "native,ocr,llm",
                        limit_per_page: int = Query(10, ge=1, le=100)):
        """Search every page. OCR is only searched where an engine has already run (it's slow)."""
        wanted = {s.strip() for s in sources.split(",") if s.strip()}
        pages_out, total, missing = _search_doc(get_doc(doc_id), q, wanted, limit_per_page)
        return {"query": q, "total": total, "pages": pages_out, "pages_without_ocr": missing}

    @api.get("/search", tags=["search"])
    def search_library(q: str = Query(..., min_length=1), sources: str = "native,ocr,llm",
                       max_documents: int = Query(50, ge=1, le=500)):
        """Search all documents in the library (snippets only, no boxes)."""
        wanted = {s.strip() for s in sources.split(",") if s.strip()}
        results, total = [], 0
        for meta in store.list()[:max_documents]:
            try:
                pages_out, doc_total, _ = _search_doc(store.get(meta.id), q, wanted, 3, boxes=False)
            except DocumentError:  # deleted meanwhile, or its file is damaged: still search the others
                continue
            if pages_out:
                total += doc_total
                results.append({"document": meta.__dict__, "total": doc_total, "pages": pages_out[:25]})
        return {"query": q, "total": total, "documents": results}

    # ------------------------------------------------------------------ export
    @api.get("/documents/{doc_id}/export", tags=["text"])
    def export_source(doc_id: str, source: str = "llm", fmt: Literal["txt", "md", "json", "jsonl"] = "txt",
                      key: str | None = None):
        """Download the whole document's text from one source.

        ``source`` is ``native`` (PyMuPDF), ``native:<library>`` (pypdf, pdfplumber, ...), ``ocr`` (Tesseract),
        ``ocr:<engine>``, ``llm`` (latest per page) or ``llm:<key>``.
        ``jsonl`` writes one JSON object per page - handy for RAG / ingestion pipelines.
        Pages without a result for that source are empty (nothing is run implicitly).
        """
        doc = get_doc(doc_id)
        if key and source == "llm":
            source = f"llm:{key}"
        texts = [services.page_text(doc, n, source) for n in doc.iter_pages()]
        name = f"{_safe_stem(doc.meta.filename)}.{export.file_tag(source)}.{fmt}"
        data = [services.page_data(doc, n, source) for n in doc.iter_pages()]  # structured extraction's fields
        body = export.one_source(doc.meta.__dict__, source, services.source_label(doc, source), texts, fmt, data)
        return Response(body, media_type=export.MEDIA_TYPES[fmt],
                        headers={"Content-Disposition": f'attachment; filename="{name}"'})

    @api.get("/documents/{doc_id}/export/all", tags=["text"])
    def export_all(doc_id: str, fmt: Literal["json", "jsonl", "csv", "md", "zip"] = "json"):
        """Download everything extracted for a document: every source that has at least one page.

        ``json`` = ``{document, sources, pages: [{page, texts: {source_id: text|null}}]}``; ``jsonl`` = one line per
        extracted (page, source); ``csv`` = a row per page, a column per source; ``md`` = sources under each page;
        ``zip`` = the JSON and CSV plus a TXT and Markdown file per source. Nothing is run implicitly.
        """
        doc = get_doc(doc_id)
        data = services.document_texts(doc)
        stem = _safe_stem(doc.meta.filename)
        if fmt == "zip":
            body: str | bytes = export.all_zip(data, stem)
        else:
            body = {"json": export.all_json, "jsonl": export.all_jsonl, "csv": export.all_csv,
                    "md": export.all_md}[fmt](data)
        return Response(body, media_type=export.MEDIA_TYPES[fmt],
                        headers={"Content-Disposition": f'attachment; filename="{stem}.all-sources.{fmt}"'})

    return api


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    store = DocumentStore(settings.documents_dir)
    providers = build_providers(settings)
    services = Services(settings, providers, build_ocr_engines(settings))
    jobs = JobManager(store, services)
    workspaces = WorkspaceStore(settings.workspaces_dir, store)

    app = FastAPI(title="pyocr-toolkit", version=__version__,
                  description="Inspect and compare PDF/image text extraction: native text, OCR engines and LLMs.")
    app.state.settings = settings
    app.state.store = store
    app.state.providers = providers
    app.state.services = services
    app.state.jobs = jobs
    app.state.workspaces = workspaces

    @app.middleware("http")
    async def _refuse_other_websites(request: Request, call_next):
        host = request.headers.get("host")
        if not host_allowed(host, settings.allowed_hosts):  # DNS rebinding, see hosts.py
            return JSONResponse({"detail": f"pyocr doesn't answer to the host name '{host}'. If you opened it under this "
                                 "name on purpose, add the name to ALLOWED_HOSTS in .env and restart; otherwise open it "
                                 "as http://localhost:<port>"}, status_code=403)
        # There's no auth, so another website open in the same browser could otherwise upload files here or
        # start paid extractions. Browsers set this header themselves; scripts and the CLI don't send it.
        if request.method not in ("GET", "HEAD", "OPTIONS") and request.headers.get("sec-fetch-site") == "cross-site":
            return JSONResponse({"detail": "cross-site request refused; use the pyocr tab instead"}, status_code=403)
        return await call_next(request)

    @app.exception_handler(DocumentError)
    async def _doc_error(request: Request, exc: DocumentError):
        status = 503 if isinstance(exc, OCRUnavailableError) else 404 if str(exc).startswith("unknown ") else 400
        if not request.url.path.startswith("/api"):
            from .web import render_error
            return render_error(request, status, str(exc))
        return JSONResponse({"detail": str(exc)}, status_code=status)

    @app.exception_handler(ProviderError)
    async def _provider_error(_req, exc: ProviderError):
        return JSONResponse({"detail": str(exc)}, status_code=502)

    app.include_router(build_api(settings, store, services, jobs, workspaces))
    from .web import build_web

    app.include_router(build_web(settings, store, services, jobs, workspaces))
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    return app


def __getattr__(name: str):
    # ``uvicorn pyocr_toolkit.api:app`` support without building the app at import time.
    if name == "app":
        return create_app()
    raise AttributeError(name)
