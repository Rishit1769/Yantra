#!/bin/bash
# FORCE-generated worker runner v3 (local host).
case "${FORCE_WORKER_RUNNER:-}" in
  /*) exec /bin/bash "$FORCE_WORKER_RUNNER" "$@" ;;
  *) printf "%s\n" "FORCE requires an active run with a worker launcher." >&2; exit 97 ;;
esac
