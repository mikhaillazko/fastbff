---
name: fastbff-release
description: Prepare or verify a FastBFF release, or publish a requested version through GitHub Releases and the PyPI workflow.
---

# FastBFF releases

Follow the [repository's GitHub guidance](../../../AGENTS.md#github-workflows).
The [Publish workflow](../../../.github/workflows/publish.yml) listens for
`release.created`, builds the distribution and uploads it to PyPI.
Preparing a bump, PR or release notes does not authorize publication.

## Prepare

1. Fetch `origin/master` and identify the intended full commit SHA. Check
   CI for that commit with `gh run list --workflow ci.yml --commit "$sha"`.
2. Read `git show "$sha:pyproject.toml"` and `git show "$sha:CHANGELOG.md"`.
   Match the release notes to the version at that commit. Publish strips
   one leading `v` from the tag and compares the rest to `project.version`.
3. Check `gh release list` and `git ls-remote --tags origin "refs/tags/v$version" "refs/tags/v$version^{}"`.
   For an annotated tag compare the peeled commit to the intended SHA.
   Stop if the tag points elsewhere or the version is already published.

## Publish only on explicit request

Confirm the target repository, account, version and passing CI. For a new tag
pin the verified SHA so a later push to `master` cannot change the target.

```bash
gh release create "v$version" --target "$sha" --title "v$version" --notes-file "$notes_file"
```

For an existing, verified tag replace `--target "$sha"` with `--verify-tag`.
Report the release URL and verify the corresponding run with
`gh run list --workflow publish.yml --commit "$sha"`. If publication fails,
inspect the run and the PyPI version before retrying. PyPI versions are immutable.
