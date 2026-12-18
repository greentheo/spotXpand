#!/bin/bash
# spotxpand bake --setup for MyApp's CI: runs as root on the builder after the Actions runner is installed.
# The private dependency goes in as a local git mirror (url.insteadOf), so jobs need no credential for it.
set -euo pipefail
F=${SPOTXPAND_FILES:?}
source "$F/dep.vars"
export DEBIAN_FRONTEND=noninteractive
apt-get install -y -q build-essential libgl1 libegl1 libglu1-mesa
mkdir -p /opt/mirrors
cp -a "$F/dep.git" "/opt/mirrors/$DEP_NAME.git"
git config --system url."file:///opt/mirrors/$DEP_NAME.git".insteadOf "$DEP_URL"
chown -R "$RUNNER_USER:$RUNNER_USER" /opt/mirrors
mkdir -p "$RUNNER_DIR/_work"
chown -R "$RUNNER_USER:$RUNNER_USER" "$RUNNER_DIR/_work"
# the conda env as the runner user, from its own file: an inline bash -c '...' once split the quoted
# "privlib @ git+URL@REF" spec and pip installed an unrelated "privlib" from PyPI
sudo -u "$RUNNER_USER" -H env F="$F" RUNNER_DIR="$RUNNER_DIR" bash -euo pipefail "$F/env.sh"
