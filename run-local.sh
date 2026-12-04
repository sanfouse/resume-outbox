#!/bin/sh
set -eu
cd "$(dirname "$0")"
if [ ! -x .venv/bin/python ]; then
    python3.12 -m venv .venv
fi
.venv/bin/python -m pip --version >/dev/null 2>&1 || .venv/bin/python -m ensurepip
.venv/bin/python -m pip install -r requirements.txt
exec .venv/bin/python -m uvicorn app.web:app --host 127.0.0.1 --port 8080 --workers 1 --no-access-log
