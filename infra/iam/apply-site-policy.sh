#!/usr/bin/env bash
# Apply the rendered CorvoCfnExecutionSite policy as a new default version, after
# Access Analyzer validation, then simulate the CFN execution roles against it.
# Run by Alex with an admin profile:  infra/iam/apply-site-policy.sh [TARGET]
# Output is also written to $LOG so the agent can read the result.
set -euo pipefail
TARGET=${1:-corvo}
cd "$(dirname "$0")/.."
eval "$(python3 targets.py env "$TARGET")"
export AWS_PROFILE="${CORVO_AWS_PROFILE:-$ADMIN_PROFILE}"
LOG=${LOG:-$HOME/.hermes/cache/scratch/apply-site-policy.log}
mkdir -p "$(dirname "$LOG")"
exec > >(tee "$LOG") 2>&1

D=$(mktemp -d)
python3 targets.py render-iam "$TARGET" "$D" >/dev/null
DOC="$D/cfn-execution-site-policy.json"
POLICY="arn:aws:iam::$ACCOUNT:policy/${NAME}CfnExecutionSite"
CALLER=$(aws sts get-caller-identity --query '[Account,Arn]' --output text)
echo "$CALLER"
if [ "${CALLER%%[[:space:]]*}" != "$ACCOUNT" ]; then
  echo "Stopping: profile $AWS_PROFILE is account ${CALLER%%[[:space:]]*}, not $TARGET ($ACCOUNT)." >&2
  exit 1
fi

echo "== Access Analyzer"
findings=$(aws accessanalyzer validate-policy --region "$REGION" --policy-type IDENTITY_POLICY \
  --policy-document "file://$DOC" \
  --query 'findings[].[findingType,issueCode,findingDetails]' --output text)
echo "${findings:-no findings}"
if grep -qE '^(ERROR|SECURITY_WARNING)' <<<"$findings"; then
  echo "Stopping: fix the errors above before applying." && exit 1
fi

echo "== Policy versions before"
aws iam list-policy-versions --policy-arn "$POLICY" \
  --query 'Versions[].[VersionId,IsDefaultVersion,CreateDate]' --output text
oldest=$(aws iam list-policy-versions --policy-arn "$POLICY" \
  --query 'Versions[?!IsDefaultVersion].VersionId' --output text | wc -w)
if [ "$oldest" -ge 4 ]; then  # IAM keeps at most 5 versions
  v=$(aws iam list-policy-versions --policy-arn "$POLICY" \
    --query 'sort_by(Versions[?!IsDefaultVersion],&CreateDate)[0].VersionId' --output text)
  echo "Deleting the oldest non-default version $v" && aws iam delete-policy-version --policy-arn "$POLICY" --version-id "$v"
fi
aws iam create-policy-version --policy-arn "$POLICY" --policy-document "file://$DOC" \
  --set-as-default --query 'PolicyVersion.[VersionId,IsDefaultVersion]' --output text

echo "== Simulation"
ROLE="arn:aws:iam::$ACCOUNT:role/cdk-$QUALIFIER-cfn-exec-role-$ACCOUNT-$REGION"
sim() {  # resource, then actions
  local res=$1; shift
  aws iam simulate-principal-policy --policy-source-arn "$ROLE" --action-names "$@" \
    --resource-arns "$res" --query 'EvaluationResults[].[EvalActionName,EvalDecision]' --output text
}
ZONE=$(python3 -c "import targets; print(targets.load('$TARGET').zone_id)")
sim "arn:aws:cloudfront::$ACCOUNT:function/$NAME-WwwRedirect" \
  cloudfront:CreateFunction cloudfront:DescribeFunction cloudfront:PublishFunction \
  cloudfront:ListTagsForResource cloudfront:TagResource cloudfront:UntagResource cloudfront:DeleteFunction
sim "arn:aws:cloudfront::$ACCOUNT:distribution/EXAMPLE" \
  cloudfront:CreateDistribution cloudfront:TagResource cloudfront:GetDistribution cloudfront:UpdateDistribution \
  cloudfront:ListTagsForResource cloudfront:DeleteDistribution
sim "arn:aws:cloudfront::$ACCOUNT:origin-access-control/EXAMPLE" \
  cloudfront:CreateOriginAccessControl cloudfront:GetOriginAccessControl cloudfront:DeleteOriginAccessControl
sim "arn:aws:cloudfront::$ACCOUNT:cache-policy/EXAMPLE" \
  cloudfront:CreateCachePolicy cloudfront:GetCachePolicy cloudfront:DeleteCachePolicy
sim "arn:aws:acm:us-east-1:$ACCOUNT:certificate/EXAMPLE" \
  acm:DescribeCertificate acm:DeleteCertificate acm:AddTagsToCertificate acm:RemoveTagsFromCertificate
sim "arn:aws:route53:::hostedzone/$ZONE" route53:GetHostedZone route53:ListResourceRecordSets
aws iam simulate-principal-policy --policy-source-arn "$ROLE" \
  --action-names route53:ChangeResourceRecordSets --resource-arns "arn:aws:route53:::hostedzone/$ZONE" \
  --context-entries "ContextKeyName=route53:ChangeResourceRecordSetsNormalizedRecordNames,ContextKeyValues=$DOMAIN,www.$DOMAIN,ContextKeyType=stringList" \
  --query 'EvaluationResults[].[EvalActionName,EvalDecision]' --output text
aws iam simulate-principal-policy --policy-source-arn "$ROLE" \
  --action-names acm:RequestCertificate --resource-arns '*' \
  --context-entries "ContextKeyName=aws:RequestedRegion,ContextKeyValues=us-east-1,ContextKeyType=string" \
    "ContextKeyName=acm:DomainNames,ContextKeyValues=$DOMAIN,www.$DOMAIN,ContextKeyType=stringList" \
  --query 'EvaluationResults[].[EvalActionName,EvalDecision]' --output text
sim "arn:aws:route53:::change/EXAMPLE" route53:GetChange
sim "arn:aws:ses:$REGION:$ACCOUNT:identity/$DOMAIN" \
  ses:CreateEmailIdentity ses:PutEmailIdentityDkimAttributes ses:PutEmailIdentityMailFromAttributes ses:DeleteEmailIdentity
sim "arn:aws:ses:$REGION:$ACCOUNT:configuration-set/$NAME-Mail" \
  ses:CreateConfigurationSet ses:CreateConfigurationSetEventDestination ses:DeleteConfigurationSet
sim "arn:aws:sns:$REGION:$ACCOUNT:$NAME-MailEvents" sns:CreateTopic sns:Subscribe sns:SetTopicAttributes sns:DeleteTopic
sim "arn:aws:s3:::$DATA_BUCKET" s3:PutBucketPolicy s3:GetBucketPolicy s3:DeleteBucketPolicy
sim "arn:aws:lambda:$REGION:$ACCOUNT:function:$NAME-Web" lambda:AddPermission lambda:RemovePermission
echo "-- expected implicitDeny below (another zone, another SES identity)"
sim "arn:aws:route53:::hostedzone/ZOTHERZONE" route53:GetHostedZone route53:ChangeResourceRecordSets
sim "arn:aws:ses:$REGION:$ACCOUNT:identity/someone-else.example" ses:CreateEmailIdentity
echo "== Done. Log: $LOG"
