# Forge Audit

Check what survived a migration from a public GitHub repository to a public Forgejo repository, including Codeberg. The CLI reads Git refs and public API metadata. It exits with a nonzero status when the repositories differ or the check is incomplete.

## Run a comparison

Requires Python 3.10+ and Git on `PATH`. Run these commands from this directory.

```sh
python forge_audit.py compare https://github.com/OWNER/REPO https://codeberg.org/OWNER/REPO
python forge_audit.py compare https://github.com/OWNER/REPO https://forge.example.org/OWNER/REPO --format json
```

Repository names can differ between hosts. For a Forgejo instance served under a path such as `/git`, include that path in the repository URL.

No credentials are required by default. If a large repository reaches GitHub's anonymous API limit, pass `--github-token-env GITHUB_TOKEN` after setting that environment variable with a GitHub token that can read the public repository. The CLI uses the token only for requests to the GitHub API.

| Exit code | Meaning | JSON `status` |
| --- | --- | --- |
| `0` | All checked source items have a match | `match` |
| `1` | At least one source item is absent or differs | `differences` |
| `2` | The comparison could not be completed | `incomplete` |

## Share a Markdown report

Use `--format markdown` to generate a report for an issue, pull request or migration checklist. It includes the repository links, capture times for saved snapshots, pull request coverage, and links to the affected GitHub discussions and releases. The comparison exit codes remain the same.

```sh
python forge_audit.py compare before.json after.json --format markdown > audit.md
python forge_audit.py demo --scenario pull-request --format markdown
```

## Real migration check: RE5Fix

On 2026-12-15, Forge Audit compared the [archived GitHub repository and migration notice](https://github.com/Lyall/RE5Fix) with the [repository on Codeberg](https://codeberg.org/Lyall/RE5Fix).

```sh
python forge_audit.py compare https://github.com/Lyall/RE5Fix https://codeberg.org/Lyall/RE5Fix
```

The audit reported one difference (exit code `1`). The `master` branch pointed to `b6cfb215fbe9` on GitHub and `605b2b707524` on Codeberg. All 5 GitHub tags, 14 issues, 18 issue comments, and 5 published releases had matches. All 5 uploaded release assets matched by filename and byte size.

## Save a baseline before migrating

Save the GitHub repository state before the import. Afterward, use the saved baseline in place of the GitHub URL. Activity on GitHub after the capture stays out of the comparison.

```sh
python forge_audit.py snapshot https://github.com/OWNER/REPO -o before.json
python forge_audit.py compare before.json https://codeberg.org/OWNER/REPO --format json
```

To repeat the same comparison offline, capture the Forgejo side too. With two snapshot files, `compare` works without network access or Git.

```sh
python forge_audit.py snapshot https://codeberg.org/OWNER/REPO -o after.json
python forge_audit.py compare before.json after.json --format json
```

The output path must be new so a previous baseline is protected. A snapshot carries its capture time, Git refs, issue numbers, pull request numbers and states, comment IDs and timestamps, SHA-256 digests of normalized comment text, and release asset metadata. For a stable baseline, capture while writes to the source repository are paused. The capture reads Git and the APIs in several requests.

Snapshots saved by v0.2.0 still work. If either input comes from that version, Forge Audit compares the data available in both inputs and marks `pull_requests_checked` as `false` in the JSON report. To check pull requests, compare two live repositories or use snapshots captured with pull request data.

## Try the offline example

```sh
python forge_audit.py demo
python forge_audit.py demo --format json
```

The synthetic repositories share the same Git refs, issue, comment, and release tag. The Forgejo fixture omits the Windows archive. The command exits with `1` and reports a single difference.

```text
- Missing release asset 'field-notes-windows-amd64.zip' in 'v2.4.0' (1258291 bytes on GitHub)
Differences: 1
```

Run the pull request example with `python forge_audit.py demo --scenario pull-request`. Both fixtures contain merged pull request `#7`. One of its two discussion comments is missing on Forgejo, so the example reports exactly one difference and returns `1`.

## Comparison rules

- **Git branches and tags.** Compare full ref names and exact Git object IDs.
- **Issues and issue comments.** Match issues by number and comments by creation time and body, ignoring the provider's comment ID. Changed comment text, post-migration edits, or renumbered issues can surface as missing matches.
- **Pull requests and discussion comments.** Match pull requests by number, distinguish open, closed and merged states, and match their conversation comments by creation time and body. A review or an inline comment on a diff is outside this check.
- **Published releases.** Match releases by tag and uploaded assets by filename and byte size. File contents, GitHub-generated source archives, and draft releases are outside this check.

The comparison is directional. Extra items on Forgejo are valid. Issue attachments, issue bodies and state, release notes, and author identities are outside the current scope. Compare soon after importing to reduce differences from later activity. For API behavior, see [GitHub REST API pagination](https://docs.github.com/en/rest/using-the-rest-api/using-pagination-in-the-rest-api) and [Forgejo API usage](https://forgejo.org/docs/latest/user/api/usage/).

```sh
python -B -m unittest discover -s tests -v
```
