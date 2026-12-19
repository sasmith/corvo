#!/usr/bin/env bash
# Monthly AWS Budget for a target account, with email alerts and a stop action. Run by a
# human with the target's admin profile (corvo-admin), after the stack is deployed:
#
#   infra/budget.sh corvo 25 [email]       # create, or change the amount
#
# - Alerts to the email (default: the target's alert_email in infra/targets.local.json)
#   at 50%, 80% and 100% of actual
#   spend and at 100% of forecast spend.
# - At 100% of actual spend, the budget action attaches the <Name>BudgetStop deny policy
#   (lambda:InvokeFunction, polly:SynthesizeSpeech, sqs:SendMessage) to every IAM role of
#   the <Name> stack, so no dispatch, no queued runs and no Polly: lessons stop. The
#   page still loads and Listened marks still save (but don't queue runs).
#
# Lifting the stop: see docs/AWS-ACCOUNT.md, "When the budget stops Corvo".
set -euo pipefail
cd "$(dirname "$0")"
eval "$(python3 targets.py env "${1:?usage: infra/budget.sh TARGET AMOUNT_USD [EMAIL]}")"
amount=${2:?monthly limit in USD}
email=${3:-$ALERT_EMAIL}
[ -n "$email" ] || { echo "no EMAIL given and no alert_email for $TARGET in the targets file" >&2; exit 1; }
export AWS_PROFILE="${CORVO_AWS_PROFILE:-$ADMIN_PROFILE}" AWS_REGION="$REGION"
caller=$(aws sts get-caller-identity --query Account --output text)
[ "$caller" = "$ACCOUNT" ] || { echo "AWS_PROFILE=$AWS_PROFILE is $caller, not $ACCOUNT" >&2; exit 1; }

budget="$SLUG-monthly"
stop_policy="${NAME}BudgetStop"
stop_arn="arn:aws:iam::$ACCOUNT:policy/$stop_policy"
actions_role="$SLUG-budget-actions"
RENDERED=$(mktemp -d "${TMPDIR:-/tmp}/$SLUG-budget.XXXXXX")
python3 targets.py render-budget "$TARGET" "$RENDERED" >/dev/null

# The deny policy and the role the budget action uses to attach it.
if ! aws iam get-policy --policy-arn "$stop_arn" >/dev/null 2>&1; then
  aws iam create-policy --policy-name "$stop_policy" \
    --policy-document "file://$RENDERED/budget-stop-policy.json" \
    --description "Attached by the $budget budget action at 100%: stops $NAME lessons" >/dev/null
  echo "created $stop_policy"
fi
if ! aws iam get-role --role-name "$actions_role" >/dev/null 2>&1; then
  aws iam create-role --role-name "$actions_role" \
    --assume-role-policy-document "file://$RENDERED/budget-actions-trust.json" \
    --description "AWS Budgets attaches $stop_policy to the $NAME stack's roles" >/dev/null
  echo "created role $actions_role"
fi
aws iam put-role-policy --role-name "$actions_role" --policy-name attach-stop-policy \
  --policy-document "file://$RENDERED/budget-actions-policy.json"

roles=$(aws cloudformation describe-stack-resources --stack-name "$NAME" \
  --query "StackResources[?ResourceType=='AWS::IAM::Role'].PhysicalResourceId" --output json)
echo "stack roles: $(echo "$roles" | jq -r 'join(", ")')"
[ "$(echo "$roles" | jq length)" -gt 0 ] || { echo "no roles in stack $NAME" >&2; exit 1; }

spec=$(jq -n --arg name "$budget" --arg amount "$amount" '{
  BudgetName: $name, BudgetType: "COST", TimeUnit: "MONTHLY",
  BudgetLimit: {Amount: $amount, Unit: "USD"}}')
if aws budgets describe-budget --account-id "$ACCOUNT" --budget-name "$budget" >/dev/null 2>&1; then
  aws budgets update-budget --account-id "$ACCOUNT" --new-budget "$spec"
  echo "budget $budget now \$$amount/month"
else
  notifications=$(jq -n --arg email "$email" '
    [[50, "ACTUAL"], [80, "ACTUAL"], [100, "ACTUAL"], [100, "FORECASTED"]] | map({
      Notification: {NotificationType: .[1], ComparisonOperator: "GREATER_THAN",
                     Threshold: .[0], ThresholdType: "PERCENTAGE"},
      Subscribers: [{SubscriptionType: "EMAIL", Address: $email}]})')
  aws budgets create-budget --account-id "$ACCOUNT" --budget "$spec" \
    --notifications-with-subscribers "$notifications"
  echo "created budget $budget at \$$amount/month, alerts to $email"
fi

definition=$(jq -n --arg arn "$stop_arn" --argjson roles "$roles" \
  '{IamActionDefinition: {PolicyArn: $arn, Roles: $roles}}')
action_id=$(aws budgets describe-budget-actions-for-budget --account-id "$ACCOUNT" \
  --budget-name "$budget" --query 'Actions[0].ActionId' --output text)
if [ "$action_id" = "None" ] || [ -z "$action_id" ]; then
  # IAM is eventually consistent: give a new role a moment before Budgets checks it.
  sleep 10
  aws budgets create-budget-action --account-id "$ACCOUNT" --budget-name "$budget" \
    --notification-type ACTUAL --action-type APPLY_IAM_POLICY \
    --action-threshold ActionThresholdValue=100,ActionThresholdType=PERCENTAGE \
    --definition "$definition" \
    --execution-role-arn "arn:aws:iam::$ACCOUNT:role/$actions_role" \
    --approval-model AUTOMATIC \
    --subscribers SubscriptionType=EMAIL,Address="$email"
  echo "created the stop action (100% actual, automatic)"
else
  aws budgets update-budget-action --account-id "$ACCOUNT" --budget-name "$budget" \
    --action-id "$action_id" --definition "$definition" >/dev/null
  echo "updated stop action $action_id (roles refreshed)"
fi
