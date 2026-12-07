#!/usr/bin/env bash
# Authors: Ahaan (Unnho), OpenCode
# Create a virtualenv with the dependencies of an unmodified bkerler/edl
# checkout.  The checkout itself is not modified.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
EDL_DIR="${EDL_DIR:-$ROOT/edl}"
EDL_REF="${EDL_REF:-2ce7cf2}"
OS="$(uname -s)"

say() { printf '%s\n' "$*"; }
warn() { printf 'WARNING: %s\n' "$*" >&2; }
have() { command -v "$1" >/dev/null 2>&1; }

# --- prerequisites ---------------------------------------------------------

if ! have git; then
    say "git is required but was not found."
    case "$OS" in
        Darwin) say "  Install it with: brew install git" ;;
        *)      say "  Install it with your package manager, e.g. apt install git" ;;
    esac
    exit 1
fi

if [ -n "${PYTHON:-}" ]; then
    PY="$PYTHON"
else
    PY=""
    for candidate in python3.12 python3.11 python3.10 python3; do
        if have "$candidate"; then
            PY="$candidate"
            break
        fi
    done
fi
if [ -z "$PY" ]; then
    say "python3 was not found. Install Python 3.10 or newer."
    case "$OS" in
        Darwin) say "  brew install python@3.12" ;;
        *)      say "  apt install python3 python3-venv  (or the equivalent)" ;;
    esac
    exit 1
fi
if ! "$PY" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)'; then
    say "$PY is too old; Python 3.10 or newer is required."
    say "  macOS: brew install python@3.12"
    say "  Linux: install python3.10+ and python3-venv"
    exit 1
fi

LIBUSB_MISSING=0
if [ "$OS" = "Darwin" ]; then
    if have brew; then
        if ! brew list --versions libusb >/dev/null 2>&1; then
            LIBUSB_MISSING=1
        fi
    else
        LIBUSB_MISSING=1
    fi
    if [ "$LIBUSB_MISSING" = "1" ]; then
        warn "libusb is not installed. USB/EDL will not work until you run:"
        say "  brew install libusb"
        say "(If Homebrew is missing, install it from https://brew.sh first.)"
    fi
fi

# --- EDL checkout ----------------------------------------------------------

if [ ! -d "$EDL_DIR/edlclient" ]; then
    say "Cloning bkerler/edl into $EDL_DIR ..."
    git clone https://github.com/bkerler/edl.git "$EDL_DIR"
fi
if [ -d "$EDL_DIR/.git" ] && [ -n "$EDL_REF" ]; then
    say "Checking out EDL $EDL_REF ..."
    git -C "$EDL_DIR" checkout "$EDL_REF"
fi
# Upstream needs its submodules on a fresh clone; older checkouts may not have
# them at all, so a failure here is only a warning.
if [ -d "$EDL_DIR/.git" ]; then
    git -C "$EDL_DIR" submodule update --init --recursive >/dev/null 2>&1 \
        || warn "could not update the EDL submodules; continuing."
fi

# --- virtualenv ------------------------------------------------------------

if [ -d "$ROOT/.venv" ] && [ ! -x "$ROOT/.venv/bin/python" ]; then
    warn "removing the incomplete virtualenv at $ROOT/.venv"
    rm -rf "$ROOT/.venv"
fi
"$PY" -m venv "$ROOT/.venv"
"$ROOT/.venv/bin/pip" install -U pip wheel

REQ_FILE="$EDL_DIR/requirements.txt"
if [ "$OS" = "Darwin" ] && [ "$(uname -m)" = "arm64" ]; then
    # keystone-engine only publishes an x86_64 macOS wheel and its source build
    # is unreliable on Apple Silicon.  Upstream treats it as optional and the
    # backup/restore paths never import it, so install everything else.
    FILTERED="$ROOT/.venv/requirements-edl.txt"
    grep -viE '^[[:space:]]*keystone-engine([<>=!~ ]|$)' "$REQ_FILE" > "$FILTERED"
    if [ -s "$FILTERED" ]; then
        REQ_FILE="$FILTERED"
        say "Note: skipping keystone-engine on Apple Silicon (optional, no"
        say "arm64 wheel). The backup and restore paths do not use it."
    fi
fi

if ! "$ROOT/.venv/bin/pip" install -r "$REQ_FILE"; then
    warn "dependency installation failed."
    say "If a package has no wheel for this Python, retry with Python 3.11 or"
    say "3.12 (macOS: PYTHON=python3.12 ./setup.sh)."
    exit 1
fi

VENV_PY="$ROOT/.venv/bin/python"

cat <<EOF

Ready.

  Platform     : $OS $(uname -m)
  EDL checkout : $EDL_DIR
  Python       : $VENV_PY
  Python level : $("$VENV_PY" -c 'import sys; print("%d.%d.%d" % sys.version_info[:3])')

Put the three OPPO files in $ROOT/loader, then run:

  $VENV_PY $ROOT/opd2403.py --edl-dir "$EDL_DIR" doctor
  $VENV_PY $ROOT/opd2403.py --edl-dir "$EDL_DIR" backup
  $VENV_PY $ROOT/opd2403.py --edl-dir "$EDL_DIR" restore
  $VENV_PY $ROOT/opd2403.py --edl-dir "$EDL_DIR" restore --noninteractive
EOF

if [ "$OS" = "Darwin" ]; then
    cat <<EOF

macOS notes:
  - Install libusb if you have not already: brew install libusb
  - Use a data cable, not a charge-only cable.
  - If macOS quarantined a downloaded ZIP, remove the flag once with:
      xattr -dr com.apple.quarantine "$ROOT"
  - No udev rules are required on macOS.
EOF
elif [ "$OS" = "Linux" ]; then
    cat <<EOF

Linux notes:
  - If the tablet is not detected, install the Qualcomm udev rule from
    $EDL_DIR/Drivers/51-edl.rules and reconnect the cable.
EOF
fi

if [ "$LIBUSB_MISSING" = "1" ]; then
    say ""
    say "Remember: brew install libusb"
fi
