FROM ubuntu:24.04@sha256:b70dd3c4c01054b2d52f59986b17a9b070612a0a8eee1bc8a8dde885bd120e18 AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get upgrade --no-install-recommends -y \
    && DEBIAN_FRONTEND=noninteractive apt-get install --no-install-recommends -y \
        ca-certificates libfbclient2 python3 \
    && rm -rf /var/lib/apt/lists/*

FROM base AS dependencies
COPY requirements-runtime.txt /tmp/requirements.txt
RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install --no-install-recommends -y python3-venv \
    && python3 -m venv /tmp/build \
    && python3 -m venv --without-pip /opt/venv \
    && /tmp/build/bin/python -m pip --python /opt/venv install --no-cache-dir -r /tmp/requirements.txt \
    && /tmp/build/bin/python -m pip --python /opt/venv check

FROM base AS runtime
ENV PATH=/opt/venv/bin:$PATH HOST=0.0.0.0
RUN groupadd --system --gid 10001 fire2api \
    && useradd --system --uid 10001 --gid fire2api --home-dir /app fire2api

WORKDIR /app
COPY --from=dependencies /opt/venv /opt/venv
COPY --chown=fire2api:fire2api app ./app
COPY --chown=fire2api:fire2api migrations ./migrations
COPY --chown=fire2api:fire2api alembic.ini main.py pyproject.toml ./
RUN mkdir -p /app/data && chown fire2api:fire2api /app/data \
    && test -z "$(find /app/data -mindepth 1 -print -quit)"

USER 10001:10001
VOLUME ["/app/data"]
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
  CMD python -c "import os, urllib.request; port = int(os.getenv('PORT', '8000')); urllib.request.urlopen(f'http://127.0.0.1:{port}/health', timeout=3)"

CMD ["python", "main.py"]
