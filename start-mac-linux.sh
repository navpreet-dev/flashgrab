#!/usr/bin/env bash
# FlashGrab engine starter for macOS and Linux
cd "$(dirname "$0")" || exit 1
echo "Starting the FlashGrab engine and opening the page..."
if [ "$(uname)" = "Darwin" ]; then
  open flashgrab.html 2>/dev/null
else
  xdg-open flashgrab.html 2>/dev/null &
fi
if command -v python3 >/dev/null 2>&1; then
  python3 flashgrab-engine.py
else
  echo "Python 3 is not installed yet."
  echo "Install it from https://www.python.org/downloads/ and run this file again."
fi
