#!/usr/bin/env bash
# One-time setup, run by a human with the MFA admin role. Creates the policies and the
# comenius-deployer role, attaches the operator policy to user alex, and bootstraps CDK with
# the "comenius" qualifier so CloudFormation runs under ComeniusCfnExecution instead of
# AdministratorAccess. After this, regular deploys need only `--profile comenius-deploy`.
#
#   AWS_PROFILE=old-admin infra/iam/setup.sh
set -euo pipefail
cd "$(dirname "$0")"
ACCOUNT=111111111111
REGION=us-east-2
ARN=arn:aws:iam::$ACCOUNT:policy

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

upsert_policy ComeniusBoundary boundary-policy.json "Max permissions for roles the Comenius stack creates"
upsert_policy ComeniusCfnExecution cfn-execution-policy.json "CloudFormation execution policy for the Comenius CDK stack"
upsert_policy ComeniusDeploy deployer-policy.json "Deploy the Comenius stack through the comenius CDK bootstrap roles"
upsert_policy ComeniusOperator operator-policy.json "Day-to-day Comenius use: course data, API keys, trigger runs"

if ! aws iam get-role --role-name comenius-deployer >/dev/null 2>&1; then
  aws iam create-role --role-name comenius-deployer --max-session-duration 3600 \
    --assume-role-policy-document file://deployer-trust.json \
    --description "Regular deploys of the Comenius stack" >/dev/null
  echo "created role comenius-deployer"
else
  aws iam update-assume-role-policy --role-name comenius-deployer --policy-document file://deployer-trust.json
fi
aws iam attach-role-policy --role-name comenius-deployer --policy-arn "$ARN/ComeniusDeploy"
aws iam attach-user-policy --user-name alex --policy-arn "$ARN/ComeniusOperator"

cd .. && npm install --silent
# CDK can't do the MFA prompt for a role profile ("no credentials have been configured"), so
# hand it the session the AWS CLI already made (cached after the MFA prompt above).
eval "$(aws configure export-credentials --format env)"
unset AWS_PROFILE
npx cdk bootstrap "aws://$ACCOUNT/$REGION" \
  --qualifier comenius --toolkit-stack-name CDKToolkit-comenius \
  --cloudformation-execution-policies "$ARN/ComeniusCfnExecution"

aws configure set role_arn "arn:aws:iam::$ACCOUNT:role/comenius-deployer" --profile comenius-deploy
aws configure set source_profile old-account --profile comenius-deploy
aws configure set region "$REGION" --profile comenius-deploy
echo "Done. Deploy with: cd infra && AWS_PROFILE=comenius-deploy npx cdk deploy"
