# Three-Concurrent-Upload Document Benchmark (Locust)

Runs one-shot concurrent document uploads (`upload-init` -> S3 `PUT` -> `upload-confirm` -> poll `GET` status until terminal `completed` / `failed`).

## Install Benchmark Dependency Group (Separate from Runtime)

```powershell
cd backend
uv sync --group benchmark
```

Production container builds (`uv sync --frozen --no-dev`) exclude the `benchmark` group.

## Required Environment Variables

- `API_BASE_URL` — e.g. `http://localhost:8000`
- `AUTH_TOKEN` — Bearer JWT from `/api/v1/auth/login` or `/api/v1/auth/register`
- `CONVERSATION_ID` — UUID of a conversation owned by the authenticated user
- `TEST_DOCUMENT_PATHS` — Comma-separated file paths (one distinct path/filename per virtual user)
- Optional: `POLL_INTERVAL_SECONDS` (default `1.0`), `INGESTION_TIMEOUT_SECONDS` (default `300.0`), `LOCUST_SUMMARY_JSON`

## Execution Command (3 Concurrent Users, 1 Upload Each)

```powershell
cd backend
$env:API_BASE_URL = "http://localhost:8000"
$env:AUTH_TOKEN = "<jwt_token>"
$env:CONVERSATION_ID = "<conversation_uuid>"
$env:TEST_DOCUMENT_PATHS = "load_tests/fixtures/doc_1.pdf,load_tests/fixtures/doc_2.pdf,load_tests/fixtures/doc_3.pdf"

.\.venv\Scripts\locust.exe `
  -f load_tests/locustfile_documents.py `
  --headless `
  --host $env:API_BASE_URL `
  -u 3 `
  -r 3 `
  -t 360s `
  --stop-timeout 15 `
  --csv load_tests/results/three_uploads
```

Monitor containers concurrently using `docker stats`:

```powershell
docker stats --format "table {{.Name}}\t{{.CPUPerc}}\t{{.MemUsage}}\t{{.MemPerc}}" synapse_backend synapse_qdrant synapse_db
```
