#!/intentionally-missing/env bash
# Run via bash. Direct execution must fail, as it does on systems without /usr/bin/env.
set -eu
[[ $# == 1 && $1 == --json ]]
printf '%s\n' '{"codex":{"windows":[{"bucket":"codex","used_pct":23}]}}'
