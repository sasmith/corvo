#!/usr/bin/env bash
# Let a target's worker publish to feeds in another account's bucket (a feed people
# already subscribe to, from the target's extra_feeds): adds or replaces one statement
# in each such bucket's policy, keeping the rest. Run by the human who owns that
# bucket's account, after reading the printed policy.
#
#   infra/iam/feed-access.sh corvo            # show the merged policy, ask, then put it
#   infra/iam/feed-access.sh corvo --remove   # take the statement out again
#
# BUCKET_PROFILE is the bucket owner's admin profile (default: the admin_profile of the
# targets file's default target, the old account). The bucket
# must have ObjectOwnership=BucketOwnerEnforced, so objects the other account writes
# belong to the bucket owner and its public-read statement covers them.
set -euo pipefail
cd "$(dirname "$0")"
target=${1:?usage: infra/iam/feed-access.sh TARGET [--remove]}
remove=${2:-}
export AWS_PROFILE="${BUCKET_PROFILE:-$(python3 ../targets.py env | sed -n 's/^ADMIN_PROFILE=//p')}"
statements=$(python3 ../targets.py feed-statement "$target")

for bucket in $(echo "$statements" | jq -r 'keys[]'); do
  stmt=$(echo "$statements" | jq --arg b "$bucket" '.[$b]')
  sid=$(echo "$stmt" | jq -r .Sid)
  owner=$(aws s3api get-bucket-ownership-controls --bucket "$bucket" \
    --query 'OwnershipControls.Rules[0].ObjectOwnership' --output text)
  if [ "$owner" != "BucketOwnerEnforced" ]; then
    echo "$bucket: ObjectOwnership is $owner, not BucketOwnerEnforced; stopping" >&2
    exit 1
  fi
  current=$(aws s3api get-bucket-policy --bucket "$bucket" --query Policy --output text 2>/dev/null \
    || echo '{"Version":"2012-10-17","Statement":[]}')
  if [ "$remove" = "--remove" ]; then
    merged=$(echo "$current" | jq --arg sid "$sid" '.Statement |= map(select(.Sid != $sid))')
  else
    merged=$(echo "$current" | jq --arg sid "$sid" --argjson s "$stmt" \
      '.Statement |= (map(select(.Sid != $sid)) + [$s])')
  fi
  echo "== $bucket: new policy"
  echo "$merged" | jq .
  read -r -p "Put this policy on $bucket? [y/N] " ok
  [ "$ok" = "y" ] || { echo "skipped $bucket"; continue; }
  aws s3api put-bucket-policy --bucket "$bucket" --policy "$(echo "$merged" | jq -c .)"
  echo "updated $bucket"
done
