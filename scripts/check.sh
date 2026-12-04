#!/usr/bin/env bash
# The repository validation gate. The pre-push hook and CI run it.
#
#   bash scripts/check.sh              # every group
#   bash scripts/check.sh python       # ruff, pyright, pytest
#   bash scripts/check.sh frontend     # typecheck and production build
#   bash scripts/check.sh public       # public-tree guard and its self-test
set -euo pipefail

root=$(git rev-parse --show-toplevel)
cd "$root"

groups=("$@")
if [ ${#groups[@]} -eq 0 ]; then
  groups=(python frontend public)
fi

fail() {
  printf 'CHECK FAILED: %s\n' "$1" >&2
  exit 1
}

step() {
  printf '>> %s\n' "$*" >&2
  "$@"
}

# A git worktree has no `.venv`; use the main checkout's interpreter.
resolve_python() {
  if [ -n "${PYTHON_BIN:-}" ]; then
    printf '%s\n' "$PYTHON_BIN"
    return
  fi
  local main_root candidate
  main_root=$(cd "$(git rev-parse --git-common-dir)/.." && pwd -P)
  for candidate in \
    "$root/.venv/bin/python" "$root/.venv/Scripts/python.exe" \
    "$main_root/.venv/bin/python" "$main_root/.venv/Scripts/python.exe"; do
    if [ -x "$candidate" ]; then
      printf '%s\n' "$candidate"
      return
    fi
  done
  command -v python3 || command -v python ||
    fail 'no Python interpreter found. Create .venv (pip install -e ".[dev]") or set PYTHON_BIN.'
}

check_python() {
  local py
  py=$(resolve_python)
  step "$py" -m ruff format --check src ||
    fail 'formatting. Fix with: ruff format src'
  step "$py" -m ruff check src ||
    fail 'lint. Fix with: ruff check --fix src'
  step "$py" -m pyright --pythonpath "$py" ||
    fail 'pyright (strict). Fix the reported types.'
  step "$py" -m pytest -q ||
    fail 'pytest.'
}

check_frontend() {
  [ -d frontend/node_modules ] ||
    fail 'frontend/node_modules is missing. Run: (cd frontend && npm ci)'
  (cd frontend && step npm run typecheck && step npm run build) ||
    fail 'frontend typecheck or build.'
}

check_public() {
  step bash scripts/check_public_tree.sh ||
    fail 'public-tree guard. Remove the listed file or value from tracked content.'
  step bash scripts/test_public_tree_guard.sh ||
    fail 'public-tree guard self-test.'
}

for group in "${groups[@]}"; do
  case "$group" in
    python) check_python ;;
    frontend) check_frontend ;;
    public) check_public ;;
    *) fail "unknown group '$group'. Use: python, frontend, public." ;;
  esac
done
printf 'All checks passed: %s\n' "${groups[*]}" >&2
