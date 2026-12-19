#!/usr/bin/env bash
# One-time setup of a target account (infra/targets.local.json), run by a human with that
# account's admin profile (old-admin with MFA, or corvo-admin through SSO). Renders the
# IAM policies from iam/templates for the target, creates or updates them, creates the
# <slug>-deployer role (and, when the target has no operator IAM user, a <slug>-operator
# role), and bootstraps CDK with the target's qualifier so CloudFormation runs under
# <Name>CfnExecution instead of AdministratorAccess. Then it writes the AWS CLI profiles
# <slug>-deploy (and <slug>-operator). After this, deploys need only infra/deploy.sh.
#
#   infra/iam/setup.sh corvo        # as corvo-admin: `aws sso login --profile corvo-admin` first
#
# The target is required, and it asks before changing anything (CORVO_YES=1 skips that).
#
# CORVO_AWS_PROFILE overrides the target's admin profile (an ambient AWS_PROFILE is ignored).
set -euo pipefail
cd "$(dirname "$0")"
# The target is required: with a default, a bare `setup.sh` once re-created a retired
# target's IAM and CDK bootstrap in the wrong account.
TARGET_ARG=${1:?usage: infra/iam/setup.sh TARGET  (e.g. corvo)}
targets_env=$(python3 ../targets.py env "$TARGET_ARG")
eval "$targets_env"
export AWS_PROFILE="${CORVO_AWS_PROFILE:-$ADMIN_PROFILE}" AWS_REGION="$REGION"
ARN=arn:aws:iam::$ACCOUNT:policy

caller=$(aws sts get-caller-identity --query Account --output text)
if [ "$caller" != "$ACCOUNT" ]; then
  echo "AWS_PROFILE=$AWS_PROFILE is account $caller, not $TARGET's $ACCOUNT" >&2
  exit 1
fi

echo "About to create/update IAM policies and roles named ${NAME}* / $DEPLOYER_ROLE and"
echo "CDK-bootstrap $TOOLKIT_STACK in account $ACCOUNT ($REGION${EDGE_REGION:+, $EDGE_REGION}),"
echo "target '$TARGET', as profile $AWS_PROFILE."
if [ "${CORVO_YES:-}" != 1 ]; then
  read -r -p "Continue? [y/N] " answer
  case "$answer" in y | Y | yes) ;; *) echo "Nothing changed." >&2; exit 1 ;; esac
fi

RENDERED=$(mktemp -d "${TMPDIR:-/tmp}/$SLUG-iam.XXXXXX")
python3 ../targets.py render-iam "$TARGET" "$RENDERED" >/dev/null
echo "policies for $TARGET rendered in $RENDERED"

upsert_policy() {  # name file description
  if aws iam get-policy --policy-arn "$ARN/$1" >/dev/null 2>&1; then
    # Keep at most 5 versions: drop the oldest non-default one first.
    old=$(aws iam list-policy-versions --policy-arn "$ARN/$1" \
      --query 'Versions[?IsDefaultVersion==`false`]|sort_by(@,&CreateDate)[0].VersionId' --output text)
    [ "$old" != "None" ] && [ "$(aws iam list-policy-versions --policy-arn "$ARN/$1" --query 'length(Versions)')" -ge 5 ] \
      && aws iam delete-policy-version --policy-arn "$ARN/$1" --version-id "$old"
    aws iam create-policy-version --policy-arn "$ARN/$1" --policy-document "file://$2" --set-as-default >/dev/null
    echo "updated $1"
  else
    aws iam create-policy --policy-name "$1" --policy-document "file://$2" --description "$3" >/dev/null
    echo "created $1"
  fi
}

upsert_role() {  # name description policy
  if ! aws iam get-role --role-name "$1" >/dev/null 2>&1; then
    aws iam create-role --role-name "$1" --max-session-duration 3600 \
      --assume-role-policy-document "file://$RENDERED/deployer-trust.json" \
      --description "$2" >/dev/null
    echo "created role $1"
  else
    aws iam update-assume-role-policy --role-name "$1" --policy-document "file://$RENDERED/deployer-trust.json"
  fi
  aws iam attach-role-policy --role-name "$1" --policy-arn "$ARN/$3"
}

upsert_policy "${NAME}Boundary" "$RENDERED/boundary-policy.json" "Max permissions for roles the $NAME stack creates"
upsert_policy "${NAME}CfnExecution" "$RENDERED/cfn-execution-policy.json" "CloudFormation execution policy for the $NAME CDK stack"
EXEC_POLICIES="$ARN/${NAME}CfnExecution"
if [ -n "$DOMAIN" ]; then  # the public site (docs/DOMAIN.md); one policy can't hold it all
  upsert_policy "${NAME}CfnExecutionSite" "$RENDERED/cfn-execution-site-policy.json" \
    "CloudFormation execution policy for the $NAME site: CloudFront, ACM, Route 53, SES"
  EXEC_POLICIES="$EXEC_POLICIES,$ARN/${NAME}CfnExecutionSite"
fi
upsert_policy "${NAME}Deploy" "$RENDERED/deployer-policy.json" "Deploy the $NAME stack through the $QUALIFIER CDK bootstrap roles"
upsert_policy "${NAME}Operator" "$RENDERED/operator-policy.json" "Day-to-day $NAME use: course data, API keys, trigger runs"

upsert_role "$DEPLOYER_ROLE" "Regular deploys of the $NAME stack" "${NAME}Deploy"
if [ -n "$OPERATOR_USER" ]; then
  aws iam attach-user-policy --user-name "$OPERATOR_USER" --policy-arn "$ARN/${NAME}Operator"
else
  upsert_role "$OPERATOR_ROLE" "Day-to-day $NAME use: the corvo CLI against S3 storage" "${NAME}Operator"
fi

cd .. && npm install --silent
# CDK can't do the MFA prompt for a role profile ("no credentials have been configured"), so
# hand it the session the AWS CLI already made (cached after the MFA or SSO login above).
admin_profile=$AWS_PROFILE
eval "$(aws configure export-credentials --format env)"
unset AWS_PROFILE
npx cdk bootstrap "aws://$ACCOUNT/$REGION" \
  --qualifier "$QUALIFIER" --toolkit-stack-name "$TOOLKIT_STACK" \
  --cloudformation-execution-policies "$EXEC_POLICIES"
if [ -n "$EDGE_REGION" ]; then  # the site's certificate stack deploys to us-east-1
  npx cdk bootstrap "aws://$ACCOUNT/$EDGE_REGION" \
    --qualifier "$QUALIFIER" --toolkit-stack-name "$TOOLKIT_STACK" \
    --cloudformation-execution-policies "$EXEC_POLICIES"
fi
unset AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY AWS_SESSION_TOKEN AWS_CREDENTIAL_EXPIRATION

set_profile() {  # profile role
  aws configure set role_arn "arn:aws:iam::$ACCOUNT:role/$2" --profile "$1"
  aws configure set source_profile "$SOURCE_PROFILE" --profile "$1"
  aws configure set region "$REGION" --profile "$1"
}
set_profile "$DEPLOY_PROFILE" "$DEPLOYER_ROLE"
[ -n "$OPERATOR_ROLE" ] && set_profile "$OPERATOR_PROFILE" "$OPERATOR_ROLE"
echo "Done (as $admin_profile). Deploy with: infra/deploy.sh $TARGET"
