---
name: fastbff-pr
description: Prepare, open or update a FastBFF pull request and verify its GitHub checks.
---

# FastBFF pull requests

Follow the [repository's GitHub guidance](../../../AGENTS.md#github-workflows).
The default base is `master`, which triggers [CI](../../../.github/workflows/ci.yml).

1. Check `git status --short --branch`, `git remote get-url --push origin`
   and `gh repo view --json nameWithOwner,defaultBranchRef,viewerPermission`.
   Fetch the base and review `git diff origin/master...HEAD` for unrelated changes.
2. Follow [CONTRIBUTING.md](../../../CONTRIBUTING.md#commits-and-pull-requests).
   Run the relevant tests and `uv run pre-commit run --all-files`.
   Check for hook edits before committing or pushing.
3. If asked only to prepare a PR, stop with the draft text and test results.
   To open or update a PR, set `branch=$(git branch --show-current)`.
   Confirm it is the intended feature branch. Check for an existing PR with
   `gh pr list --head "$branch" --base master`. Push the reviewed commits
   with `git push -u origin "$branch"`. A push updates an existing PR.
4. If there is no open PR, supply a title and a body describing the change
   and the checks actually run. Use an explicit head to avoid implicit pushes.

   ```bash
   gh pr create --base master --head "$branch" --title "$title" --body-file "$body_file"
   ```

5. Confirm the head and base, inspect `gh pr checks "$number"` and report
   the URL and check results. Merge only when requested.
