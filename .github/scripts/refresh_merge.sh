#!/usr/bin/env bash
# Decide whether a release-time refresh PR merges itself (docs-refresh.yml). Runs in a job of its own, from a fresh
# checkout of main, after the agent's job has ended: neither the agent's workspace nor its tokens reach this decision.
# The PR is found on GitHub by its fixed branch name, judged by assistant_refresh_gate.py at one commit, and
# auto-merge is turned on for that commit only. Otherwise auto-merge is off and one issue per release says why.
# Usage: refresh_merge.sh docs|assistant <release tag>   (environment: GH_TOKEN, GH_REPO, RUNNER_TEMP)
set -euo pipefail
kind="$1"
tag="$2"
case "$kind" in
  docs) name="Docs" ;;
  assistant) name="Assistant" ;;
  *) echo "::error::unknown refresh: $kind"; exit 2 ;;
esac
branch="$kind/refresh-$tag"
scripts="$(dirname "$0")"

pr=$(gh api "repos/$GH_REPO/pulls?state=open&base=main&head=${GH_REPO%%/*}:$branch" --jq '.[0].number // empty')
if [ -z "$pr" ]; then echo "::error::No $kind refresh PR is open for $branch"; exit 1; fi
sha=$(gh api "repos/$GH_REPO/pulls/$pr" --jq '.head.sha')
git fetch --no-tags origin "+refs/heads/main:refs/remotes/origin/main" "+refs/heads/$branch:refs/remotes/origin/$branch"
if [ "$(git rev-parse "origin/$branch")" != "$sha" ]; then echo "::error::$branch moved while checking"; exit 1; fi

# The gate parses the product's code, so it needs the Python of .python-version; it uses nothing outside the
# standard library (--no-project: nothing is installed).
uv run --no-project python "$scripts/assistant_refresh_gate.py" \
  --base origin/main --head "$sha" --kind "$kind" --reasons-file "$RUNNER_TEMP/why.md"
if [ ! -s "$RUNNER_TEMP/why.md" ]; then
  gh pr merge "$pr" --repo "$GH_REPO" --auto --merge --match-head-commit "$sha"
  echo "Auto-merge on for #$pr"
  exit 0
fi

gh pr merge "$pr" --repo "$GH_REPO" --disable-auto || true # normally already off
{
  echo "#$pr does not merge itself: it changes more than a refresh may change alone, so it needs your review."
  echo "Auto-merge is only for diffs inside the allowlist (docs/assistant-helper.md, \"Keeping it complete\")."
  echo
  echo "What it changes outside that:"
  cat "$RUNNER_TEMP/why.md"
} > "$RUNNER_TEMP/wait.md"
"$scripts/refresh_issue.sh" "$name refresh $tag: the pull request waits for the owner" "$RUNNER_TEMP/wait.md"
