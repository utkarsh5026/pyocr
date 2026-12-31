# pyocr-toolkit developer commands.
#
# Every target is a thin alias for `python makefile.py <target>`, where the real logic and the rich output live
# (so Windows users without `make` can run the same tasks). Run `make` or `make help` for the grouped list.
#
# Pass extra arguments to the underlying tool with ARGS, e.g.
#   make test ARGS="-k compare"
#   make serve ARGS="--port 9000 --open"
#
# `make install` creates .venv, and every other target uses it from then on: no activation needed. An environment
# you activated yourself wins. PYTHON=/path/to/python only chooses the interpreter that starts makefile.py.

# Windows make runs commands with cmd.exe (or no shell at all), where `command -v` and /dev/null don't exist, so
# ask each candidate to run instead. That also skips the Microsoft Store stub, a `python` that runs nothing.
# `:=` matters: with `?=` the search would run again on every use.
ifndef PYTHON
  ifeq ($(OS),Windows_NT)
    PYTHON := $(or $(if $(shell python -c "print(1)"),python),$(if $(shell py -c "print(1)"),py),$(if $(wildcard .venv/Scripts/python.exe),".venv/Scripts/python.exe"))
  else
    PYTHON := $(shell command -v python3 2>/dev/null || command -v python 2>/dev/null)
  endif
endif
ifeq ($(strip $(PYTHON)),)
  $(error Python 3.10+ was not found on PATH. Install it from https://www.python.org/downloads/ (on Windows, tick "Add python.exe to PATH"), open a new terminal, or run: make PYTHON=/path/to/python)
endif

ARGS   ?=
TASK    = @$(PYTHON) makefile.py $@ $(ARGS)

.DEFAULT_GOAL := help

# 🛠️  Setup ------------------------------------------------------------------
.PHONY: install init doctor providers
install init doctor providers:
	$(TASK)

# 🧪 Quality -----------------------------------------------------------------
.PHONY: lint fix test check
lint fix test check:
	$(TASK)

# 🚀 Run ---------------------------------------------------------------------
.PHONY: serve dev site
serve dev site:
	$(TASK)

# 📦 Build & Release ---------------------------------------------------------
.PHONY: build version
build version:
	$(TASK)

# 🐳 Docker ------------------------------------------------------------------
.PHONY: docker-build docker-up docker-down docker-logs
docker-build docker-up docker-down docker-logs:
	$(TASK)

# 🧰 Info & Housekeeping -----------------------------------------------------
.PHONY: info clean help
info clean help:
	$(TASK)
