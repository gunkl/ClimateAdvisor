#!/usr/bin/env bash
# One open issue per title for the refresh jobs: comment on this workflow's own open issue, or open it.
# Usage: refresh_issue.sh "<title>" <body file>   (environment: GH_TOKEN, GH_REPO)
set -euo pipefail
export TITLE="$1"
existing=$(gh api "repos/$GH_REPO/issues?state=open&labels=documentation&creator=github-actions%5Bbot%5D&per_page=100" \
  --jq '[.[] | select(.title == env.TITLE) | .number][0] // empty')
if [ -n "$existing" ]; then
  gh issue comment "$existing" --repo "$GH_REPO" --body-file "$2"
else
  gh issue create --repo "$GH_REPO" --title "$TITLE" --label documentation --body-file "$2"
fi
