# Procia Cloud — Backend

Kubernetes Management Platform API built with FastAPI + PostgreSQL.

## Quick start

```bash
# 1 — Install dependencies into .venv
make install

# 2 — Edit the environment file
nano .env   # set DATABASE_URL, SECRET_KEY, etc.

# 3 — Start the server
make run          # production
make dev          # with auto-reload
```

## Direct commands

```bash
# Activate the venv manually
source .venv/bin/activate
uvicorn main:app --host 0.0.0.0 --port 8000

# Or via Poetry
VIRTUAL_ENV=.venv poetry run procia-cloud
```

## Environment variables (.env)

| Variable       | Required | Description                              |
|----------------|----------|------------------------------------------|
| DATABASE_URL   | yes      | postgresql://user:pass@host:5432/db      |
| SECRET_KEY     | yes      | Random secret for JWT signing            |
| DEBUG          |          | true enables auto-reload + debug logs    |
| HOST           |          | Bind address (default 0.0.0.0)           |
| PORT           |          | Port (default 8000)                      |
| PROMETHEUS_URL |          | Global Prometheus fallback URL           |

## API docs

- Swagger UI : http://localhost:8000/docs
- ReDoc      : http://localhost:8000/redoc
