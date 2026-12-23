# SPDX-License-Identifier: AGPL-3.0-only
# Build from services/ so the pinned Sellbird checkout is in the context:
#   scripts/bootstrap.sh && docker build -f services/sellbird-adapter/Dockerfile services
# Run it on a private network only; the API reaches it with SELLBIRD_ADAPTER_URL + SELLBIRD_ADAPTER_TOKEN.
FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy
COPY --from=ghcr.io/astral-sh/uv:0.8 /uv /usr/local/bin/uv
WORKDIR /srv
COPY sellbird-engine ./sellbird-engine
COPY sellbird-adapter/pyproject.toml sellbird-adapter/uv.lock sellbird-adapter/LICENSE ./sellbird-adapter/
WORKDIR /srv/sellbird-adapter
RUN uv sync --frozen --no-dev --no-install-project
COPY sellbird-adapter/sellbird_adapter ./sellbird_adapter
RUN useradd --uid 10002 --no-create-home sb && chown -R sb /srv
USER sb
ENV PATH="/srv/sellbird-adapter/.venv/bin:$PATH"
EXPOSE 8400
# Required: SELLBIRD_ADAPTER_TOKEN. Set SELLBIRD_ADAPTER_SOURCE_URL to where this exact source is published (AGPL §13).
CMD ["uvicorn", "sellbird_adapter.app:app", "--host", "0.0.0.0", "--port", "8400"]
