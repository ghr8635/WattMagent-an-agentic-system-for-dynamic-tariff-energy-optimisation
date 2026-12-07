# syntax=docker/dockerfile:1
# Pin the base image by digest once the "Refresh pins" workflow has produced one: set the default
# below to the line in base-image-digest.txt (python@sha256:...) or pass --build-arg BASE_IMAGE=...
ARG BASE_IMAGE=python:3.12-slim

FROM ${BASE_IMAGE} AS build
WORKDIR /app
# requirements.loc[k] is a glob on purpose: the build works whether or not a lockfile is committed.
COPY pyproject.toml README.md LICENSE requirements.loc[k] ./
COPY src ./src
# With requirements.lock (made by the "Refresh pins" workflow) every dependency is installed at an
# exact version and checked against its hash; the project itself is then added without
# dependencies. Without it the newest allowed versions are installed (not reproducible).
RUN python -m venv /opt/venv \
    && if [ -f requirements.lock ]; then \
         echo "installing the locked dependencies" \
         && /opt/venv/bin/pip install --no-cache-dir --require-hashes -r requirements.lock \
         && /opt/venv/bin/pip install --no-cache-dir --no-deps "."; \
       else \
         echo "no requirements.lock: installing the newest allowed versions" \
         && /opt/venv/bin/pip install --no-cache-dir "."; \
       fi

FROM ${BASE_IMAGE}
# Pull in Debian security fixes published since the base image was built (the image scan fails
# on fixed HIGH/CRITICAL findings). Even with a digest this is not byte-for-byte reproducible.
# APT_REFRESH is only here to change the cache key: without it, a build cache (CI keeps one) would
# reuse an old "upgrade" layer and never see newer fixes. CI passes the run id; a plain local build
# keeps its cache until you pass a new value (--build-arg APT_REFRESH=$(date +%s)).
ARG APT_REFRESH=none
RUN echo "apt refresh: ${APT_REFRESH}" \
    && apt-get update \
    && apt-get upgrade -y --no-install-recommends \
    && rm -rf /var/lib/apt/lists/*
RUN useradd --create-home --uid 10001 app
COPY --from=build /opt/venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH" PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
USER app
WORKDIR /home/app
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=3s CMD python -c "import urllib.request as u; u.urlopen('http://127.0.0.1:8000/healthz', timeout=2)"
CMD ["uvicorn", "--factory", "wattmagent.api.app:create_app", "--host", "0.0.0.0", "--port", "8000"]
