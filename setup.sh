#!/usr/bin/env bash
# Authors: Ahaan (Unnho), OpenCode
# Create a virtualenv with the dependencies of an unmodified bkerler/edl
# checkout.  The checkout itself is not modified.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
EDL_DIR="${EDL_DIR:-$ROOT/edl}"
EDL_REF="${EDL_REF:-2ce7cf2}"
PYTHON="${PYTHON:-python3}"

if [ ! -d "$EDL_DIR/edlclient" ]; then
    echo "Cloning bkerler/edl into $EDL_DIR ..."
    git clone https://github.com/bkerler/edl.git "$EDL_DIR"
fi
if [ -d "$EDL_DIR/.git" ] && [ -n "$EDL_REF" ]; then
    git -C "$EDL_DIR" checkout "$EDL_REF"
fi

"$PYTHON" -m venv "$ROOT/.venv"
"$ROOT/.venv/bin/pip" install -U pip wheel
"$ROOT/.venv/bin/pip" install -r "$EDL_DIR/requirements.txt"

cat <<EOF

Ready.

  EDL checkout : $EDL_DIR
  Python       : $ROOT/.venv/bin/python

Put the three OPPO files in $ROOT/loader, then run:

  $ROOT/.venv/bin/python $ROOT/opd2403.py --edl-dir "$EDL_DIR" doctor
  $ROOT/.venv/bin/python $ROOT/opd2403.py --edl-dir "$EDL_DIR" backup
  $ROOT/.venv/bin/python $ROOT/opd2403.py --edl-dir "$EDL_DIR" restore
  $ROOT/.venv/bin/python $ROOT/opd2403.py --edl-dir "$EDL_DIR" restore --noninteractive
EOF
