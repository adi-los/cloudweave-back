POETRY     := /home/halim/.local/bin/poetry
VENV       := $(CURDIR)/.venv
PYTHON     := /usr/bin/python3.12
PY_VENV    := $(VENV)/bin/python
PIP_VENV   := $(VENV)/bin/pip

.PHONY: install run dev stop logs clean

## ── Setup ────────────────────────────────────────────────────────────────────

install: ## Create .venv and install all dependencies
	$(PYTHON) -m venv $(VENV)
	$(PIP_VENV) install --upgrade pip -q
	$(PIP_VENV) install -r requirements.txt -q
	$(PIP_VENV) install -e . -q
	@echo "✓ Installation complete — run 'make run' to start"

## ── Run ──────────────────────────────────────────────────────────────────────

run: ## Start the API server (production mode)
	VIRTUAL_ENV=$(VENV) $(POETRY) run procia-cloud

dev: ## Start the API server with auto-reload (development mode)
	VIRTUAL_ENV=$(VENV) $(POETRY) run uvicorn main:app \
	  --host 0.0.0.0 --port 8000 --reload \
	  --app-dir $(CURDIR)

stop: ## Kill the running server
	@pkill -f "uvicorn" 2>/dev/null && echo "✓ Server stopped" || echo "Server not running"
	@sleep 1

## ── Maintenance ──────────────────────────────────────────────────────────────

clean: ## Remove the virtual environment
	rm -rf $(VENV)
	@echo "✓ .venv removed"

help: ## Show this help
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | \
	  awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-10s\033[0m %s\n", $$1, $$2}'
