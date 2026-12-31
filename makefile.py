#!/usr/bin/env python3
"""Developer task runner for pyocr-toolkit, rendered with rich.

Why a Python file behind the Makefile instead of shell recipes: the project runs on Linux, macOS *and* Windows
(see CI), and shell one-liners in a Makefile don't survive cmd.exe. Every `make <target>` is a thin alias for
`python makefile.py <target>`, so Windows users without `make` get the same commands, and the logic (which
interpreter, which paths, what counts as "done") lives in one readable place.

Each task is a function registered with `@task(...)`, which gives it a category, an emoji and a one-line help
string. `python makefile.py` (or `make`) with no task prints the grouped help table built from that registry.

`install` puts everything in `.venv`, and later tasks find it there by themselves (`relaunch_in_venv`), so nobody has
to activate anything. That means this file starts under whatever Python is around, before any dependency exists:
`install` and `help` must keep working with the standard library alone.

Extra arguments are passed straight through to the underlying tool:

    python makefile.py test -k compare          make test ARGS="-k compare"
    python makefile.py serve --port 9000        make serve ARGS="--port 9000"
"""

from __future__ import annotations

import os
import platform
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

try:
    from rich import box
    from rich.console import Console, Group
    from rich.panel import Panel
    from rich.rule import Rule
    from rich.table import Table
    from rich.text import Text

    HAVE_RICH = True
except ImportError:  # Not installed yet: only `install` and a plain `help` run without it (see main).
    HAVE_RICH = False

ROOT = Path(__file__).resolve().parent
PY = sys.executable
MIN_PYTHON = (3, 10)
VENV_DIRS = (".venv", "venv")  # the first is the one `install` creates
PKG_INIT = ROOT / "src" / "pyocr_toolkit" / "__init__.py"

# Windows consoles may not be UTF-8: degrade emojis instead of crashing (same trick as the pyocr CLI).
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(errors="replace")
        except (ValueError, OSError):
            pass

console = Console(highlight=False) if HAVE_RICH else None


# ---------------------------------------------------------------- registry
@dataclass(frozen=True)
class Category:
    title: str
    emoji: str
    style: str


SETUP = Category("Setup", "🛠️ ", "cyan")
QUALITY = Category("Quality", "🧪", "green")
RUN = Category("Run", "🚀", "magenta")
BUILD = Category("Build & Release", "📦", "yellow")
DOCKER = Category("Docker", "🐳", "blue")
MISC = Category("Info & Housekeeping", "🧰", "bright_black")
CATEGORIES = [SETUP, QUALITY, RUN, BUILD, DOCKER, MISC]


@dataclass(frozen=True)
class Task:
    name: str
    category: Category
    emoji: str
    help: str
    func: Callable[[list[str]], int]
    example: str = ""
    needs: str = ""


TASKS: dict[str, Task] = {}


def task(name: str, category: Category, emoji: str, help: str, example: str = "", needs: str = ""):
    """Register a function as `python makefile.py <name>`. The function gets the extra CLI args, returns an exit code.

    `needs` is a module the task can't run without; if it's missing, the user is sent to `install`.
    """

    def decorator(func: Callable[[list[str]], int]) -> Callable[[list[str]], int]:
        TASKS[name] = Task(name, category, emoji, help, func, example, needs)
        return func

    return decorator


# ---------------------------------------------------------------- helpers
def version() -> str:
    match = re.search(r'__version__\s*=\s*"([^"]+)"', PKG_INIT.read_text(encoding="utf-8"))
    return match.group(1) if match else "?"


def fmt_seconds(seconds: float) -> str:
    return f"{seconds:.1f}s" if seconds < 60 else f"{int(seconds // 60)}m {seconds % 60:.0f}s"


def run(cmd: list[str], title: str, emoji: str = "▶️ ", env: dict[str, str] | None = None) -> int:
    """Run a command with a header rule and a ✅/❌ footer. Output streams live, it is never captured."""
    console.print()
    console.print(Rule(f"{emoji} [bold]{title}[/]", style="bright_black", align="left"))
    shown = " ".join("python" if part == PY else part for part in cmd)
    console.print(f"[dim]❯ {shown}[/]\n")
    start = time.perf_counter()
    try:
        code = subprocess.call(cmd, cwd=ROOT, env={**os.environ, **(env or {})})
    except FileNotFoundError:
        console.print(f"[red]❌ {cmd[0]} not found on PATH.[/]")
        return 127
    except KeyboardInterrupt:
        console.print("\n[yellow]⏹️  interrupted[/]")
        return 130
    elapsed = fmt_seconds(time.perf_counter() - start)
    if code == 0:
        console.print(f"\n[green]✅ {title} passed[/] [dim]in {elapsed}[/]")
    else:
        console.print(f"\n[red]❌ {title} failed (exit {code})[/] [dim]after {elapsed}[/]")
    return code


def need(binary: str, hint: str) -> bool:
    """Return True if `binary` is on PATH, otherwise print a friendly install hint."""
    if shutil.which(binary):
        return True
    console.print(Panel(f"[bold]{binary}[/] isn't installed or isn't on PATH.\n{hint}",
                        title="❌ missing tool", border_style="red", expand=False))
    return False


def need_module(module: str, install: str) -> bool:
    import importlib.util

    if importlib.util.find_spec(module):
        return True
    console.print(Panel(f"Python package [bold]{module}[/] is missing.\nInstall it with: [cyan]{install}[/]",
                        title="❌ missing package", border_style="red", expand=False))
    return False


def tesseract_version() -> str | None:
    exe = shutil.which("tesseract")
    if not exe:
        return None
    try:
        out = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=10)
        return (out.stdout or out.stderr).splitlines()[0].strip()
    except (OSError, subprocess.SubprocessError, IndexError):
        return "installed (version unknown)"


# ---------------------------------------------------------------- 🫧 environment (standard library only)
def say(message: str = "") -> None:
    print(message, flush=True)  # flush: keeps our lines in order with the output of child processes


def how_to(name: str) -> str:
    """The command for a task, the way this user runs tasks (make sets MAKELEVEL for its recipes)."""
    return f"make {name}" if os.environ.get("MAKELEVEL") else f"python makefile.py {name}"


def in_environment() -> bool:
    """Is this Python from a virtualenv or a named conda env, i.e. one the user chose for the project?"""
    if sys.prefix != sys.base_prefix:
        return True
    conda = os.environ.get("CONDA_PREFIX")
    return bool(conda) and os.environ.get("CONDA_DEFAULT_ENV") != "base" and Path(conda) == Path(sys.prefix)


def venv_python(root: Path = ROOT) -> Path | None:
    """The Python of the project's own virtualenv, if there is one."""
    for name in VENV_DIRS:
        for relative in ("Scripts/python.exe", "bin/python"):
            if (root / name / relative).exists():
                return root / name / relative
    return None


def relaunch_in_venv(argv: list[str]) -> int | None:
    """Run the task with the project's virtualenv instead, and return its exit code. None means: carry on here."""
    python = None if in_environment() else venv_python()
    if python is None or argv[:1] == ["install"]:  # install picks (and checks) the environment itself
        return None
    # Not os.execv: on Windows it returns to the prompt while the task is still running.
    try:
        child = subprocess.Popen([str(python), str(ROOT / "makefile.py"), *argv])
    except OSError as exc:
        say(f"Could not start {python}: {exc}\nDelete the folder {python.parent.parent} and run: {how_to('install')}")
        return 1
    while True:
        try:
            return child.wait()
        except KeyboardInterrupt:  # Ctrl+C reaches the child too: let it shut down and report
            continue


def install(args: list[str]) -> int:
    """Set up the project: find or create the environment, install into it, then say what to do next."""

    def step(cmd: list[str]) -> bool:
        try:
            return subprocess.call(cmd, cwd=ROOT) == 0
        except OSError as exc:
            say(str(exc))
            return False

    def works(*cmd: str) -> bool:
        try:
            return subprocess.run([python, *cmd], cwd=ROOT, capture_output=True).returncode == 0
        except OSError:
            return False

    existing = None if in_environment() else venv_python()
    python = str(existing or PY)
    if existing and not works("-c", "pass"):
        folder = existing.parent.parent
        say(f"The virtualenv in {folder} is broken (was its Python removed or upgraded?).")
        say(f"Delete that folder, then run: {how_to('install')}")
        return 1
    if not works("-c", f"import sys; sys.exit(sys.version_info < {MIN_PYTHON})"):
        say(f"pyocr-toolkit needs Python {MIN_PYTHON[0]}.{MIN_PYTHON[1]} or newer, and {python} is older.")
        say("Get a newer one from https://www.python.org/downloads/, then run: make install PYTHON=/path/to/python")
        return 1

    if in_environment():
        say(f"[1/2] Using the active environment: {sys.prefix}")
    elif existing:
        say(f"[1/2] Using the project's virtualenv: {existing.parent.parent}")
    else:
        folder = ROOT / VENV_DIRS[0]
        say(f"[1/2] Creating a virtualenv in {folder} (Python {platform.python_version()})")
        fresh = not folder.exists()
        if not step([PY, "-m", "venv", str(folder)]):
            if fresh:  # a half-made one would be picked up by the next run
                shutil.rmtree(folder, ignore_errors=True)
            say("\nCould not create the virtualenv. On Debian/Ubuntu, run: sudo apt install python3-venv")
            return 1
        python = str(venv_python())
        # Python 3.10 can come with a pip too old for editable installs of this project.
        step([python, "-m", "pip", "install", "--quiet", "--disable-pip-version-check", "--upgrade", "pip"])

    if not works("-m", "pip", "--version"):  # e.g. a virtualenv made by uv
        step([python, "-m", "ensurepip", "--upgrade"])
    say("[2/2] Installing pyocr-toolkit and the dev tools (a few minutes the first time)\n")
    if not step([python, "-m", "pip", "install", "--disable-pip-version-check", "-e", ".[dev]", *args]):
        say("\nThe install failed; pip's message above says why. Common causes: no network or a proxy, or (on Windows)")
        say(f"a running `pyocr serve` that locks its files. Then run again: {how_to('install')}")
        return 1

    say("\nDone. Next:")
    say(f"  {how_to('serve')}   start the app on http://127.0.0.1:8000")
    say(f"  {how_to('doctor')}  check OCR and the LLM providers")
    say(f"  {how_to('help')}    list every command")
    if not shutil.which("tesseract"):
        hint = {"Windows": "choco install tesseract (or the UB Mannheim installer)",
                "Darwin": "brew install tesseract"}.get(platform.system(), "sudo apt install tesseract-ocr")
        say(f"\nOptional: Tesseract isn't on PATH, so its OCR is off. Everything else works. To add it: {hint}")
    return 0


def plain_help() -> int:
    """`help` before rich is installed."""
    say("pyocr-toolkit developer commands")
    for cat in CATEGORIES:
        say(f"\n{cat.title}")
        for t in TASKS.values():
            if t.category is cat:
                say(f"  {t.name:<14}{t.help}")
    say(f"\nNot set up yet. Start with: {how_to('install')}")
    return 0


# ---------------------------------------------------------------- 🛠️ setup
@task("install", SETUP, "📥", "Set everything up: create .venv, install the app and the dev tools")
def t_install(args: list[str]) -> int:
    return install(args)


@task("init", SETUP, "📝", "Write a .env template to the repo root (pyocr init)", "make init ARGS=--force",
      needs="pyocr_toolkit")
def t_init(args: list[str]) -> int:
    return run([PY, "-m", "pyocr_toolkit", "init", *args], "pyocr init", "📝")


@task("doctor", SETUP, "🩺", "Check Tesseract, LLM providers and the data directory", needs="pyocr_toolkit")
def t_doctor(args: list[str]) -> int:
    return run([PY, "-m", "pyocr_toolkit", "doctor", *args], "pyocr doctor", "🩺")


@task("providers", SETUP, "🤖", "List LLM providers and whether each one is configured", needs="pyocr_toolkit")
def t_providers(args: list[str]) -> int:
    return run([PY, "-m", "pyocr_toolkit", "providers", *args], "pyocr providers", "🤖")


# ---------------------------------------------------------------- 🧪 quality
@task("lint", QUALITY, "🔍", "Lint with ruff (same command as CI)", needs="ruff")
def t_lint(args: list[str]) -> int:
    return run([PY, "-m", "ruff", "check", "src", "tests", *args], "ruff check", "🔍")


@task("fix", QUALITY, "🔧", "Auto-fix safe lint issues (import order, upgrades, ...)", needs="ruff")
def t_fix(args: list[str]) -> int:
    return run([PY, "-m", "ruff", "check", "--fix", "src", "tests", *args], "ruff check --fix", "🔧")


@task("test", QUALITY, "🧪", "Run the test suite (no network or API keys needed)", 'make test ARGS="-k compare"',
      needs="pytest")
def t_test(args: list[str]) -> int:
    code = run([PY, "-m", "pytest", "-q", *args], "pytest", "🧪")
    if not shutil.which("tesseract"):
        console.print("[yellow]⚠️  tesseract isn't on PATH, so the OCR tests were skipped.[/]")
    return code


@task("check", QUALITY, "✅", "Lint + tests with a summary: the project's definition of done", needs="pytest")
def t_check(args: list[str]) -> int:
    steps = [("🔍", "Lint", lambda: t_lint([])), ("🧪", "Tests", lambda: t_test(args))]
    results: list[tuple[str, str, int, float]] = []
    for emoji, label, step in steps:
        start = time.perf_counter()
        code = step()
        results.append((emoji, label, code, time.perf_counter() - start))

    table = Table(box=box.ROUNDED, show_header=True, header_style="bold")
    table.add_column("Step")
    table.add_column("Result")
    table.add_column("Time", justify="right", style="dim")
    for emoji, label, code, seconds in results:
        status = "[green]✅ passed[/]" if code == 0 else f"[red]❌ failed (exit {code})[/]"
        table.add_row(f"{emoji} {label}", status, fmt_seconds(seconds))
    ocr = "[green]✅ ran[/]" if shutil.which("tesseract") else "[yellow]⚠️  skipped (no tesseract)[/]"
    table.add_row("🔤 OCR tests", ocr, "")

    ok = all(code == 0 for *_, code, _ in results)
    console.print()
    console.print(Panel(table, title="📋 check summary", border_style="green" if ok else "red", expand=False))
    return 0 if ok else 1


# ---------------------------------------------------------------- 🚀 run
@task("serve", RUN, "🌐", "Start the web app on http://127.0.0.1:8000", 'make serve ARGS="--port 9000 --open"',
      needs="pyocr_toolkit")
def t_serve(args: list[str]) -> int:
    return run([PY, "-m", "pyocr_toolkit", "serve", *args], "pyocr serve", "🌐")


@task("dev", RUN, "♻️ ", "Start the app with auto-reload on source changes (127.0.0.1:8000)", needs="pyocr_toolkit")
def t_dev(args: list[str]) -> int:
    cmd = [PY, "-m", "uvicorn", "pyocr_toolkit.api:create_app", "--factory", "--reload",
           "--reload-dir", "src", "--host", "127.0.0.1", "--port", "8000", *args]
    return run(cmd, "uvicorn --reload", "♻️ ")


@task("site", RUN, "📚", "Preview the GitHub Pages site in docs/ on http://127.0.0.1:8001")
def t_site(args: list[str]) -> int:
    port = args[0] if args else "8001"
    console.print(f"[cyan]📚 Serving docs/ at[/] [bold link=http://127.0.0.1:{port}]http://127.0.0.1:{port}[/]")
    return run([PY, "-m", "http.server", port, "--bind", "127.0.0.1", "--directory", "docs"], "docs site", "📚")


# ---------------------------------------------------------------- 📦 build & release
@task("build", BUILD, "🏗️ ", "Build the wheel and sdist into dist/")
def t_build(args: list[str]) -> int:
    if not need_module("build", f'"{PY}" -m pip install build'):
        return 1
    code = run([PY, "-m", "build", *args], "python -m build", "🏗️ ")
    dist = ROOT / "dist"
    if code == 0 and dist.is_dir():
        table = Table(box=box.SIMPLE, show_header=True, header_style="bold")
        table.add_column("📦 Artifact")
        table.add_column("Size", justify="right")
        for f in sorted(dist.iterdir()):
            table.add_row(f.name, f"{f.stat().st_size / 1024:.0f} KB")
        console.print(table)
    return code


@task("version", BUILD, "🏷️ ", "Show the version and check __init__.py and pyproject.toml agree")
def t_version(args: list[str]) -> int:
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    match = re.search(r'^version\s*=\s*"([^"]+)"', pyproject, re.MULTILINE)
    in_toml = match.group(1) if match else "?"
    in_init = version()
    ok = in_toml == in_init

    table = Table(box=box.ROUNDED, show_header=True, header_style="bold")
    table.add_column("File")
    table.add_column("Version", style="bold")
    table.add_row("src/pyocr_toolkit/__init__.py", in_init)
    table.add_row("pyproject.toml", in_toml)
    console.print(table)
    if ok:
        console.print(f"[green]✅ in sync: {in_init}[/]")
        return 0
    console.print("[red]❌ out of sync. Set the same version in both files (and add a CHANGELOG.md entry).[/]")
    return 1


# ---------------------------------------------------------------- 🐳 docker
DOCKER_HINT = "Install Docker Desktop or Docker Engine: https://docs.docker.com/get-docker/"


@task("docker-build", DOCKER, "🔨", "Build the pyocr-toolkit image (Tesseract included)")
def t_docker_build(args: list[str]) -> int:
    if not need("docker", DOCKER_HINT):
        return 1
    return run(["docker", "build", "-t", "pyocr-toolkit", *args, "."], "docker build", "🔨")


@task("docker-up", DOCKER, "⬆️ ", "Start the app with docker compose on 127.0.0.1:8000")
def t_docker_up(args: list[str]) -> int:
    if not need("docker", DOCKER_HINT):
        return 1
    return run(["docker", "compose", "up", "-d", "--build", *args], "docker compose up", "⬆️ ")


@task("docker-down", DOCKER, "⬇️ ", "Stop the compose stack (the data volume is kept)")
def t_docker_down(args: list[str]) -> int:
    if not need("docker", DOCKER_HINT):
        return 1
    return run(["docker", "compose", "down", *args], "docker compose down", "⬇️ ")


@task("docker-logs", DOCKER, "📜", "Follow the container logs")
def t_docker_logs(args: list[str]) -> int:
    if not need("docker", DOCKER_HINT):
        return 1
    return run(["docker", "compose", "logs", "-f", *args], "docker compose logs", "📜")


# ---------------------------------------------------------------- 🧰 info & housekeeping
@task("info", MISC, "ℹ️ ", "Show the environment: Python, package, Tesseract, Docker, git")
def t_info(args: list[str]) -> int:
    def found(value: str | None, missing: str = "not found") -> str:
        return f"[green]{value}[/]" if value else f"[yellow]{missing}[/]"

    branch = None
    if shutil.which("git"):
        out = subprocess.run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=ROOT, capture_output=True, text=True)
        branch = out.stdout.strip() or None
    in_venv = sys.prefix != getattr(sys, "base_prefix", sys.prefix)

    table = Table(box=box.ROUNDED, show_header=False)
    table.add_column(style="bold")
    table.add_column()
    table.add_row("📦 pyocr-toolkit", version())
    table.add_row("🐍 Python", f"{platform.python_version()} [dim]({PY})[/]")
    table.add_row("🫧 Virtualenv", "[green]active[/]" if in_venv else "[yellow]none (system Python)[/]")
    table.add_row("💻 Platform", f"{platform.system()} {platform.machine()}")
    table.add_row("🔤 Tesseract", found(tesseract_version(), "not found: OCR disabled, OCR tests skip"))
    table.add_row("🐳 Docker", found(shutil.which("docker")))
    table.add_row("🌿 Git branch", found(branch))
    console.print(Panel(table, title="ℹ️  environment", border_style="cyan", expand=False))
    return 0


CLEAN_TOP = ["build", "dist", ".pytest_cache", ".ruff_cache", "htmlcov", ".coverage"]
SKIP_DIRS = {".git", ".venv", "venv", "env", "node_modules", "data"}


@task("clean", MISC, "🧹", "Delete build output and caches (never touches data/ or .env)")
def t_clean(args: list[str]) -> int:
    targets = [ROOT / name for name in CLEAN_TOP]
    targets += list(ROOT.glob("*.egg-info")) + list((ROOT / "src").glob("*.egg-info"))
    for dirpath, dirnames, _ in os.walk(ROOT):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        if "__pycache__" in dirnames:
            targets.append(Path(dirpath) / "__pycache__")
            dirnames.remove("__pycache__")

    removed = []
    for path in targets:
        if not path.exists():
            continue
        if path.is_dir():
            shutil.rmtree(path, ignore_errors=True)
        else:
            path.unlink(missing_ok=True)
        removed.append(path.relative_to(ROOT).as_posix())

    if not removed:
        console.print("[green]✨ Already clean.[/]")
        return 0
    table = Table(box=box.SIMPLE, show_header=True, header_style="bold")
    table.add_column(f"🧹 Removed {len(removed)} item(s)")
    for item in sorted(removed):
        table.add_row(f"[dim]{item}[/]")
    console.print(table)
    return 0


@task("help", MISC, "❓", "Show this help")
def t_help(args: list[str]) -> int:
    header = Text.assemble(("📄 pyocr-toolkit ", "bold cyan"), (f"v{version()}", "bold"),
                           ("  ·  developer commands", "dim"))
    console.print(Panel(header, border_style="cyan", expand=False))

    for cat in CATEGORIES:
        tasks = [t for t in TASKS.values() if t.category is cat]
        table = Table(box=box.SIMPLE_HEAD, show_header=False, padding=(0, 1), pad_edge=False)
        table.add_column(no_wrap=True, width=3)
        table.add_column(style=f"bold {cat.style}", no_wrap=True, min_width=20)
        table.add_column()
        for t in tasks:
            table.add_row(t.emoji, f"make {t.name}", t.help)
        console.print(Panel(table, title=f"{cat.emoji} [bold {cat.style}]{cat.title}[/]", title_align="left",
                            border_style=cat.style, expand=False, padding=(0, 1)))

    examples = Table(box=None, show_header=False, padding=(0, 1))
    examples.add_column(style="green", no_wrap=True)
    for t in TASKS.values():
        if t.example:
            examples.add_row(t.example)
    tips = Group(
        Text("Pass extra arguments to the underlying tool with ARGS:", style="bold"),
        examples,
        Text("No make (e.g. Windows)? Run the same tasks with: python makefile.py <task> [args...]", style="dim"),
    )
    console.print(Panel(tips, title="💡 [bold]Tips[/]", title_align="left", border_style="bright_black", expand=False))
    return 0


# ---------------------------------------------------------------- entry point
def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    name, args = (argv[0], argv[1:]) if argv else ("help", [])
    if name in ("-h", "--help"):
        name = "help"
    if not HAVE_RICH and name == "help":
        return plain_help()
    if not HAVE_RICH and name != "install":
        say(f"pyocr-toolkit isn't set up yet. Run this first: {how_to('install')}")
        return 1
    selected = TASKS.get(name)
    if selected is None:
        console.print(f"[red]❌ Unknown task:[/] [bold]{name}[/]\n")
        t_help([])
        return 2
    if selected.needs and not need_module(selected.needs, how_to("install")):
        return 1
    return selected.func(args)


if __name__ == "__main__":
    relaunched = relaunch_in_venv(sys.argv[1:])
    sys.exit(main() if relaunched is None else relaunched)
