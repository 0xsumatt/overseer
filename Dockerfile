FROM python:3.12-slim

# uv installs exactly what uv.lock names, each file checked against its hash,
# so a rebuild never picks up a release the tests have not run on.
COPY --from=ghcr.io/astral-sh/uv:0.13.4@sha256:9f130421e930bfbdc563c00740466603f8723158e90297d07957c2294640262b /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_NO_CACHE=1 UV_PYTHON_DOWNLOADS=never

WORKDIR /app

# Dependencies first, so this layer is reused until the lock changes.
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-install-project
COPY src ./src
RUN uv sync --frozen --no-editable
ENV PATH="/app/.venv/bin:$PATH"

# Scrape config (edit + rebuild, or mount over it via compose to change live).
COPY symbols.toml ./

# Run as a non-root user.
RUN useradd --create-home app
USER app

# The scheduler is the long-running service. Supervised via compose restart.
CMD ["overseer-scheduler"]
