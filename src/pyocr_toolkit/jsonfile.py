"""Reading and writing the JSON files under ``DATA_DIR``.

Two things go wrong with a plain ``path.write_text(json.dumps(...))``:

* Without ``encoding=`` Python uses the system's encoding. On Windows that is usually
  cp1252, which has no ``₹``, ``→`` or Hindi, so saving a page that contains one fails.
* ``write_text`` empties the file *before* it encodes the text, so that failure (or a
  crash) leaves a 0-byte file that breaks every later read.

So files are always UTF-8, and are written under a temporary name and then moved into place.
"""

from __future__ import annotations

import json
import locale
import logging
import time
import uuid
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)


def clean_text(text: str) -> str:
    """``text`` without lone surrogates (half an emoji): no UTF-8 file or HTTP response can carry them."""
    return text.encode("utf-16", "surrogatepass").decode("utf-16", "replace")


def write_json(path: Path, data: Any, **dumps_options: Any) -> None:
    """Replace ``path`` with ``data`` as UTF-8 JSON; on any error the old file stays as it was."""
    raw = json.dumps(data, ensure_ascii=False, **dumps_options).encode("utf-8")
    # Unique, so two writers of one file can't mix; not *.json, so folder scans never pick it up.
    tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        tmp.write_bytes(raw)
        for attempt in range(5):
            try:
                tmp.replace(path)
                return
            except PermissionError:  # Windows: another thread is reading the old file right now
                if attempt == 4:
                    raise
                time.sleep(0.05)
    finally:
        tmp.unlink(missing_ok=True)


def read_json(path: Path) -> Any:
    """Parse a JSON file. Raises ``OSError`` or ``ValueError`` when it is missing or damaged."""
    raw = path.read_bytes()
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:  # saved by 0.8.0 or older on Windows, in the system's encoding
        text = raw.decode(locale.getpreferredencoding(False))
    return json.loads(text)


def read_cache(path: Path, *required: str) -> dict[str, Any] | None:
    """Like :func:`read_json` for results that can be extracted again: missing or damaged is ``None``.

    Damaged includes valid JSON that isn't an object with every ``required`` key. One bad file then reads as
    "not extracted yet" instead of breaking every page that lists the document.
    """
    try:
        data = read_json(path)
        if not isinstance(data, dict) or any(k not in data for k in required):
            raise ValueError("not a saved result")
        return data
    except FileNotFoundError:
        return None
    except ValueError as exc:
        log.warning("ignoring damaged cache file %s (%s); extract that page again to replace it", path, exc)
        return None
