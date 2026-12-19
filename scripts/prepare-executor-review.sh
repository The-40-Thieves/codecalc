#!/usr/bin/env bash
# Prepare a one-file review branch after a successful multi-arch publication.
set -euo pipefail
: "${GITHUB_STEP_SUMMARY:?missing step summary}"
: "${GITHUB_REPOSITORY:?missing repository}"
: "${GITHUB_SERVER_URL:?missing server URL}"
if [[ ! ${DIGEST:-} =~ ^sha256:[0-9a-f]{64}$ ]]; then
  echo "::error::Expected the published image index digest."
  exit 1
fi

file=docker/executor-image.lock
image="ghcr.io/the-40-thieves/codecalc-exec@${DIGEST}"
branch="codex/executor-${DIGEST#sha256:}"
title="ci: pin published strict executor image digest"
# Preserve the bot's DCO sign-off independently of the GitHub commit signature.
trailer="Signed-off-by: github-actions[bot] <41898282+github-actions[bot]@users.noreply.github.com>"
body="$image

Published by the publish-executor-image workflow (run ${GITHUB_RUN_ID}).

$trailer"

git diff --exit-code --quiet HEAD
git diff --cached --exit-code --quiet
# Preserve the committed comments. Never use an operator-supplied tag as the pin.
awk '/^#/ {print} END {print ""; print image}' image="$image" "$file" > "$file.new"
mv "$file.new" "$file"
if git diff --quiet HEAD -- "$file"; then
  echo "Digest unchanged. No review branch needed."
  exit 0
fi

# Only HEAD on current main can be the parent. Create the branch without moving
# an existing ref. A failed mutation leaves an empty branch safe to retry.
api="repos/$GITHUB_REPOSITORY"
ref="refs/heads/$branch"
main=$(git rev-parse HEAD)
if [[ $(gh api "$api/git/ref/heads/main" --jq .object.sha) != "$main" ]]; then
  echo "::error::main changed. Rerun from the latest main."
  exit 1
fi
remote=$(git ls-remote --refs origin "$ref")
tip=${remote%%[[:space:]]*}
if [[ -z "$tip" ]]; then
  tip=$(gh api --method POST "$api/git/refs" -f ref="$ref" -f sha="$main" --jq .object.sha)
  [[ "$tip" == "$main" ]]
fi
if [[ "$tip" == "$main" ]]; then
  # GitHub supplies the author and signature from the Actions token. Refuse
  # concurrent changes via expectedHeadOid, even between the read and write.
  # shellcheck disable=SC2016 # $input is a GraphQL variable.
  query='mutation($input: CreateCommitOnBranchInput!) {
    createCommitOnBranch(input: $input) { commit { oid } }
  }'
  # FileAddition.contents is a Base64String. GitHub decodes it before storage.
  tip=$(base64 -w 0 "$file" |
    jq -Rs --arg query "$query" --arg repo "$GITHUB_REPOSITORY" --arg branch "$branch" \
      --arg main "$main" --arg file "$file" --arg title "$title" --arg body "$body" '
      {query: $query, variables: {input: {
        branch: {repositoryNameWithOwner: $repo, branchName: $branch},
        expectedHeadOid: $main, message: {headline: $title, body: $body},
        fileChanges: {additions: [{path: $file, contents: .}]}
      }}}' |
    gh api graphql --input - --jq .data.createCommitOnBranch.commit.oid)
fi
[[ "$tip" =~ ^[0-9a-f]{40}$ ]]

# Apply the same checks to a new commit and a retry. Never replace a
# maintainer's edits or link to an unverified or unrelated branch.
blob=$(git hash-object --no-filters "$file")
gh api "$api/compare/$main...$tip" |
  jq -e --arg main "$main" --arg tip "$tip" --arg file "$file" --arg blob "$blob" --arg trailer "$trailer" '
    .ahead_by == 1 and (.commits | length) == 1 and
    (.commits[0] | .sha == $tip and (.parents | length) == 1 and .parents[0].sha == $main and
      .author.login == "github-actions[bot]" and .commit.verification.verified == true and
      (.commit.message | split("\n") | map(select(length > 0)) | last) == $trailer) and
    (.files | length) == 1 and
    (.files[0] | .filename == $file and .status == "modified" and .sha == $blob)
  ' >/dev/null || { echo "::error::Review branch is stale, differs or is unsigned. Inspect $branch."; exit 1; }
[[ $(gh api "$api/git/ref/heads/$branch" --jq .object.sha) == "$tip" ]]
[[ $(gh api "$api/git/ref/heads/main" --jq .object.sha) == "$main" ]]
url="$GITHUB_SERVER_URL/$GITHUB_REPOSITORY/compare/main...$branch?expand=1"

printf '### Executor image\n\n%s\n\n[Review the digest and open a pull request](%s)\n' \
  "$image" "$url" >> "$GITHUB_STEP_SUMMARY"
echo "::notice::Review the executor digest at $url"
