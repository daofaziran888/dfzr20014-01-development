#!/usr/bin/env bash
set -eu
cd "$(dirname "$0")"
[ -x .venv/bin/uvicorn ] || python3 install_dependencies.py
exec .venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000
