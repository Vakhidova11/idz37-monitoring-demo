#!/bin/bash
# SSH agent / user's SSH config provides credentials outside the project.
set -euo pipefail
: "${IDZ_SSH_HOST:?set a host alias or user@address for the Debian VM}"
exec ssh -o BatchMode=yes -- "$IDZ_SSH_HOST" "$@"
