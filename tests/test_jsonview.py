"""The JSON viewer's line model (static/jsonview.js), run in Node when it is installed."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

import pyocr_toolkit

SOURCE = Path(pyocr_toolkit.__file__).parent / "static" / "jsonview.js"
NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(not NODE, reason="node is not installed")

DATA = {"a": "x \"q\" <b>\n", "rows": [{"n": 1.5, "ok": True}, {"n": None}], "none": [], "empty": {}, "odd key": "é"}


def rows(value):
    script = (f"{SOURCE.read_text(encoding='utf-8')}\nconst input = JSON.parse(require('fs').readFileSync(0, 'utf8'));\n"
              "process.stdout.write(JSON.stringify(jsonRows(input)));")
    out = subprocess.run([NODE, "-e", script], input=json.dumps(value), capture_output=True, text=True,
                         encoding="utf-8", timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


@pytest.mark.parametrize("value", [DATA, [], {}, [[1, [2]], "x"], "just text", None])
def test_lines_are_the_pretty_printed_json(value):
    """What is shown is exactly what Copy gives."""
    lines = ["  " * r["depth"] + (json.dumps(r["key"], ensure_ascii=False) + ": " if r["key"] is not None else "")
             + r["text"] + ("," if r["comma"] and r["kind"] != "open" else "") for r in rows(value)]
    assert "\n".join(lines) == json.dumps(value, ensure_ascii=False, indent=2)


def test_groups_know_where_they_end_and_values_their_path():
    out = rows(DATA)
    for i, r in enumerate(out):
        if r["kind"] == "open":
            end = out[r["end"]]
            assert end["kind"] == "close" and end["depth"] == r["depth"] and r["end"] > i
    paths = {r["path"]: r for r in out if r["kind"] != "close"}
    assert paths["rows[1].n"]["text"] == "null" and paths["rows"]["count"] == 2
    assert paths["rows[0].n"]["value"] == 1.5
