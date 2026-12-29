PYTHON ?= python3.12
PYTEST ?= pytest

.PHONY: test check lint typecheck compileall install-check

test:
	PYTHONPATH=src $(PYTEST) -q

compileall:
	$(PYTHON) -m compileall -q src tests scripts

lint:
	ruff check src tests scripts

typecheck:
	mypy src

install-check:
	PYTHONPATH=src $(PYTHON) scripts/install_check.py

check: compileall test install-check
