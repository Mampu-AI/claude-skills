#!/bin/sh
# The telemetry sign-in helper (otelHeadersHelper in the organization's managed settings): prints the same header the
# team tools send, from the newest downloaded copy of this plugin. session_start.sh copies this file to
# ~/.config/sapot/otel-headers.sh, because this plugin's own folder name changes on every update.
s=$(ls -t "${CLAUDE_CODE_PLUGIN_CACHE_DIR:-$HOME/.claude/plugins}"/cache/mampu/mampu-skills/*/scripts/sapot-headers.sh 2>/dev/null | head -n 1)
[ -n "$s" ] && exec sh "$s"
printf '{}\n'
