FROM python:3.13-slim
COPY --from=ghcr.io/astral-sh/uv:0.9 /uv /usr/local/bin/uv
# The app runs from the uv venv; the base image's pip only adds its vendored CVEs.
RUN python -m pip uninstall -y --root-user-action=ignore pip
ENV UV_LINK_MODE=copy UV_COMPILE_BYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project
COPY photo_ingest ./photo_ingest
RUN uv sync --frozen --no-dev --no-editable
USER 1000:1000
EXPOSE 8080
CMD ["/app/.venv/bin/photo-ingest"]
