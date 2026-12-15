#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"
if [[ -n "${PYTHON:-}" ]]; then
    interpreter=$PYTHON
elif [[ -x .venv/bin/python ]]; then
    interpreter=.venv/bin/python
else
    interpreter=python3
fi
if ! "$interpreter" -c 'import sys; assert sys.version_info >= (3, 11); import flask, pymupdf, pptx, numpy, PIL, shapely, jsonschema, fontTools, skimage'; then
    echo 'Use Python 3.11+ and install the dependencies with python -m pip install -e .' >&2
    exit 1
fi
exec "$interpreter" -B web_app/app.py "$@"
