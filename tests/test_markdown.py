"""The Markdown view (static/markdown.js), run in Node when it is installed.

The renderer turns text from untrusted documents into HTML, so its escaping is worth testing even though the rest
of the frontend has no JavaScript tests. Only its pure functions run here; there is no DOM.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from html.parser import HTMLParser
from pathlib import Path

import pytest

import pyocr_toolkit

from .test_api import client, doc_id  # noqa: F401  (fixtures)

STATIC = Path(pyocr_toolkit.__file__).parent / "static"
NODE = shutil.which("node")
needs_node = pytest.mark.skipif(not NODE, reason="node is not installed")


def run_js(expression: str, value):
    esc = re.search(r"^const esc = .*$", (STATIC / "common.js").read_text(encoding="utf-8"), re.MULTILINE).group()
    script = (f"{(STATIC / 'markdown.js').read_text(encoding='utf-8')}\n{esc}\n"
              "const input = JSON.parse(require('fs').readFileSync(0, 'utf8'));\n"
              f"process.stdout.write(JSON.stringify({expression}));")
    out = subprocess.run([NODE, "-e", script], input=json.dumps(value), capture_output=True, text=True,
                         encoding="utf-8", timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def render(text: str) -> str:
    return run_js("markdownHtml(input)", text)


@needs_node
@pytest.mark.parametrize("source, html", [
    ("# Title #\ntext\nmore", "<h1>Title</h1><p>text\nmore</p>"),
    ("Title\n===\n\nSub\n---", "<h1>Title</h1><h2>Sub</h2>"),
    ("a\n\n***\n\n#hashtag", "<p>a</p><hr><p>#hashtag</p>"),
    ("**bold** *it* ***both*** ~~no~~ `a*b*`",
     "<p><strong>bold</strong> <em>it</em> <em><strong>both</strong></em> <del>no</del> <code>a*b*</code></p>"),
    ("snake_case_name 2 * 3 * 4 \\*as is\\*", "<p>snake_case_name 2 * 3 * 4 *as is*</p>"),
    ("- a\n  - b\n- c", "<ul><li>a<ul><li>b</li></ul></li><li>c</li></ul>"),
    ("3. a\n4. b", '<ol start="3"><li>a</li><li>b</li></ol>'),
    ("- a\n\n- b", "<ul><li><p>a</p></li><li><p>b</p></li></ul>"),
    ("It was\n1987. A year", "<p>It was\n1987. A year</p>"),
    ("> quote\n> - x", "<blockquote><p>quote</p><ul><li>x</li></ul></blockquote>"),
    ("```\n<b> # no\n```", '<pre class="code">&lt;b&gt; # no</pre>'),
    ("```markdown\n# Whole reply\n```", "<h1>Whole reply</h1>"),
    ("x<sup>2</sup> &amp; y<br>z", "<p>x<sup>2</sup> &amp; y<br>z</p>"),
    ("[illegible] [figure: bar chart]", "<p>[illegible] [figure: bar chart]</p>"),
])
def test_markdown_blocks_and_inline(source, html):
    assert render(source) == html


@needs_node
def test_markdown_table_keeps_every_cell():
    html = render("| Item | Price |\n|:--|--:|\n| a \\| b | 1 |\n| | |\n| x | 2 | extra |")
    assert '<th>Item</th><th class="md-right">Price</th>' in html
    assert '<td>a | b</td><td class="md-right">1</td>' in html
    assert '<td></td><td class="md-right"></td>' in html
    assert "<td>extra</td>" in html
    assert "<table>" not in render("one | two\nthree | four")


@needs_node
def test_markdown_task_list():
    html = render("- [x] done\n- [ ] open")
    assert html.count('type="checkbox" disabled') == 2 and html.count(" checked") == 1


@needs_node
@pytest.mark.parametrize("source", [
    "<script>alert(1)</script>",
    "<img src=x onerror=alert(1)>",
    "![x](https://tracker.example/p.png)",
    '![" onmouseover="alert(1)](x"onmouseover="alert(1))',
    "[x](javascript:alert(1))",
    "[x](JaVaScRiPt&colon;alert(1))",
    '[x](https://a/"onmouseover="alert(1))',
    '[a](https://a/![onclick=alert(1)](y"z))',
    '[a](https://a/`"onclick="alert(1)`)',
    '[`c` https://b.example](https://a.example/\\"onclick=1)',
    "<https://a/\"onclick=alert(1)>",
    '| a |\n|---|\n| <svg onload=alert(1)> |',
    "\x01" + "0\x02 <b onclick=alert(1)>x</b>",
])
def test_markdown_from_a_document_is_harmless(source):
    allowed = {"a": {"href", "target", "rel"}, "span": {"class", "title"}, "td": {"class"}, "th": {"class"},
               "div": {"class"}}
    problems = []

    class Check(HTMLParser):
        def handle_starttag(self, tag, attrs):
            if tag in ("script", "img", "svg"):
                problems.append(tag)
            problems.extend((tag, name) for name, _ in attrs if name not in allowed.get(tag, set()))
            problems.extend(v for name, v in attrs if name == "href" and not v.startswith("https://"))

    html = render(source)
    Check().feed(html)
    assert not problems, html
    assert "undefined" not in html


@needs_node
def test_markdown_link_label_keeps_its_formatting():
    html = render("[**a** `b`](https://x.example/p_(1)?a=1&b=2), https://y.example/z.")
    assert 'href="https://x.example/p_(1)?a=1&amp;b=2"' in html
    assert "><strong>a</strong> <code>b</code></a>, <a " in html and html.endswith("z</a>.</p>")


@needs_node
@pytest.mark.parametrize("text", ["> " * 5000, "**a " * 30000, "_a" * 9000, "*" * 19000 + "a", "[" * 19000,
                                  "- " * 9000, "`a" * 9000, "x**a" + "*" * 19000, "<b>" * 6000, "|" * 50000 + "\n|-|"])
def test_markdown_handles_hostile_text_quickly(text):
    assert run_js("(() => { const t = Date.now(); markdownHtml(input); return Date.now() - t; })()", text) < 5000


@needs_node
def test_custom_prompt_text_is_offered_as_markdown_only_when_it_looks_like_it():
    for text, expected in [("# Title", True), ("| a |\n|---|", True), ("Invoice #12\n- item", False), ("", False)]:
        assert run_js("looksLikeMarkdown(input)", text) is expected


def test_sources_say_which_text_is_markdown(client, doc_id):  # noqa: F811
    for mode in ("verbatim", "markdown"):
        r = client.post(f"/api/documents/{doc_id}/pages/0/llm", json={"provider": "fake", "prompt_mode": mode})
        assert r.status_code == 200, r.text
    sources = client.get(f"/api/documents/{doc_id}/sources").json()
    assert {s["prompt_mode"]: s["markdown"] for s in sources if s["kind"] == "llm"} == {"verbatim": False, "markdown": True}
    assert client.get(f"/documents/{doc_id}/text").text.count('data-markdown="yes"') == 1
    engines = {e["id"]: e["markdown"] for e in client.get("/api/config").json()["ocr_engines"]}
    assert engines["mistral"] is True and engines["tesseract"] is False
