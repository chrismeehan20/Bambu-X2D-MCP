#!/bin/bash
# Sets up the X2D connector on this Mac. Run it from this folder:  bash setup.sh
# It installs the Python parts inside this folder, then helps you pair your printer and add the connector to your
# apps. It asks before each of those. Run it again any time: it keeps your settings and projects.
set -euo pipefail
umask 077
cd "$(dirname "$0")"

find_uv() {
  command -v uv >/dev/null 2>&1 && return 0
  for d in /opt/homebrew/bin /usr/local/bin "$HOME/.local/bin"; do
    if [ -x "$d/uv" ]; then PATH="$d:$PATH"; return 0; fi
  done
  return 1
}
if ! find_uv; then
  for d in /opt/homebrew/bin /usr/local/bin; do if [ -x "$d/brew" ]; then PATH="$d:$PATH"; fi; done
  if [ -t 0 ] && command -v brew >/dev/null 2>&1; then
    printf "This needs uv (a Python installer). Install it with Homebrew now? [Y/n] "
    read -r yes || yes=n
    case "$yes" in ""|[yY]|[yY][eE][sS]) brew install uv ;; esac
  fi
  if ! find_uv; then
    echo "This needs uv (a Python installer). Install it with:  brew install uv"
    echo "Then run this script again."
    exit 1
  fi
fi

if [ -L config.json ] || { [ -e config.json ] && [ ! -f config.json ]; }; then
  echo "Use a private, regular config.json file in this folder."
  exit 1
fi
# Existing files are validated for ownership and hard links before Python tightens permissions.
if [ ! -f config.json ]; then
  (set -C; cat config.json.example > config.json)
fi

echo "Installing (the first time takes a minute)..."
uv sync --frozen --no-dev --quiet

result=0
.venv/bin/python run_server.py --setup || result=$?
echo
case "$result" in
  0) echo "All done." ;;
  2) echo "Done. Some checks above need attention." ;;
  *) echo "Setup failed. See the error above." ;;
esac
exit "$result"
