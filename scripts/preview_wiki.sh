#!/usr/bin/env bash
# Preview the wiki (wiki/) locally, with live reload.
# Usage: scripts/preview_wiki.sh [port]
# The venv lives in a temp folder, so nothing is written to the repo.
set -euo pipefail

root="$(cd "$(dirname "$0")/.." && pwd)"
port="${1:-8000}"
work="${TMPDIR:-/tmp}/multiace-wiki-preview"

py=""
for c in python3 python py; do
  if command -v "$c" >/dev/null && "$c" -c "import sys; sys.exit(sys.version_info < (3, 8))" 2>/dev/null; then py="$c"; break; fi
done
[ -n "$py" ] || { echo "Python 3.8+ not found" >&2; exit 1; }

[ -d "$work/venv" ] || "$py" -m venv "$work/venv"
bin="$work/venv/bin"
[ -d "$bin" ] || bin="$work/venv/Scripts"   # Git Bash on Windows

# Reinstall only when the pinned versions change.
req="$root/scripts/wiki-requirements.txt"
if ! cmp -s "$req" "$work/installed.txt"; then
  "$bin/python" -m pip install --quiet -r "$req"
  cp "$req" "$work/installed.txt"
fi

export NO_MKDOCS_2_WARNING=1
echo "Open http://127.0.0.1:$port/Home/"
"$bin/python" "$root/scripts/wiki_conf.py" "$root/wiki" "$work/mkdocs.yml"
exec "$bin/python" -m mkdocs serve -f "$work/mkdocs.yml" -a "127.0.0.1:$port"
