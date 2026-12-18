# Run `make help` for targets. Works with any Python 3.11+; set PYTHON=... to choose one.
VENV := .venv
VENVPY := $(VENV)/bin/python
PY ?= $(VENVPY)
DEP := $(if $(filter $(VENVPY),$(PY)),$(VENVPY),)
BASE ?= http://127.0.0.1:8000
# The branch or commit make mutation-diff compares with. BASE above is the app's URL.
DIFF_BASE ?= origin/main
ENV ?= local

# Local settings (gitignored). Plain KEY=value lines only.
ifneq (,$(wildcard .env))
include .env
# A bare `export` would also export every Makefile default (SVC_GATEWAY_URL, ENV, ...), so name each .env assignment.
export $(shell sed -n 's/^[[:space:]]*\(export[[:space:]]\{1,\}\)\{0,1\}\([A-Za-z_][A-Za-z0-9_]*\)[[:space:]]*[:?+]\{0,1\}=.*/\2/p' .env)
endif

.PHONY: help setup run test e2e lint demo break-it critical-demo datagen-demo data-demo services-faults mutation-diff

help:
	@echo "make setup          create .venv and install everything"
	@echo "make run            start the app at $(BASE)"
	@echo "make test           every suite but the browser one"
	@echo "make e2e            the browser suite"
	@echo "make lint           ruff and mypy"
	@echo "make demo           plant each app bug and name the check that catches it"
	@echo "make break-it       after editing app/: name what caught the edit"
	@echo "make critical-demo  critical values held, escalated and released"
	@echo "make datagen-demo   infer a schema, generate from it, check the output"
	@echo "make data-demo      plant each data-pipeline bug"
	@echo "make services-faultsplant each service bug"
	@echo "make mutation-diff  mutate the lines changed since DIFF_BASE"

$(VENVPY):
	@PYBIN=$$(scripts/find_python.sh) && echo "Using $$PYBIN" && "$$PYBIN" -m venv $(VENV)

setup: $(VENVPY)
	$(VENVPY) -m pip install --quiet -e ".[test,e2e,lint]" -c constraints.txt
	$(VENVPY) -m playwright install chromium

run: $(DEP)
	$(PY) -m uvicorn app.main:app --reload

test: $(DEP)
	$(PY) -m pytest --ignore=tests/e2e

e2e: $(DEP)
	$(PY) -m pytest tests/e2e

lint: $(DEP)
	$(PY) -m ruff check . && $(PY) -m mypy

demo: $(DEP)
	$(PY) scripts/fault_demo.py

break-it: $(DEP)
	$(PY) scripts/break_it.py

critical-demo: $(DEP)
	$(PY) scripts/critical_demo.py

datagen-demo: $(DEP)
	$(PY) scripts/datagen_demo.py

data-demo: $(DEP)
	$(PY) scripts/data_fault_demo.py

services-faults: $(DEP)
	$(PY) -m services.fault_demo

mutation-diff: $(DEP)
	$(PY) scripts/diff_mutation.py --base $(DIFF_BASE)
