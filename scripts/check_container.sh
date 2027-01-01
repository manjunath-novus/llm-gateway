#!/usr/bin/env bash
# Run on an isolated Docker host with the local demo ports available.
set -euo pipefail
compose=(docker compose -f docker-compose.yml -f compose.api.yaml)
"${compose[@]}" config --quiet
"${compose[@]}" build api
"${compose[@]}" up -d --wait --wait-timeout 90 postgres redis
"${compose[@]}" run --rm --no-deps api python -m alembic upgrade head
"${compose[@]}" run --rm --no-deps api python -m alembic check
"${compose[@]}" up -d --wait --wait-timeout 90 api
"${compose[@]}" exec -T api python - <<'PY'
import os
from importlib.util import find_spec
from pathlib import Path

assert os.getuid() == 10001
assert not Path(".env").exists()
assert find_spec("pytest") is None
assert not os.access("app/main.py", os.W_OK)
PY
curl -fsS --max-time 5 http://127.0.0.1:8030/health/live
curl -fsS --max-time 5 http://127.0.0.1:8030/health/ready
