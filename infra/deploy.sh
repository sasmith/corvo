#!/usr/bin/env bash
# Deploy (or diff, synth) the stack to a target account from infra/targets.local.json, with the
# target's scoped deploy profile, bootstrap qualifier and toolkit stack.
#
#   infra/deploy.sh corvo                # cdk deploy
#   infra/deploy.sh corvo diff           # any cdk command; extra args pass through
#   infra/deploy.sh comenius deploy --require-approval never
#
# The profile is the target's <slug>-deploy (CORVO_AWS_PROFILE overrides it; an ambient
# AWS_PROFILE is ignored so a work profile can't deploy by accident).
set -euo pipefail
cd "$(dirname "$0")"
eval "$(python3 targets.py env "${1:?usage: infra/deploy.sh TARGET [cdk command] [args]}")"
shift
cmd=${1:-deploy}
[ $# -gt 0 ] && shift
export AWS_PROFILE="${CORVO_AWS_PROFILE:-$DEPLOY_PROFILE}" AWS_REGION="$REGION"
toolkit=()
case $cmd in deploy) toolkit=(--toolkit-stack-name "$TOOLKIT_STACK") ;; esac
# With a site there are two stacks (<Name> and <Name>Cert): act on both unless one is named.
all=(--all)
for a in "$@"; do case $a in "$NAME"*) all=() ;; esac; done
case $cmd in deploy) ;; *) all=() ;; esac
exec npx cdk "$cmd" -c target="$TARGET" ${toolkit[@]+"${toolkit[@]}"} ${all[@]+"${all[@]}"} "$@"
