"""Jsonify: designing a JSON structure for any page, filling it in, and checking it against the page."""

from __future__ import annotations

import json

import pymupdf
import pytest
from fastapi.testclient import TestClient

from pyocr_toolkit import cli, extract, jsonify
from pyocr_toolkit.api import create_app
from pyocr_toolkit.config import Settings
from pyocr_toolkit.llm import JSONIFY_SYSTEM
from pyocr_toolkit.llm.base import Provider, SchemaRejected, TranscriptionResult


def _field(path, type_="string", **extra):
    return {"path": path, "type": type_, "description": "", "reason": f"why {path}", "evidence": "", "options": [],
            "may_be_empty": False, **extra}


DESIGN = {
    "page_type": "Invoice", "summary": "An invoice for $1,250.00.", "contents": ["number", "a sentence", "total"],
    "reasoning": "One bill, so the totals sit at the root.", "title": "Simple invoice",
    "fields": [_field("invoice_number", evidence="Invoice 2024-117"), _field("total_due"),
               _field("note", may_be_empty=True)],
    "alternatives": [{"structure": "label/value pairs", "why_not": "loses the meaning"}],
    "caveats": [], "confidence": "high",
}
DATA = {"invoice_number": "2024-117", "total_due": "$1,250.00", "note": None}


class DesignProvider(Provider):
    """Replies with ``design`` to a design request and ``data`` to a filling request."""

    id = "fakejz"
    label = "Fake"

    def __init__(self):
        self.calls, self.design, self.data = [], json.dumps(DESIGN), json.dumps(DATA)
        self.stop_reason, self.reject_schemas = "stop", False

    @property
    def default_model(self):
        return "fake-1"

    def missing_settings(self):
        return []

    async def _transcribe(self, req, model):
        self.calls.append(req)
        if self.reject_schemas and req.output_schema is not None:
            raise SchemaRejected("Schema is too complex for compilation.")
        text = self.design if req.system_prompt.startswith(JSONIFY_SYSTEM) else self.data
        return TranscriptionResult(text=text, provider=self.id, model=model, latency_ms=0, input_tokens=10,
                                   output_tokens=20, stop_reason=self.stop_reason)


@pytest.fixture
def client(tmp_path):
    app = create_app(Settings(data_dir=tmp_path, _env_file=None))
    fake = app.state.providers["fakejz"] = DesignProvider()
    with TestClient(app) as c:
        c.fake = fake
        yield c


def _upload(client, data, name="sample.pdf"):
    return client.post("/api/documents", files={"file": (name, data)}).json()["id"]


@pytest.fixture
def doc_id(client, sample_pdf):
    return _upload(client, sample_pdf)


def _run(client, doc_id, page=0, **body):
    return client.post(f"/api/documents/{doc_id}/pages/{page}/jsonify", json={"provider": "fakejz", **body})


# ------------------------------------------------------------------ reply -> structure
def test_design_schema_is_one_every_strict_mode_accepts():
    text = json.dumps(extract.provider_schema(jsonify.design_schema()))
    assert "$ref" not in text and "null" not in text  # not recursive, nothing nullable


def test_paths_become_a_tree_of_any_shape():
    d = jsonify.parse_design({**DESIGN, "fields": [
        _field("charts", "table"),
        _field("charts[].title"),
        _field("charts[].series[].points[].x"),  # its parents are only implied
        _field("charts[].series[].points[].y", "number"),
        _field("seller.address.city"),
        _field("tags[]"),
        _field("status", "enum", options=["paid", "open", "paid"]),
    ]})
    props = d["schema"]["properties"]
    point = props["charts"]["items"]["properties"]["series"]["items"]["properties"]["points"]["items"]
    assert point["properties"] == {"x": {"type": "string"}, "y": {"type": "number"}}
    assert props["seller"]["properties"]["address"]["properties"] == {"city": {"type": "string"}}
    assert props["tags"] == {"type": "array", "items": {"type": "string"}}
    assert props["status"] == {"enum": ["paid", "open"]}
    # every field, implied parents too, under the path the schema uses for it
    assert [f["path"] for f in d["fields"]] == extract.field_paths(extract.normalize(d["schema"]))
    assert {f["path"]: f["type"] for f in d["fields"]}["charts[].series"] == "table"


def test_only_what_can_be_missing_is_nullable():
    """Providers cap nullable fields, but a number without a value must not be invented."""
    d = jsonify.parse_design({**DESIGN, "fields": [
        _field("name"), _field("fax", may_be_empty=True), _field("count", "integer"), _field("rows[].a")]})
    assert d["schema"]["required"] == ["name", "rows"]
    props = extract.normalize(d["schema"])["properties"]
    assert props["fax"]["type"] == ["string", "null"] and props["count"]["type"] == ["integer", "null"]


def test_messy_designs_are_still_used():
    d = jsonify.parse_design({"page_type": "Form", "reasoning": "r", "confidence": "very", "fields": [
        _field("$.Line items[0].Unit price"), _field("line", "object"), _field("line"), _field("choice", "enum"),
        _field("a.b.c.d.e.f"), {"type": "string"}, "nonsense", _field("price", "money"), _field("total"),
        _field("total.net")]})
    props = d["schema"]["properties"]
    assert props["Line_items"]["items"]["properties"] == {"Unit_price": {"type": "string"}}
    assert props["line"] == props["choice"] == props["price"] == {"type": "string"}
    assert props["total"]["type"] == "object"  # a value that turned out to have parts
    assert "a" not in props and "1 proposed field was left out" in d["caveats"][0]
    assert (d["title"], d["confidence"], d["alternatives"]) == ("Form", "medium", [])
    assert extract.normalize(d["schema"])


def test_nothing_to_structure_is_an_answer_but_silence_is_not():
    d = jsonify.parse_design({"page_type": "Blank page", "reasoning": "Only a watermark.", "fields": []})
    assert d["schema"] is None and d["fields"] == []
    for bad in ({}, {"fields": []}, ["x"], None):
        with pytest.raises(extract.SchemaError):
            jsonify.parse_design(bad)


# ------------------------------------------------------------------ coverage
def _coverage(text, data, schema=None):
    schema = schema or {"type": "object", "properties": {k: {"type": "string"} for k in data}}
    return jsonify.coverage(text, data, extract.normalize(schema))


def test_coverage_counts_words_and_shows_what_is_missing():
    c = _coverage("Total due: $5.00\nPay before Friday\nTotal due: $5.00", {"total_due": "$5.00"})
    # the label became the field name; the second "$5.00" was not captured, so repeats aren't free
    assert (c["words"], c["covered"], c["percent"]) == (9, 5, 55)
    assert c["missing"] == ["Pay before Friday", "5.00"] and c["unsupported"] == []


def test_coverage_flags_values_the_page_does_not_have():
    c = _coverage("Total 1,250.00", {"total": "1,260.00", "n": 3}, {"type": "object", "properties": {
        "total": {"type": "string"}, "n": {"type": "integer"}}})
    assert c["unsupported"] == [{"path": "total", "value": "1,260.00"}]  # numbers were converted, so not compared


def test_coverage_compares_numbers_whole():
    """84 and 21 are both on the page, 84.21 isn't: a swapped digit must not slip through."""
    c = _coverage("Price $0.21\nTotal $84.12", {"total": "$84.21", "price": "$0.21"})
    assert c["unsupported"] == [{"path": "total", "value": "$84.21"}]


def test_coverage_handles_hyphenation_cjk_and_empty_pages():
    assert _coverage("a transcrip-\ntion", {"t": "a transcription"})["percent"] == 100
    c = _coverage("合計金額 100円", {"t": "合計 100円"})
    assert c["missing"] == ["金額"] and c["unsupported"] == []
    assert _coverage(" \n--", {"t": "x"}) is None


# ------------------------------------------------------------------ cut-off replies
@pytest.mark.parametrize("text, data", [
    ('{"a": 1, "rows": [{"x": "1", "y": "2"}, {"x": "3", "y": "4', {"a": 1, "rows": [{"x": "1", "y": "2"}, {"x": "3"}]}),
    ('```json\n{"a": "x, {\\" y", "b": tr', {"a": 'x, {" y'}),
    ('{"a": [', {"a": []}),
    ('no json', None),
    ('{"a": 1} trailing', {"a": 1}),
])
def test_salvage_keeps_complete_values_only(text, data):
    assert extract.salvage(text) == data


# ------------------------------------------------------------------ end to end
def test_jsonify_designs_fills_and_checks(client, doc_id, tmp_path):
    r = _run(client, doc_id, goal="bookkeeping")
    assert r.status_code == 200, r.text
    res = r.json()
    assert res["page_type"] == "Invoice" and res["reasoning"].startswith("One bill") and res["cached"] is False
    assert res["result"]["data"] == DATA and res["result"]["data_errors"] == []
    assert res["result"]["schema_label"] == "Simple invoice"
    assert res["coverage"]["source"] == "native" and res["coverage"]["unsupported"] == []
    assert "The quick brown fox jumps over the lazy dog" in res["coverage"]["missing"]
    design_call, fill_call = client.fake.calls
    assert "bookkeeping" in design_call.user_prompt and design_call.image == fill_call.image
    assert fill_call.output_schema["required"] == ["invoice_number", "total_due", "note"]

    # stored: asking again is free, and the list has the same thing
    again = _run(client, doc_id, goal="bookkeeping").json()
    assert again["cached"] is True and len(client.fake.calls) == 2
    stored = client.get(f"/api/documents/{doc_id}/pages/0/jsonify").json()
    assert [s["key"] for s in stored] == [res["key"]] and stored[0]["result"]["data"] == DATA
    # another goal is another question; force asks the same one again
    assert _run(client, doc_id).json()["key"] != res["key"]
    before = len(client.fake.calls)
    _run(client, doc_id, force=True)
    assert len(client.fake.calls) == before + 2


def test_values_are_an_ordinary_llm_source(client, doc_id):
    """So exports, search and running the same structure on other pages need nothing of their own."""
    res = _run(client, doc_id).json()
    source = f"llm:{res['result']['key']}"
    out = client.get(f"/api/documents/{doc_id}/export", params={"source": source, "fmt": "json"}).json()
    assert out["pages"][0]["data"] == DATA
    # the same schema on page 2 lands in the same source
    r = client.post(f"/api/documents/{doc_id}/pages/1/llm", json={
        "provider": "fakejz", "prompt_mode": "jsonify", "extract_schema": res["schema"]})
    assert r.json()["key"] == res["result"]["key"]
    # it isn't a reading of the page, so it must not be ranked against transcriptions
    ranked = client.get("/api/leaderboard").json()
    assert source not in json.dumps(ranked.get("rows", ranked))
    # deleting the values keeps the design
    client.delete(f"/api/documents/{doc_id}/pages/0/llm/{res['result']['key']}")
    stored = client.get(f"/api/documents/{doc_id}/pages/0/jsonify").json()[0]
    assert stored["result"] is None and stored["coverage"] is None and stored["schema"]


def test_design_only_then_fill(client, doc_id):
    res = _run(client, doc_id, fill=False).json()
    assert res["result"] is None and len(client.fake.calls) == 1
    assert _run(client, doc_id).json()["result"]["data"] == DATA
    assert len(client.fake.calls) == 2  # the stored design was reused


def test_blank_page_costs_nothing(client):
    doc = pymupdf.open()
    doc.new_page()
    res = _run(client, _upload(client, doc.tobytes())).json()
    assert res["page_type"] == "Blank page" and res["schema"] is None and res["result"] is None
    assert res["reasoning"] and res["cost"] is None and client.fake.calls == []


def test_scan_is_checked_once_ocr_exists(client, doc_id):
    from pyocr_toolkit.documents import TextLayer

    assert _run(client, doc_id, page=1).json()["coverage"] is None  # no text to check against yet
    client.app.state.store.get(doc_id).save_ocr_layer(1, "easyocr", TextLayer("ocr", "Scanned 2024-117", []))
    c = client.get(f"/api/documents/{doc_id}/pages/1/jsonify").json()[0]["coverage"]
    assert c["source"] == "ocr:easyocr" and c["missing"] == ["Scanned"]


def test_cropped_image_is_not_blamed_for_the_rest_of_the_page(client, doc_id):
    assert _run(client, doc_id, preprocess="crop=45,0,0,0").json()["coverage"] is None


def test_rejected_schema_is_sent_in_the_prompt(client, doc_id):
    client.fake.reject_schemas = True
    res = _run(client, doc_id).json()
    assert res["result"]["data"] == DATA
    assert any("couldn't enforce this schema" in w for w in res["warnings"])
    retry = client.fake.calls[-1]
    assert retry.output_schema is None and '"invoice_number"' in retry.system_prompt


def test_only_schema_errors_are_retried():
    from pyocr_toolkit.llm.base import TranscriptionRequest, request_error

    req = TranscriptionRequest(b"x", "image/png", "S", "U", output_schema={"type": "object"})
    assert isinstance(request_error("Schema is too complex", 400, req), SchemaRejected)
    assert not isinstance(request_error("image too large", 400, req), SchemaRejected)
    assert not isinstance(request_error("schema service down", 500, req), SchemaRejected)
    req.output_schema = None
    assert not isinstance(request_error("schema", 400, req), SchemaRejected)


def test_cut_off_replies_keep_what_arrived(client, doc_id):
    client.fake.stop_reason = "length"
    client.fake.data = '{"invoice_number": "2024-117", "total_due": "$1,2'
    result = _run(client, doc_id).json()["result"]
    assert result["data"] == {"invoice_number": "2024-117"}
    assert "output limit" in result["data_errors"][0]["message"]


def test_errors_say_what_to_do(client, doc_id):
    client.fake.design = "It looks like an invoice."
    r = _run(client, doc_id)
    assert r.status_code == 502 and "pick a model that enforces schemas" in r.json()["detail"]
    assert client.get(f"/api/documents/{doc_id}/pages/0/jsonify").json() == []
    assert _run(client, doc_id, page=9).status_code == 400
    assert client.get(f"/api/documents/{doc_id}/pages/9/jsonify").status_code == 400
    assert _run(client, doc_id, provider="nope").status_code == 400
    assert "not configured" in _run(client, doc_id, provider="anthropic").json()["detail"]
    r = client.post(f"/api/documents/{doc_id}/pages/0/jsonify", json={"provider": "fakejz"},
                    headers={"origin": "https://evil.example"})
    assert r.status_code == 403


def test_cli_prints_json_and_explains_on_stderr(tmp_path, sample_pdf, monkeypatch, capsys):
    from pyocr_toolkit.service import Services

    settings = Settings(data_dir=tmp_path / "data", _env_file=None)
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    monkeypatch.setattr(cli, "_services", lambda: (settings, Services(settings, {"fakejz": DesignProvider()})))
    pdf = tmp_path / "a.pdf"
    pdf.write_bytes(sample_pdf)

    def run(*args):
        with pytest.raises(SystemExit) as done:
            cli.main(["jsonify", str(pdf), "-p", "fakejz", *args])
        out = capsys.readouterr()
        return done.value.code, out.out, out.err

    code, out, err = run()
    assert code == 0 and json.loads(out) == DATA
    assert "One bill" in err and "why total_due" in err and "left out: The quick brown fox" in err
    assert json.loads(run("--schema-only")[1])["properties"]["total_due"] == {"type": "string"}
    full = json.loads(run("--full")[1])
    assert full["data"] == DATA and full["reasoning"] and full["page"] == 1
    assert run("--page", "9")[0] == 2
