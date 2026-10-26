#!/usr/bin/env bash
# Turn a target's daily EventBridge schedule off (or back on) without a deploy. Needs
# scheduler:UpdateSchedule, so it runs with the target's admin profile.
#
#   infra/pause-schedule.sh comenius            # DISABLED
#   infra/pause-schedule.sh comenius --resume   # ENABLED
#
# A later `cdk deploy` of that stack sets the schedule back to the template's state
# (enabled), so pause the old stack only once nothing will deploy to it again.
set -euo pipefail
cd "$(dirname "$0")"
eval "$(python3 targets.py env "${1:?usage: infra/pause-schedule.sh TARGET [--resume]}")"
state=DISABLED
[ "${2:-}" = "--resume" ] && state=ENABLED
export AWS_PROFILE="${CORVO_AWS_PROFILE:-$ADMIN_PROFILE}" AWS_REGION="$REGION"
caller=$(aws sts get-caller-identity --query Account --output text)
[ "$caller" = "$ACCOUNT" ] || { echo "AWS_PROFILE=$AWS_PROFILE is $caller, not $ACCOUNT" >&2; exit 1; }

name=$(aws scheduler list-schedules --name-prefix "$NAME-Daily" --query 'Schedules[0].Name' --output text)
[ "$name" != "None" ] || { echo "no $NAME-Daily* schedule in $ACCOUNT" >&2; exit 1; }
spec=$(aws scheduler get-schedule --name "$name" | jq --arg state "$state" '
  {Name, GroupName, ScheduleExpression, ScheduleExpressionTimezone, FlexibleTimeWindow,
   Target, Description, State: $state} | with_entries(select(.value != null))')
aws scheduler update-schedule --cli-input-json "$spec" >/dev/null
aws scheduler get-schedule --name "$name" --query '[Name, State]' --output text
