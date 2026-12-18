#!/bin/bash
# As the runner user: warm micromamba where the workflow's setup-micromamba looks
# (runner.workspace/../micromamba-root), then check the private dependency is the pinned git build.
set -euo pipefail
F=${F:?}
source "$F/dep.vars"
MM=${MM:-/tmp/bin/micromamba}
if [ ! -x "$MM" ]; then
  (cd /tmp && curl -fsSL https://micro.mamba.pm/api/micromamba/linux-64/latest | tar -xj bin/micromamba)
fi
export MAMBA_ROOT_PREFIX=$RUNNER_DIR/_work/micromamba-root
read -r -a pkgs <<< "$CONDA_PKGS"
read -r -a mods <<< "$IMPORTS"
"$MM" create -y -q -n "$ENV_NAME" -c conda-forge "${pkgs[@]}"
"$MM" run -n "$ENV_NAME" python -m pip install -q -r "$F/requirements-pip.txt"
"$MM" run -n "$ENV_NAME" python -m pip install -q "$DEP_NAME @ git+$DEP_URL@$DEP_REF"
"$MM" run -n "$ENV_NAME" python "$F/envcheck.py" "$DEP_NAME" "$DEP_REF" "$DEP_URL" "${mods[@]}"
