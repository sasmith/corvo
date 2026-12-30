#!/usr/bin/env bash
# What a deploy would change since the last one that went live, as Markdown for the run's
# page, so the approval has something to look at (.github/workflows/deploy.yml).
set -euo pipefail
api="repos/$GITHUB_REPOSITORY/deployments"
live=""
while read -r id sha; do
  [ -n "$id" ] || continue
  # A later deploy turns an earlier one's status to inactive, so any past success counts.
  states=$(gh api "$api/$id/statuses" --jq '.[].state')
  if grep -qx success <<<"$states"; then live=$sha; break; fi
done < <(gh api "$api?environment=production&per_page=30" --jq '.[] | "\(.id) \(.sha)"')

if [ -z "$live" ] || ! git cat-file -e "$live^{commit}" 2>/dev/null; then
  echo "### First deploy from GitHub"
  echo "Nothing to compare with yet. This is \`${GITHUB_SHA:0:7}\`."
  exit 0
fi
echo "### Since the last deploy"
echo "[Compare the code]($GITHUB_SERVER_URL/$GITHUB_REPOSITORY/compare/$live...$GITHUB_SHA)"
echo
changed=$(git diff --name-only "$live" "$GITHUB_SHA")
sensitive=$(grep -E '^(\.github/|\.githooks/|infra/|uv\.lock$|pyproject\.toml$)' <<<"$changed" || true)
if [ -n "$sensitive" ]; then
  echo "**Look closely at these:** they change the pipeline, the limits or the dependencies."
  echo '```'
  echo "$sensitive"
  echo '```'
fi
if grep -qE '^infra/(stack|app)\.py$' <<<"$changed"; then
  echo "**\`infra/stack.py\` or \`app.py\` changed.** This deploy only replaces code: run \`infra/deploy.sh corvo\` too."
fi
echo
echo '```'
git log --no-merges --format='%h %an: %s' "$live..$GITHUB_SHA" | cut -c1-160 | tr -d '`' | head -50
echo '```'
