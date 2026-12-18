#!/bin/bash
# Builds the --files directory for `spotxpand bake --setup examples/private-dep-ci/setup.sh`:
#   requirements-pip.txt   the app's pip requirements at REF
#   dep.git/               a bare mirror of the private dependency, holding the pinned commit
#   dep.vars                names, URL and pin for setup.sh / env.sh
#   env.sh, envcheck.py    copied from here
# Usage: DEP_URL=https://github.com/OWNER/privlib.git stage.sh APP_CHECKOUT DEP_CHECKOUT OUT_DIR [REF]
set -euo pipefail
app=${1:?usage: stage.sh APP_CHECKOUT DEP_CHECKOUT OUT_DIR [REF]}
dep=${2:?}; out=${3:?}; ref=${4:-origin/main}
: "${DEP_URL:?set DEP_URL to the private dependency's git URL, as the app's Makefile installs it}"
here=$(cd "$(dirname "$0")" && pwd)
pin=$(git -C "$app" show "$ref:Makefile" | sed -nE 's/^PRIVLIB_REF[[:space:]]*[:?]?=[[:space:]]*([^[:space:]]+).*/\1/p')
[ -n "$pin" ] || { echo "no PRIVLIB_REF in $app's Makefile at $ref" >&2; exit 1; }
rm -rf "$out" && mkdir -p "$out"
git -C "$app" show "$ref:requirements-pip.txt" > "$out/requirements-pip.txt"
git clone -q --bare --no-local "$dep" "$out/dep.git"
git -C "$out/dep.git" cat-file -e "$pin^{commit}" || { echo "pin $pin is not in $dep: pull it there first" >&2; exit 1; }
{
  printf 'ENV_NAME=%q\n' myapp
  printf 'CONDA_PKGS=%q\n' "python=3.11 cadquery libgl libegl libglu"
  printf 'DEP_NAME=%q\n' privlib
  printf 'DEP_URL=%q\n' "$DEP_URL"
  printf 'DEP_REF=%q\n' "$pin"
  printf 'IMPORTS=%q\n' "cadquery privlib"
} > "$out/dep.vars"
cp "$here/env.sh" "$here/envcheck.py" "$out/"
echo "staged $out (pin $pin)"
