PYTHON ?= python3
VENV ?= .venv
PIP := $(VENV)/bin/pip
PYTEST := $(VENV)/bin/pytest
RUFF := $(VENV)/bin/ruff

.PHONY: install install-dev test test-fast lint format coverage clean

install:
	$(PYTHON) -m venv $(VENV)
	$(PIP) install -r requirements.txt

install-dev: install
	$(PIP) install -r requirements-dev.txt

test:
	$(PYTEST) -q

test-fast:
	$(PYTEST) -q -m unit

lint:
	$(RUFF) check .

format:
	$(RUFF) format .

coverage:
	$(PYTEST) -q --cov=. --cov-report=term-missing

clean:
	rm -rf .pytest_cache .ruff_cache __pycache__ bridge/__pycache__ .coverage htmlcov
