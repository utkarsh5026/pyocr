"""The Makefile is a list of aliases for tasks in makefile.py; this keeps the two from drifting apart.

A target missing from either side fails silently in practice (`make foo` says "no rule", or a task exists that
`make help` advertises but `make` can't run), so check it here instead.
"""

from __future__ import annotations

import importlib.util
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

pytest.importorskip("rich")


def _load_makefile_py():
    spec = importlib.util.spec_from_file_location("pyocr_makefile", ROOT / "makefile.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses look their module up here
    spec.loader.exec_module(module)
    return module


def _phony_targets() -> set[str]:
    text = (ROOT / "Makefile").read_text(encoding="utf-8")
    return {name for line in re.findall(r"^\.PHONY:(.*)$", text, re.MULTILINE) for name in line.split()}


def test_makefile_targets_match_tasks():
    tasks = set(_load_makefile_py().TASKS)
    assert _phony_targets() == tasks


def test_every_task_has_a_category_and_help(capsys):
    module = _load_makefile_py()
    for task in module.TASKS.values():
        assert task.category in module.CATEGORIES, task.name
        assert task.help, task.name
    assert module.main(["help"]) == 0
    assert module.main(["no-such-task"]) == 2


def _fake_venv(root: Path, name: str = ".venv") -> Path:
    python = root / name / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.touch()
    return python


def test_finds_the_projects_virtualenv(tmp_path):
    module = _load_makefile_py()
    assert module.venv_python(tmp_path) is None
    other = _fake_venv(tmp_path, "venv")
    assert module.venv_python(tmp_path) == other
    ours = _fake_venv(tmp_path)
    assert module.venv_python(tmp_path) == ours


def test_an_active_environment_wins_over_the_projects(tmp_path, monkeypatch):
    module = _load_makefile_py()
    monkeypatch.setattr(module, "venv_python", lambda: _fake_venv(tmp_path))
    monkeypatch.setattr(module, "in_environment", lambda: True)
    assert module.relaunch_in_venv(["serve"]) is None


def test_install_leaves_a_broken_virtualenv_alone_and_says_so(tmp_path, monkeypatch, capsys):
    module = _load_makefile_py()
    python = _fake_venv(tmp_path)  # an empty file: can't run
    monkeypatch.setattr(module, "venv_python", lambda: python)
    monkeypatch.setattr(module, "in_environment", lambda: False)
    assert module.install([]) == 1
    assert "is broken" in capsys.readouterr().out
    assert python.exists()


def test_without_rich_help_works_and_tasks_point_to_install(monkeypatch, capsys):
    module = _load_makefile_py()
    monkeypatch.setattr(module, "HAVE_RICH", False)
    monkeypatch.setattr(module, "console", None)
    monkeypatch.setenv("MAKELEVEL", "1")
    assert module.main([]) == 0
    assert module.main(["serve"]) == 1
    out = capsys.readouterr().out
    assert "Not set up yet" in out
    assert "Run this first: make install" in out


@pytest.mark.skipif(sys.platform == "win32" or not (shutil.which("make") and shutil.which("python")), reason="needs make")
def test_windows_branch_finds_python_without_a_posix_shell():
    """`command -v` and /dev/null left PYTHON empty on Windows, so every target failed."""
    # `make test` runs this inside another make, whose ARGS and flags would leak in
    leaks = {"MAKEFLAGS", "MFLAGS", "MAKELEVEL", "MAKEOVERRIDES", "ARGS", "PYTHON"}
    env = {k: v for k, v in os.environ.items() if k not in leaks}
    out = subprocess.run(["make", "-n", "OS=Windows_NT", "help"], cwd=ROOT, capture_output=True, text=True, env=env)
    assert out.stdout.strip() == "python makefile.py help", out.stderr
