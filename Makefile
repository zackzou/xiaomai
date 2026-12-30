PYTHON ?= python3
export PYTHONPATH := src

.PHONY: test smoke lint check

test:
	$(PYTHON) -m unittest discover -s tests -v

smoke:
	$(PYTHON) scripts/smoke.py

lint:
	ruff check .

check: lint test smoke
