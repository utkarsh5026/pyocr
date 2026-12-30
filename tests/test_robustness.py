"""Bad input, damaged data and unlucky timing: each must stay a small, explained problem.

Every case here was a 500, a lost (paid) result or a hang once.
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import shutil
import zipfile
from pathlib import Path

import pytest

from pyocr_toolkit import extract, workspaces
from pyocr_toolkit.cli import build_parser
from pyocr_toolkit.documents import DocumentError, TextLayer
from pyocr_toolkit.hosts import host_allowed
from pyocr_toolkit.jobs import JobManager
from pyocr_toolkit.remote import check_host, parse_location
from pyocr_toolkit.service import LLMSpec, parse_pages

from .test_api import client, doc_id  # noqa: F401 - fixtures

SCHEMA = {"type": "object", "properties": {"a": {"type": ["number", "string"]}}}
LISTINGS = ("/", "/documents", "/workspaces", "/api/documents?details=true", "/api/workspaces", "/api/search?q=fox",
            "/api/leaderboard")


def _reply(client, monkeypatch, text):  # noqa: F811
    original = type(client.fake)._transcribe

    async def fake(self, req, model):
        result = await original(self, req, model)
        result.text = text
        return result
    monkeypatch.setattr(type(client.fake), "_transcribe", fake)


# ---------------------------------------------------------------- model replies
@pytest.mark.parametrize("reply, data, usable", [
    ('{"a": NaN}', {"a": None}, True),
    ('{"a": 1e999}', {"a": None}, True),
    ('{"a": "\\ud83d"}', {"a": "\ufffd"}, True),
    ('{"a": "\\ud83d\\ude00"}', {"a": "😀"}, True),
    ('{"a": ' + "9" * 5000 + "}", None, False),
    ('{"a": ' + "[" * 100_000 + "]" * 100_000 + "}", None, False),
    ('{"a": ' + "[" * 300 + "]" * 300 + "}", None, False),
])
def test_odd_structured_replies_are_kept_and_shown(client, doc_id, monkeypatch, reply, data, usable):  # noqa: F811
    _reply(client, monkeypatch, reply)
    url = f"/api/documents/{doc_id}/pages/0/llm"
    r = client.post(url, json={"provider": "fake", "prompt_mode": "extract", "extract_schema": SCHEMA})
    assert r.status_code == 200 and r.json()["data"] == data
    assert usable or r.json()["data_errors"][0]["path"] == "(reply)"
    assert client.get(url).json()[0]["data"] == data
    assert client.get(f"/api/documents/{doc_id}/export/all?fmt=zip").status_code == 200


def test_half_an_emoji_in_text(client, doc_id, monkeypatch):  # noqa: F811
    _reply(client, monkeypatch, "x\ud83dy 😀")
    r = client.post(f"/api/documents/{doc_id}/pages/0/llm", json={"provider": "fake"})
    assert r.json()["text"] == "x\ufffdy 😀"
    r = client.put(f"/api/documents/{doc_id}/pages/0/corrected", content=b'{"text": "a\\ud800b"}',
                   headers={"content-type": "application/json"})
    assert r.json()["text"] == "a\ufffdb"


@pytest.mark.parametrize("constraint", [{"pattern": "("}, {"pattern": 5}, {"minimum": "x"}, {"minLength": "x"}, {"enum": "ab"}])
def test_unusable_constraints_are_refused_before_the_model_runs(client, doc_id, constraint):  # noqa: F811
    schema = {"type": "object", "properties": {"a": {"type": "string", **constraint}}}
    with pytest.raises(extract.SchemaError, match=next(iter(constraint))):
        extract.normalize(schema)
    r = client.post(f"/api/documents/{doc_id}/pages/0/llm",
                    json={"provider": "fake", "prompt_mode": "extract", "extract_schema": schema})
    assert r.status_code == 400 and not client.fake.calls


# ---------------------------------------------------------------- damaged data folders
@pytest.mark.parametrize("content", [b"", b"null", b"[]", b"{}", b'{"text":'])
@pytest.mark.parametrize("name", ["llm/0/k.json", "ocr/0.json", "native/pypdf/0.json", "pages.json", "meta.json"])
def test_damaged_files_only_affect_their_document(client, doc_id, tmp_path, sample_pdf, name, content):  # noqa: F811
    good = client.post("/api/documents", files={"file": ("good.pdf", sample_pdf)}).json()["id"]
    ws = client.post("/api/workspaces", json={"name": "w", "doc_ids": [doc_id, good]}).json()["id"]
    store = client.app.state.store
    store.wait_for_warmups()
    path = tmp_path / "documents" / doc_id / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    store._open.clear()
    for url in (*LISTINGS, f"/workspaces/{ws}", f"/api/workspaces/{ws}"):
        assert client.get(url).status_code == 200, url
    assert good in client.get("/documents").text
    for url in (f"/documents/{doc_id}", f"/api/documents/{doc_id}/export/all"):
        assert client.get(url).status_code == (400 if name == "meta.json" else 200), url


@pytest.mark.parametrize("damage", ["missing", "garbage"])
def test_unreadable_source_file(client, doc_id, tmp_path, damage):  # noqa: F811
    client.app.state.store.wait_for_warmups()
    folder = tmp_path / "documents" / doc_id
    (folder / "pages.json").unlink()
    client.app.state.store._open.clear()
    source = next(folder.glob("source.*"))
    source.unlink() if damage == "missing" else source.write_bytes(b"junk")
    for url in (*LISTINGS, f"/documents/{doc_id}"):
        assert client.get(url).status_code == 200, url
    r = client.get(f"/api/documents/{doc_id}/pages/0/image")
    assert r.status_code == 400 and "stored file" in r.json()["detail"]
    assert not (folder / "pages.json").exists()  # looked at again once the file is back
    assert client.delete(f"/api/documents/{doc_id}").status_code == 204


@pytest.mark.skipif(not Path("/proc/self/fd").exists(), reason="needs /proc to list open files")
def test_failed_open_does_not_keep_the_file_open(client, doc_id):  # noqa: F811
    """Windows can't delete an open file, so a kept exception must not hold on to the damaged source."""
    doc = client.app.state.store.get(doc_id)
    client.app.state.store.wait_for_warmups()
    doc.close()
    doc.source_path.write_bytes(b"junk")
    with pytest.raises(DocumentError, match="can't be opened") as kept:
        doc.native_text(0)
    links = [os.readlink(f) for f in Path("/proc/self/fd").iterdir() if f.exists()]
    assert kept.value and str(doc.source_path) not in links


def test_delete_while_the_source_is_locked_keeps_the_document(client, doc_id, monkeypatch):  # noqa: F811
    client.app.state.store.wait_for_warmups()
    real = Path.unlink

    def unlink(self, missing_ok=False):
        if self.name.startswith("source."):
            raise PermissionError(32, "in use")
        real(self, missing_ok=missing_ok)
    with monkeypatch.context() as m:
        m.setattr(Path, "unlink", unlink)
        r = client.delete(f"/api/documents/{doc_id}")
    assert r.status_code == 400 and "in use" in r.json()["detail"]
    assert client.get(f"/documents/{doc_id}").status_code == 200
    assert client.delete(f"/api/documents/{doc_id}").status_code == 204
    assert client.get("/api/documents").json() == []


def test_damaged_corrected_text_is_reported_not_hidden(client, doc_id, tmp_path):  # noqa: F811
    url = f"/api/documents/{doc_id}/pages/0/corrected"
    client.put(url, json={"text": "mine"})
    path = tmp_path / "documents" / doc_id / "corrected" / "0.json"
    path.write_bytes(b'{"text":')
    r = client.get(url)
    assert r.status_code == 400 and "damaged" in r.json()["detail"]
    assert path.exists()


# ---------------------------------------------------------------- uploads
def test_truncated_image_is_refused(client, sample_png):  # noqa: F811
    r = client.post("/api/documents", files={"file": ("cut.png", sample_png[:300])})
    assert r.status_code == 400 and "damaged" in r.json()["detail"]
    assert client.get("/api/documents").json() == []


def test_page_too_large_to_render(client):  # noqa: F811
    svg = b'<svg xmlns="http://www.w3.org/2000/svg" width="1e9" height="1e9"><rect width="5" height="5"/></svg>'
    r = client.post("/api/documents", files={"file": ("big.svg", svg)})
    if r.status_code == 201:  # depends on the PyMuPDF version
        assert client.get(f"/api/documents/{r.json()['id']}/pages/0/image").status_code == 400


def test_corrupted_zip_member_is_skipped(client, sample_pdf):  # noqa: F811
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("bad.pdf", sample_pdf)
        z.writestr("good.pdf", sample_pdf)
    data = bytearray(buf.getvalue())
    data[200] ^= 0xFF  # inside bad.pdf: its checksum no longer matches
    body = client.post("/api/uploads", files=[("files", ("x.zip", bytes(data)))]).json()
    assert [d["filename"] for d in body["documents"]] == ["good.pdf"]
    assert body["skipped"][0]["name"] == "x.zip/bad.pdf"


def _zip(*names, data=b"text"):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name in names:
            z.writestr(name, data)
    return buf.getvalue()


def test_bad_zip_does_not_stop_the_other_files(client, sample_pdf, monkeypatch):  # noqa: F811
    monkeypatch.setattr(workspaces, "MAX_ARCHIVE_MEMBERS", 7)
    client.app.state.settings.max_upload_mb = 5
    files = [("a.pdf", sample_pdf), ("broken.zip", b"PK"), ("many.zip", _zip(*(f"{i}.txt" for i in range(8)))),
             ("large.zip", _zip(*(f"{i}.txt" for i in range(6)), data=b"0" * (4_500_000))), ("b.pdf", sample_pdf)]
    r = client.post("/api/uploads", files=[("files", f) for f in files])
    assert r.status_code == 201
    assert [d["filename"] for d in r.json()["documents"]] == ["a.pdf", "b.pdf"]  # nothing from large.zip either
    assert [s["name"] for s in r.json()["skipped"]] == ["broken.zip", "many.zip", "large.zip"]
    assert len(client.get("/api/documents").json()) == 2


# ---------------------------------------------------------------- deleting while something runs
def test_late_results_do_not_bring_a_deleted_document_back(client, doc_id, tmp_path):  # noqa: F811
    store = client.app.state.store
    store.wait_for_warmups()
    doc = store.get(doc_id)
    store.delete(doc_id)
    for save in (lambda: doc.save_llm_result(0, "k", {"text": "x"}), lambda: doc.save_corrected(0, "x"),
                 lambda: doc.save_ocr_layer(0, "tesseract", TextLayer("ocr", "x", []))):
        with pytest.raises(DocumentError, match="deleted"):
            save()
    assert not (tmp_path / "documents" / doc_id).exists()


def test_job_stops_paying_for_a_deleted_document(client, doc_id):  # noqa: F811
    state = client.app.state
    state.store.wait_for_warmups()

    async def run():
        jobs = JobManager(state.store, state.services)
        job = jobs.start(doc_id, "llm", [0, 1], llm=LLMSpec("fake"))
        state.store.delete(doc_id)
        await jobs._tasks[job.id]
        return job
    job = asyncio.run(run())
    assert job.status == "failed" and "deleted" in job.errors[0] and not client.fake.calls


def test_listing_survives_a_folder_vanishing(client, doc_id, tmp_path, monkeypatch):  # noqa: F811
    store = client.app.state.store
    store.wait_for_warmups()
    metas = store.list()
    store._open.clear()
    shutil.rmtree(tmp_path / "documents" / doc_id)
    monkeypatch.setattr(store, "list", lambda: metas)  # listed just before it was deleted
    for url in ("/", "/documents", "/api/documents?details=true", "/api/search?q=fox", "/api/leaderboard"):
        assert client.get(url).status_code == 200, url


# ---------------------------------------------------------------- limits and addresses
def test_huge_page_range_is_clamped():
    assert parse_pages("1-999999999999", 3) == [0, 1, 2]
    assert parse_pages("2-3,9", 3) == [1, 2]


def test_port_out_of_range(capsys):
    with pytest.raises(SystemExit):
        build_parser().parse_args(["serve", "--port", "99999"])
    assert "not a port" in capsys.readouterr().err


@pytest.mark.parametrize("host", ["169.254.169.254", "2852039166", "0xA9FEA9FE", "169.254.43518"])
def test_metadata_address_in_any_notation(host):
    with pytest.raises(DocumentError, match="metadata"):
        check_host(host)


def test_metadata_address_behind_a_name(monkeypatch):
    from pyocr_toolkit import remote
    monkeypatch.setattr(remote.socket, "getaddrinfo", lambda *a: [(0, 0, 0, "", ("169.254.169.254", 0))])
    with pytest.raises(DocumentError, match="metadata"):
        remote._check_resolved("innocent.example")


def test_malformed_address():
    with pytest.raises(DocumentError, match="valid address"):
        parse_location("http://[bad")


def test_other_websites_cannot_change_anything(client, doc_id, sample_pdf):  # noqa: F811
    cross = {"sec-fetch-site": "cross-site"}
    assert client.post("/api/documents", files={"file": ("x.pdf", sample_pdf)}, headers=cross).status_code == 403
    assert client.post("/api/ocr-engines/tesseract/test", headers=cross).status_code == 403
    assert client.get("/api/documents", headers=cross).status_code == 200
    assert len(client.get("/api/documents").json()) == 1
    ok = client.post("/api/documents", files={"file": ("x.pdf", sample_pdf)}, headers={"sec-fetch-site": "same-origin"})
    assert ok.status_code == 201 and json.loads(ok.text)["filename"] == "x.pdf"


@pytest.mark.parametrize("host, allowed, ok", [
    ("localhost:8000", "", True), ("127.0.0.1:8000", "", True), ("[::1]:8000", "", True), ("192.168.1.5", "", True),
    ("app.localhost:8000", "", True), ("evil.example:8000", "", False), ("localhost.evil.example", "", False),
    ("127.0.0.1.evil.example", "", False), ("notlocalhost", "", False),
    ("Pyocr.Example.com.:443", "other, pyocr.example.com", True), ("x.pyocr.example.com", "pyocr.example.com", False),
    ("pyocr.example.com", "https://pyocr.example.com:8443/", True), ("a.corp.lan", "*.corp.lan", True),
    ("corp.lan", "*.corp.lan", False), ("evilcorp.lan", "*.corp.lan", False), ("anything", "*", True),
])
def test_host_names(host, allowed, ok):
    assert host_allowed(host, allowed) is ok


def test_dns_rebinding_gets_no_answer(client, doc_id):  # noqa: F811
    evil = {"host": "evil.example:8000", "origin": "http://evil.example:8000"}
    for url in ("/", "/api/documents", f"/api/documents/{doc_id}/source", "/static/common.js"):
        r = client.get(url, headers=evil)
        assert r.status_code == 403 and "ALLOWED_HOSTS" in r.json()["detail"], url
    r = client.post("/api/providers/openai/credentials", json={"values": {}}, headers=evil)
    assert r.status_code == 403
