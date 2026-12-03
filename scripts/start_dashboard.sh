#!/usr/bin/env bash
set -euo pipefail
repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$repo_root"

# The server survives some WSL logouts; avoid creating a second listener.
if .venv/bin/python - <<'PY'
import os
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import urlopen
from dotenv import load_dotenv

load_dotenv(Path.cwd() / ".env")
port = int(os.getenv("MOBILE_PORT", "8000"))
try:
    urlopen(f"http://127.0.0.1:{port}/", timeout=2).close()
except HTTPError as error:
    raise SystemExit(0 if error.code == 401 else 1)
except (URLError, TimeoutError, OSError):
    raise SystemExit(1)
PY
then
    exit 0
fi

exec .venv/bin/python -m src.mobile.dashboard
