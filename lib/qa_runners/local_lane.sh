#!/bin/sh
set -eu
if ! command -v claude >/dev/null 2>&1; then
  npm install -g --prefix "$HOME/.npm-global" --no-fund --no-audit @anthropic-ai/claude-code >&2
  PATH="$HOME/.npm-global/bin:$PATH"
  export PATH
fi
set -- -p --dangerously-skip-permissions
if [ -n "${QA_MODEL:-}" ]; then set -- "$@" --model "$QA_MODEL"; fi
if [ "${QA_STREAM_JSON:-}" = 1 ]; then set -- "$@" --output-format stream-json --verbose; fi
exec claude "$@" < "$QA_BRIEF_PATH"
