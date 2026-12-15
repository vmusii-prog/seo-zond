#!/bin/bash
# SEO ZOND - build for macOS.
# In Terminal:  bash <drag this file here>   (or: bash ~/Downloads/seo-zond-1.1.0/build_mac.sh)
set -e
cd "$(dirname "$0")"
SRC="$(pwd)"
echo "=== SEO ZOND: збірка для macOS"
echo "    Код: $SRC"

# The folder must not stay "quarantined" (downloaded files are), otherwise macOS may block parts of the build
xattr -dr com.apple.quarantine "$SRC" 2>/dev/null || true

# ---- find Python 3.10+ (python.org installer or Homebrew; the system /usr/bin/python3 is usually too old)
PY=""
for c in python3.12 python3.13 python3.11 python3.10 \
         /Library/Frameworks/Python.framework/Versions/3.12/bin/python3 \
         /Library/Frameworks/Python.framework/Versions/3.13/bin/python3 \
         /Library/Frameworks/Python.framework/Versions/3.11/bin/python3 \
         /opt/homebrew/bin/python3 /usr/local/bin/python3 python3; do
  if command -v "$c" >/dev/null 2>&1; then
    if "$c" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' 2>/dev/null; then
      PY="$(command -v "$c")"
      break
    fi
  fi
done

if [ -z "$PY" ]; then
  if command -v brew >/dev/null 2>&1; then
    echo "=== Python 3.10+ не знайдено. Встановлюю Python 3.12 через Homebrew..."
    brew install python@3.12
    PY="$(brew --prefix)/bin/python3.12"
  else
    echo ""
    echo "Потрібен Python 3.12. Завантажте інсталятор 'macOS 64-bit universal2 installer' з"
    echo "    https://www.python.org/downloads/macos/"
    echo "встановіть його і запустіть цей файл ще раз."
    open "https://www.python.org/downloads/macos/" 2>/dev/null || true
    exit 1
  fi
fi

echo "=== Python: $PY ($("$PY" --version 2>&1))"
"$PY" "$SRC/build_app.py" "$@"
