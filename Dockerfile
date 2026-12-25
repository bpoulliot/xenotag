# PINS (roadmap I22, ~/docker I320): the base by digest (the tag it follows is the comment;
# scripts/bump_pins.py moves it), uv by version + installer sha256 (the same values as CI;
# tests/test_ci_pins.py holds them equal), and every Python package from uv.lock.
# The apt layer below is NOT pinned on purpose (I17): it must pick up Debian's fixes.
# FROM python:3.12-slim
FROM python@sha256:d348349087e79cfc52b4a3eda389c62ff9cee8f71f01cafb9e0f4e3e7eb70c14

RUN apt-get update && apt-get upgrade -y && apt-get install -y --no-install-recommends \
    ffmpeg \
    curl \
    fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# From the lock: `uv sync --frozen` installs exactly what uv.lock pins for the runtime
# dependencies (no dev/lint groups). UV_PROJECT_ENVIRONMENT=/usr/local is the image's own
# python, where `pip install` put them; --inexact leaves the base image's pip alone. uv is
# used here and deleted in the same layer.
ARG UV_VERSION=0.14.0
ARG UV_INSTALLER_SHA256=1cf969be5fcc047c827961e3d01261692caa370a456a3c422cdb1e8baed247f3
COPY pyproject.toml uv.lock scripts/install_uv.sh ./
RUN UV_VERSION="${UV_VERSION}" UV_INSTALLER_SHA256="${UV_INSTALLER_SHA256}" \
    sh ./install_uv.sh /tmp/uv \
 && UV_PROJECT_ENVIRONMENT=/usr/local UV_PYTHON_DOWNLOADS=never UV_LINK_MODE=copy \
    /tmp/uv/uv sync --frozen --inexact --no-dev --no-cache --compile-bytecode \
 && rm -rf /tmp/uv ./install_uv.sh ./pyproject.toml ./uv.lock

COPY VERSION .
COPY app/ ./app/

RUN useradd --uid 1000 --no-create-home --shell /sbin/nologin xenotag \
    && chown -R xenotag /app
USER xenotag

EXPOSE 7755

ENV PYTHONUNBUFFERED=1
ENV CONFIG_PATH=/config/config.yml

ARG BUILD_VERSION=dev
LABEL org.opencontainers.image.title="Xenotag" \
      org.opencontainers.image.description="Jellyfin media tagger and poster badge overlay service" \
      org.opencontainers.image.source="https://github.com/bpoulliot/xenotag" \
      org.opencontainers.image.version="${BUILD_VERSION}" \
      org.opencontainers.image.licenses="MIT"

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "7755"]
