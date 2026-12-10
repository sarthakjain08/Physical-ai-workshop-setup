#!/bin/sh
# Physical AI workshop setup — Linux / macOS entry point.
#
# Run from a clone of this repository:
#     sh install.sh
# or without cloning:
#     curl -fsSL https://raw.githubusercontent.com/sarthakjain08/Physical-ai-workshop-setup/main/install.sh | sh
#     wget -qO- https://raw.githubusercontent.com/sarthakjain08/Physical-ai-workshop-setup/main/install.sh | sh
#
# Any options are passed on to setup.py, e.g.:  sh install.sh --yes
set -eu

REPO_RAW="https://raw.githubusercontent.com/sarthakjain08/Physical-ai-workshop-setup/main"

# 1. Find Python 3.8+
PY=""
for candidate in python3 python; do
    if command -v "$candidate" >/dev/null 2>&1 &&
       "$candidate" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 8) else 1)' 2>/dev/null; then
        PY="$candidate"
        break
    fi
done
if [ -z "$PY" ]; then
    echo "Python 3.8 or newer is required but was not found."
    case "$(uname -s)" in
        Darwin) echo "Install it with:  xcode-select --install   (or from https://www.python.org/downloads/)" ;;
        *)      echo "Install it with your package manager, e.g.:  sudo apt install python3" ;;
    esac
    exit 1
fi

# 2. Use setup.py next to this script, or download it when run through curl | sh
SCRIPT_DIR=""
case "$0" in
    */*) SCRIPT_DIR=$(cd "$(dirname "$0")" && pwd) ;;
    *)   [ -f "./setup.py" ] && SCRIPT_DIR=$(pwd) ;;
esac
if [ -n "$SCRIPT_DIR" ] && [ -f "$SCRIPT_DIR/setup.py" ]; then
    SETUP="$SCRIPT_DIR/setup.py"
else
    TMP=$(mktemp -d)
    trap 'rm -rf "$TMP"' EXIT
    echo "Downloading setup.py ..."
    for attempt in 1 2 3 4; do
        if command -v curl >/dev/null 2>&1; then
            curl -fsSL "$REPO_RAW/setup.py" -o "$TMP/setup.py" && break
        elif command -v wget >/dev/null 2>&1; then
            wget -qO "$TMP/setup.py" "$REPO_RAW/setup.py" && break
        else
            "$PY" -c "import sys, urllib.request; urllib.request.urlretrieve(sys.argv[1], sys.argv[2])" \
                "$REPO_RAW/setup.py" "$TMP/setup.py" && break
        fi
        if [ "$attempt" = 4 ]; then
            echo "Could not download setup.py. Check your internet connection and try again."
            exit 1
        fi
        echo "Download failed, retrying ($attempt/3) ..."
        sleep 2
    done
    SETUP="$TMP/setup.py"
fi

# 3. Run it. When piped through curl | sh, read answers from the terminal, not the pipe.
if [ -t 0 ] || ! (exec </dev/tty) 2>/dev/null; then
    "$PY" "$SETUP" "$@"
else
    "$PY" "$SETUP" "$@" </dev/tty
fi
