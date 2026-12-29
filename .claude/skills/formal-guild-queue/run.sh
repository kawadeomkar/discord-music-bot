#!/usr/bin/env bash
# Check the bot's queue and playback code in the checkout you are standing in.
# Options go to check.py; `run.sh --help` lists them.
set -euo pipefail

here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
root=$(git rev-parse --show-toplevel)
if [[ ! -f $root/src/guild_queue.py ]]; then
    echo "Run this from a checkout of discord-music-bot, not $root." >&2
    exit 2
fi

# A worktree without its own venv uses the main checkout's.
main=$(dirname "$(git rev-parse --path-format=absolute --git-common-dir)")
for python in "$root/.venv/bin/python" "$main/.venv/bin/python"; do
    [[ -x $python ]] && break
done
if [[ ! -x $python ]]; then
    echo "No Python environment. Run 'just install' in $root first." >&2
    exit 2
fi

# The venv also installs `src` from its own checkout; PYTHONPATH puts this one first.
PYTHONPATH=$root PYTHONDONTWRITEBYTECODE=1 exec "$python" "$here/check.py" "$@"
