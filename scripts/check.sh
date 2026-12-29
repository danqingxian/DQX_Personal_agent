#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
export PATH="$PWD/.venv/bin:$PATH"
export npm_config_offline=true PYRIGHT_PYTHON_IGNORE_WARNINGS=1
files=(.)
scan=(git ls-files -z)
web=true
if [[ $# == 2 && $1 == --changed-from ]]; then
  scan=(git diff --name-only --diff-filter=ACMRT -z "$2" --)
  files=()
  web=false
  while IFS= read -r -d '' file; do
    case "$file" in
      *.py|*.pyi) files+=("$file") ;;
      web/*) web=true ;;
    esac
  done < <("${scan[@]}")
elif [[ $# != 0 ]]; then
  echo 'usage: scripts/check.sh [--changed-from <ref>]' >&2
  exit 2
elif [[ ! -e .git ]]; then
  # A source archive has no Git index. Keep local workspaces and dependencies out.
  scan=(find . \( -name '.?*' -type d -o -name node_modules -o -name __pycache__
    -o -path ./web/dist -o -path ./web/test-results -o -path ./web/playwright-report
    -o -path ./evals/results -o -path ./career -o -path ./course \) -prune
    -o -type f ! -name 'keys.local.env' ! -name '.env*' ! -name '*.sqlite*' -print0)
fi
if (( ${#files[@]} )); then
  ruff format --check -- "${files[@]}"
  ruff check -- "${files[@]}"
fi
pyright
pytest -q --ignore=tests/test_layers.py
pytest -q tests/test_layers.py
if $web; then
  # Offline install from the npm cache; a fresh clone has no node_modules yet.
  [[ -d web/node_modules ]] || npm --prefix web ci --no-audit --no-fund
  npm --prefix web run check
  npm --prefix web run build
fi
"${scan[@]}" | python scripts/scan.py
