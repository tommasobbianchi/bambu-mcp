#!/bin/sh
# OrcaSlicer CLI wrapper used by bambu_mcp for slicing (override with BAMBU_ORCA_BIN).
export LC_ALL=C
APP="${BAMBU_ORCA_APP:-$HOME/orcacad-repro/app}"
exec "$APP/libexec/orca-slicer-env" "$APP/bin/orca-slicer" "$@"
