#!/bin/sh
# Keep automatic Gateway config migrations out of Workload's phase configuration.
set -eu
dir=$(mktemp -d /run/mbp-openclaw/config.XXXXXXXX)
cp "$OPENCLAW_CONFIG_PATH" "$dir/openclaw.json"
export OPENCLAW_CONFIG_PATH="$dir/openclaw.json"
exec "$@"
