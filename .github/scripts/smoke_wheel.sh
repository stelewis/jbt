#!/usr/bin/env bash
set -euo pipefail

if [[ $# != 1 || ! -f $1 || $1 != *.whl ]]; then
    echo 'Expected exactly one release wheel' >&2
    exit 1
fi

work=$(mktemp -d ./.wheel-check.XXXXXXXX)
trap 'rm -r -- "$work"' EXIT
uv venv --python 3.15 "$work/env"
bin="$work/env/bin"
uv export --locked --no-dev --no-emit-project |
    uv pip install --python "$bin/python" --no-deps -r - "$1"
uv pip check --python "$bin/python"

root="$work/record"
"$bin/jbt" init --root "$root"
cat >> "$root/jbt.toml" <<'TOML'

[accounts.checking]
kind = "checking"
opening = { date = 2026-01-01, amount = "100.00" }
TOML
"$bin/jbt" import --root "$root" examples/checking-card/main.ofx \
    --bind 1=checking --bind 2=ignore --no-prompt
"$bin/jbt" build --root "$root"
test -s "$root/out/tables/balances.parquet"
