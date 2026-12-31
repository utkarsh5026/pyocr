"""Jsonify: work out the JSON structure that suits one page, whatever the page is, and say why.

Structured extraction (:mod:`pyocr_toolkit.extract`) needs someone to know the
fields up front. Jsonify is for the page nobody has described yet: an invoice, a
chart, a photo, an exam, a blank sheet. It takes two model calls, on purpose:

1. **Design.** The model studies the page and replies with a :class:`PageDesign`:
   what the page is, why it should be structured this way, and the fields.
2. **Fill.** The design becomes a JSON Schema and the page is run through the
   ordinary extraction pipeline, so the values are schema-enforced, validated,
   cached, exportable, and the same structure can be run on other pages.

One call that returned structure and values together couldn't be enforced: the
provider would have to know the schema before the model had invented it.

Fields come back as a flat list of *paths* (``charts[].series[].points[].x``)
rather than a tree. A tree of any depth needs a recursive schema, which every
provider's strict mode rejects; a list of paths is flat and still describes any
nesting. :func:`parse_design` turns it into a tree and is lenient: models on
prompt-only providers bend the shape, and a design that was paid for should be
used if it can be understood at all.

:func:`coverage` then checks the result without a model: how much of the page's own
text ended up in the JSON, and which values aren't in that text.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any, Literal

from pydantic import BaseModel, Field

from . import extract

FieldType = Literal["string", "number", "integer", "boolean", "enum", "list", "object", "table"]
_SCALARS = ("string", "number", "integer", "boolean", "enum")

#: OpenAI's strict mode allows 10 levels and a table uses two (array + object), so 5 path segments always fit.
MAX_DEPTH = 5
MAX_FIELDS = 200


# ------------------------------------------------------------------ what the model replies with
# Field order matters: models write in this order, so the inventory and the reasoning come before
# the fields they should lead to.
class _DesignField(BaseModel):
    path: str = Field(description="full path in snake_case; [] marks a list, e.g. total or line_items[].amount")
    type: FieldType
    description: str = Field(description="instruction for whoever fills the field in; empty when the path says it all")
    reason: str = Field(description="one short sentence: why this field exists and has this type and place")
    evidence: str = Field(description="a few words copied exactly from the page that show it; empty for visual content")
    options: list[str] = Field(description="allowed values when type is enum; otherwise empty")
    may_be_empty: bool = Field(description="true if the value is blank or missing somewhere on this page")


class _Alternative(BaseModel):
    structure: str = Field(description="another structure you considered, in a few words")
    why_not: str = Field(description="one sentence: why the chosen structure is better")


class PageDesign(BaseModel):
    page_type: str = Field(description="what this page is, in 1-5 words, e.g. Utility bill, Bar chart, Blank page")
    summary: str = Field(description="one or two sentences on what the page says or shows")
    contents: list[str] = Field(description="inventory: every distinct block on the page, in reading order")
    reasoning: str = Field(description="2-5 sentences: why this structure is the best one for this page")
    title: str = Field(description="short name for the structure, e.g. Utility bill")
    fields: list[_DesignField]
    alternatives: list[_Alternative] = Field(description="one to three other structures considered")
    caveats: list[str] = Field(description="anything unreadable, cut off, ambiguous or left out; empty if none")
    confidence: Literal["high", "medium", "low"]


def design_schema() -> dict[str, Any]:
    """The normalized schema a design reply must follow."""
    return extract.normalize(PageDesign.model_json_schema())


# ------------------------------------------------------------------ reply -> structure
@dataclass
class _Node:
    type: str = ""  # empty = only implied by a child's path so far
    repeated: bool = False  # some path wrote it with []
    description: str = ""
    reason: str = ""
    evidence: str = ""
    options: list[str] = field(default_factory=list)
    may_be_empty: bool = False
    children: dict[str, _Node] = field(default_factory=dict)

    def settle(self) -> None:
        """Make the declared type agree with the children the paths gave it."""
        for child in self.children.values():
            child.settle()
        if self.children:
            self.type = "table" if self.repeated or self.type in ("table", "list") else "object"
        elif self.repeated or self.type in ("table", "list"):
            self.type = "list"
        elif self.type == "enum" and self.options:
            pass
        elif self.type not in _SCALARS or self.type == "enum":
            self.type = "string"

    def schema(self) -> dict[str, Any]:
        out: dict[str, Any] = {"description": self.description} if self.description else {}
        if self.type == "object":
            return {**out, **_object(self.children)}
        if self.type == "table":
            return {**out, "type": "array", "items": _object(self.children)}
        if self.type == "list":
            return {**out, "type": "array", "items": {"type": "string"}}
        if self.type == "enum":
            return {**out, "enum": self.options}
        return {**out, "type": self.type}

    @property
    def required(self) -> bool:
        """Whether the field is non-nullable.

        Providers limit how many nullable fields a schema may have, and everything here was just seen on the
        page, so text and containers are only nullable when the model says they can be empty ("" and [] still
        say "nothing"). The other types have no empty value, and without null the model would have to make one up.
        """
        if self.type in ("object", "table", "list"):
            return True
        return self.type == "string" and not self.may_be_empty


def _object(children: dict[str, _Node]) -> dict[str, Any]:
    required = [name for name, node in children.items() if node.required]
    return {"type": "object", "properties": {name: node.schema() for name, node in children.items()},
            **({"required": required} if required else {})}


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _texts(value: Any) -> list[str]:
    return [t for t in map(_text, value) if t] if isinstance(value, list) else []


def _segments(path: str) -> list[tuple[str, bool]]:
    """``"$.Line items[0].amount"`` -> ``[("Line_items", True), ("amount", False)]``."""
    out = []
    for part in re.sub(r"^\$\.?", "", path.strip()).split("."):
        name = re.sub(r"\W+", "_", re.sub(r"\[[^\]]*\]", "", part).strip()).strip("_")
        if name:
            out.append((name, "[" in part))
        elif "[" in part and out:  # "rows.[].x"
            out[-1] = (out[-1][0], True)
    return out


def _walk(children: dict[str, _Node], prefix: str = "") -> Iterator[tuple[str, _Node]]:
    for name, node in children.items():
        path = prefix + name
        yield path, node
        yield from _walk(node.children, path + ("[]." if node.type == "table" else "."))


def parse_design(data: Any) -> dict[str, Any]:
    """A :class:`PageDesign` reply -> the record that is stored: cleaned up, plus its JSON ``schema``.

    ``schema`` is ``None`` when the model found nothing to structure (a blank page).
    Raises :class:`extract.SchemaError` when the reply can't be used at all.
    """
    if not isinstance(data, dict):
        raise extract.SchemaError("the reply isn't a page design")
    root: dict[str, _Node] = {}
    caveats = _texts(data.get("caveats"))
    skipped = 0
    raw_fields = data.get("fields") if isinstance(data.get("fields"), list) else []
    for i, f in enumerate(raw_fields):
        segments = _segments(_text(f.get("path"))) if isinstance(f, dict) else []
        if not segments:
            continue
        if len(segments) > MAX_DEPTH or i >= MAX_FIELDS:
            skipped += 1
            continue
        level = root
        for name, repeated in segments:
            node = level.setdefault(name, _Node())
            node.repeated |= repeated
            level = node.children
        if node.type:  # the same path twice: keep the first
            continue
        node.type = _text(f.get("type")) or "string"
        node.description, node.reason = _text(f.get("description")), _text(f.get("reason"))
        node.evidence = _text(f.get("evidence"))
        node.options = list(dict.fromkeys(_texts(f.get("options"))))
        node.may_be_empty = f.get("may_be_empty") is True
    for node in root.values():
        node.settle()
    if skipped:
        caveats.append(f"{skipped} proposed field{'s were' if skipped > 1 else ' was'} left out: the limits are "
                       f"{MAX_FIELDS} fields and {MAX_DEPTH} levels of nesting")

    reasoning, page_type = _text(data.get("reasoning")), _text(data.get("page_type"))
    title = _text(data.get("title")) or page_type or "Page data"
    if not root and not (reasoning or _text(data.get("summary"))):
        raise extract.SchemaError("the model proposed no fields and didn't say why")
    alternatives = data.get("alternatives") if isinstance(data.get("alternatives"), list) else []
    return {
        "page_type": page_type or title,
        "summary": _text(data.get("summary")),
        "contents": _texts(data.get("contents")),
        "reasoning": reasoning,
        "title": title,
        "schema": {"title": title, **_object(root)} if root else None,
        "fields": [{"path": path, "type": n.type, "description": n.description, "reason": n.reason,
                    "evidence": n.evidence} for path, n in _walk(root)],
        "alternatives": [{"structure": _text(a.get("structure")), "why_not": _text(a.get("why_not"))}
                         for a in alternatives if isinstance(a, dict) and _text(a.get("structure"))],
        "caveats": caveats,
        "confidence": data.get("confidence") if data.get("confidence") in ("high", "medium", "low") else "medium",
    }


def blank_design() -> dict[str, Any]:
    """The design of a page that is one flat colour; no model needs to be paid to see that."""
    return parse_design({
        "page_type": "Blank page", "summary": "The page is completely blank.", "confidence": "high",
        "reasoning": "Every pixel of the page has the same colour, so there is nothing to structure. "
                     "No model was called.",
    })


# ------------------------------------------------------------------ checking the result against the page's text
# Chinese and Japanese don't put spaces between words, so each character counts as one. Numbers stay whole:
# split at the point, a misread "$84.21" would pass because "84" and "21" are each somewhere on the page.
_CJK = "\u3040-\u30ff\u3400-\u9fff\uf900-\ufaff"
_TOKEN = re.compile(rf"\d+(?:[.,:/-]\d+)*|[{_CJK}]|[^\W_{_CJK}]+")
_HYPHENATED = re.compile(r"(\w)[-\u00ad]\n(\w)")
_MAX_LISTED = 8


def _tokens(text: str) -> list[str]:
    return [m.group().casefold() for m in _TOKEN.finditer(text)]


def _leaves(data: Any, path: str = "") -> Iterator[tuple[str, Any]]:
    if isinstance(data, dict):
        for k, v in data.items():
            yield from _leaves(v, f"{path}.{k}" if path else str(k))
    elif isinstance(data, list):
        for i, v in enumerate(data):
            yield from _leaves(v, f"{path}[{i}]")
    elif data is not None:
        yield path, data


def coverage(page_text: str, data: Any, schema: dict[str, Any]) -> dict[str, Any] | None:
    """How much of ``page_text`` is in ``data``, and which values of ``data`` aren't in ``page_text``.

    Words are counted with repeats, so a table that lost half its rows doesn't pass because the same words
    appear elsewhere. A printed label counts as kept when it became a field name ("Total due" ->
    ``total_due``). ``missing`` lists what was left out as it is printed, longest first; ``unsupported`` the
    text values with a word the page doesn't have. ``None`` when the page has no words.
    """
    text = _HYPHENATED.sub(r"\1\2", page_text)
    words = list(_TOKEN.finditer(text))
    if not words:
        return None
    leaves = list(_leaves(data))
    have = Counter(t for _, v in leaves for t in _tokens(str(v)))
    names = {t for path in extract.field_paths(schema) for t in _tokens(path.replace("_", " "))}
    known = {w.group().casefold() for w in words} | set(_tokens(page_text))

    covered, runs, run = 0, [], []
    for w in words:
        token = w.group().casefold()
        if have[token] > 0:
            have[token] -= 1
        elif token not in names:
            if run and "\n" in text[run[-1].end():w.start()]:  # one snippet per printed line
                runs.append(run)
                run = []
            run.append(w)
            continue
        covered += 1
        if run:
            runs.append(run)
            run = []
    if run:
        runs.append(run)
    missing = [" ".join(text[r[0].start():r[-1].end()].split()) for r in sorted(runs, key=len, reverse=True)]
    unsupported = [{"path": path, "value": v} for path, v in leaves
                   if isinstance(v, str) and any(t not in known for t in _tokens(v))]
    return {
        "words": len(words), "covered": covered,
        "percent": covered * 100 // len(words),  # rounded down: 100 means nothing is missing
        "missing": missing[:_MAX_LISTED], "missing_count": len(missing),
        "unsupported": unsupported[:_MAX_LISTED], "unsupported_count": len(unsupported),
    }


__all__ = ["MAX_DEPTH", "MAX_FIELDS", "PageDesign", "blank_design", "coverage", "design_schema", "parse_design"]
