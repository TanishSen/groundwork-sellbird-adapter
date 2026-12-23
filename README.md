# Sellbird adapter

AGPL-3.0-only (see `LICENSE`). A small HTTP service that runs the **unmodified** Sellbird engine
(https://github.com/ethanplusai/sellbird, pinned in `scripts/bootstrap.sh`) and exposes parts of it to Groundwork:

| Endpoint | What it does |
|---|---|
| `GET /health` | Liveness, Sellbird version and commit |
| `GET /source` | Where this service's source and Sellbird's source can be obtained (AGPL §13) |
| `POST /v1/profile` | Signals from a company's public website, people named on its team pages, published emails |
| `GET /v1/discovery/providers` · `POST /v1/discover` | Sellbird's business discovery sources (those with keys set) |
| `POST /v1/gate` | Sellbird's deterministic pre-send checks for one email |
| `POST /v1/deliverability` | SPF, DKIM, DMARC and MX checks for a sending domain |

Every `/v1` call needs `Authorization: Bearer $SELLBIRD_ADAPTER_TOKEN`. The service keeps no state and should only
be reachable from the Groundwork API on a private network.

## Run
```bash
scripts/bootstrap.sh                      # from the repo root: clones the pinned engine
cd services/sellbird-adapter && uv sync
SELLBIRD_ADAPTER_TOKEN=... uv run uvicorn sellbird_adapter.app:app --port 8400
```
`scripts/dev.sh` does this for you. Container: `docker build -f services/sellbird-adapter/Dockerfile services`.

Environment: `SELLBIRD_ADAPTER_TOKEN` (required), `SELLBIRD_ADAPTER_SOURCE_URL` (public URL of this source, required
before serving users), `SELLBIRD_COMMIT`, `SELLBIRD_MAX_CONCURRENT`, and any Sellbird discovery keys
(`GET /v1/discovery/providers` lists the missing ones per source, e.g. `SERPER_API_KEY`).

## Test
`uv run ruff check . && uv run pytest -q` (no network: fake sites via httpx MockTransport).

## Licence
This directory is licensed AGPL-3.0-only. If you run a modified version for users over a network you must offer them
its source. Sellbird is © Voyage Studios LLC d/b/a Sellbird, AGPL-3.0; its notices are kept unchanged.
