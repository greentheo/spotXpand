#!/bin/bash
# Prints the image version MyApp's CI needs: the dependency pins in the app's Makefile on origin/main,
# e.g. PRIVLIB_REF=c1793e8e,UNFOLD_REF=8fc66c94. Usage: version.sh APP_CHECKOUT [REF]
set -euo pipefail
app=${1:?usage: version.sh APP_CHECKOUT [REF]}
ref=${2:-origin/main}
git -C "$app" show "$ref:Makefile" \
  | sed -nE 's/^(PRIVLIB_REF|UNFOLD_REF)[[:space:]]*[:?]?=[[:space:]]*([^[:space:]]+).*/\1=\2/p' \
  | sort | paste -sd, -
