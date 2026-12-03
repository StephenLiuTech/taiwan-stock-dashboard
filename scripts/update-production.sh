#!/bin/sh
set -eu
here=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
exec "${PAMS_TOOL_PYTHON:-python3.12}" "$here/production_update.py" "$@"
