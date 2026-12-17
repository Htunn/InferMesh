#!/bin/sh
# SPEC-001 C-8: PROMETHEUS_MULTIPROC_DIR must be cleaned at process start so
# stale per-worker metric files from a previous container don't leak into a
# fresh scrape (gunicorn multiprocess mode, AC-9).
set -e

if [ -n "$PROMETHEUS_MULTIPROC_DIR" ]; then
  rm -rf "${PROMETHEUS_MULTIPROC_DIR:?}"/*
  mkdir -p "$PROMETHEUS_MULTIPROC_DIR"
fi

exec "$@"
