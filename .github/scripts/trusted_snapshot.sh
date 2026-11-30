# Issue #1760 / B5: the one definition of "text an agent with a write token may read" for public issues.
#
# Sourced (not executed) by the workflow steps that prepare what a Claude agent reads: nightly-autofix.yml and
# quality-scale-report.yml. Anyone can comment on a public issue, so the agent reads a snapshot of the title, the body
# and the comments of TRUSTED_AUTHORS only, and is not given a tool to fetch the issue itself.
#
# Inputs (environment): GH_TOKEN, GH_REPO, TRUSTED_AUTHORS (space-separated logins, compared case-insensitively),
# BOT_MARKER (a bot's comment is trusted only when its body contains this fixed string; a bot login cannot be forged,
# but the marker keeps a bot's unrelated comments out). Needs gh and jq.
#
# Functions:
#   ts_load <issue> <dir>              fetch the issue and ALL its comments (REST, --paginate) into <dir>
#   ts_snapshot <issue> <dir> <note>   print the snapshot of the loaded issue; <note> is one line placed under the title
# jq definitions for callers that need the same filter on their own data: "$ts_jq_defs" with
#   --arg trusted "$TRUSTED_AUTHORS" --arg marker "$BOT_MARKER"

ts_jq_defs='def trusted: (.user.login // "" | ascii_downcase) as $l | any(($trusted | ascii_downcase | split(" "))[]; . == $l);
  def comment_ok: trusted and ((.user.login | endswith("[bot]") | not) or ((.body // "") | contains($marker)));'

ts_load() {
  gh api "repos/$GH_REPO/issues/$1" > "$2/issue_$1.json"
  gh api --paginate "repos/$GH_REPO/issues/$1/comments?per_page=100" | jq -s 'add // []' > "$2/comments_$1.json"
}

ts_snapshot() {
  jq -rn --arg trusted "$TRUSTED_AUTHORS" --arg marker "$BOT_MARKER" --arg note "$3" \
    --slurpfile i "$2/issue_$1.json" --slurpfile c "$2/comments_$1.json" \
    "$ts_jq_defs"' $i[0] as $is |
    "# Issue #\($is.number): \($is.title)\n\n\($note) Only text written by these authors is included: \($trusted).\n\n## Body\n\n\($is.body // "")\n",
    ($c[0][] | select(comment_ok) | "\n## Comment by \(.user.login) at \(.created_at)\n\n\(.body // "")\n")'
}
