"""Results must survive any character on any OS, and one damaged cache file must not take the app down."""

from __future__ import annotations

import json
import locale

import pytest
from fastapi.testclient import TestClient

from pyocr_toolkit.api import create_app
from pyocr_toolkit.config import Settings
from pyocr_toolkit.documents import DocumentStore, TextLayer
from pyocr_toolkit.jsonfile import read_json, write_json

TEXT = "Total ₹500 → भुगतान 日本"


@pytest.fixture
def doc(tmp_path, sample_pdf):
    store = DocumentStore(tmp_path / "documents")
    return store.get(store.add("sample.pdf", sample_pdf).id)


def test_results_are_stored_as_utf8(doc):
    doc.save_llm_result(0, "k", {"text": TEXT})
    doc.save_ocr_layer(0, "tesseract", TextLayer("ocr", TEXT, []))
    doc.save_corrected(0, TEXT)
    for name in ("llm/0/k.json", "ocr/0.json", "corrected/0.json"):
        assert json.loads((doc.folder / name).read_bytes().decode("utf-8"))["text"] == TEXT
    assert doc.load_llm_result(0, "k")["text"] == doc.cached_ocr_text(0).text == doc.load_corrected(0)["text"] == TEXT


def test_failed_write_keeps_the_old_file(tmp_path):
    path = tmp_path / "x.json"
    write_json(path, {"text": "old"})
    with pytest.raises(TypeError):
        write_json(path, {"text": object()})
    with pytest.raises(UnicodeEncodeError):  # a lone surrogate has no UTF-8 form
        write_json(path, {"text": "\ud800"})
    assert read_json(path) == {"text": "old"}
    assert list(tmp_path.iterdir()) == [path]


def test_reads_files_older_versions_saved_on_windows(tmp_path, monkeypatch):
    monkeypatch.setattr(locale, "getpreferredencoding", lambda do_setlocale=True: "cp1252")
    path = tmp_path / "old.json"
    path.write_bytes('{"text": "café – £5"}'.encode("cp1252"))
    assert read_json(path) == {"text": "café – £5"}


def test_empty_cache_files_do_not_break_pages(tmp_path, sample_pdf):
    app = create_app(Settings(data_dir=tmp_path, _env_file=None))
    with TestClient(app) as client:
        up = client.post("/api/documents", files={"file": ("sample.pdf", sample_pdf, "application/pdf")})
        doc_id = up.json()["id"]
        folder = next(tmp_path.glob(f"**/{doc_id}"))
        for name in ("llm/0/bad.json", "ocr/0.json"):
            (folder / name).parent.mkdir(parents=True, exist_ok=True)
            (folder / name).write_bytes(b"")
        for url in ("/", "/documents", f"/api/documents/{doc_id}/sources", f"/documents/{doc_id}"):
            assert client.get(url).status_code == 200, url
        doc = DocumentStore(folder.parent).get(doc_id)
        assert doc.list_llm_results(0) == [] and doc.load_llm_result(0, "bad") is None
        doc.save_llm_result(0, "bad", {"text": TEXT})  # extracting again repairs it
        assert [r["text"] for r in doc.list_llm_results(0)] == [TEXT]
