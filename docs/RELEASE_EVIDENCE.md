# Release evidence and recovery

The manifest verifier reads Git objects, the existing workflow's observations,
and the artifact bytes. Use it from a trusted release profile with a pinned
repository, required check names and current distribution name. Keep the
existing package and CLI names as configured by the repository.

The `ReleasePolicy` holds the repository and exact clone origin, distribution,
required CI job names, source QA check, required configuration paths and
migration directories. Configure it outside the agent-writable checkout.
The release profile must obtain fresh observations from the authenticated
workflow collector and package runner. JSON is a replay format and supplies
no authority on its own.

| Observation | Required evidence |
| --- | --- |
| Identity and tags | Repository, package version and full commit IDs. A published tag binds its full ref, Git object ID and peeled commit. |
| Integrations | Source commit and ordered pull request receipts for `test` and `main`. Git verifies each merge's exact parents and corroborates the observed permanent ref revisions. |
| Checks | Every policy-required `ci` check at each of source, integrated test and delivered main. The distinct `source-qa` record carries an output digest. Missing, duplicate, or failed required results block. |
| Distribution | Wheel and sdist records carry filename, size, SHA-256, distribution, version, build receipt and exact source revision. Archive metadata must match. A separate install observation binds each archive to a successful delivered CI check, an isolated interpreter and a verified import outside the source checkout. |
| Configuration | Exact committed blob IDs for every configured path. |
| Recovery | Distinct prior commit in delivered ancestry, exact current and recovered revisions, changed migration paths, recovery log digest, elapsed milliseconds and code/configuration smoke. The rehearsal must return the previous tree without rewriting delivery history. |

The archive reader handles spaces in filenames and verifies the exact bytes and
embedded `Name` and `Version` from wheel `METADATA` or sdist `PKG-INFO`.
It inspects without extracting or executing archives. Limits are 64 MiB per
archive, 128 MiB expanded sdist data, 10,000 entries and 64 KiB package metadata.
It rejects symlinks and paths outside the trusted artifact and evidence roots.

Keep referenced JSON observations under the private `--evidence-dir` root.
Observation names are relative paths, with no symlink components. Each file
is limited to 1 MiB. The verified public manifest retains approved fields and
digests. It omits the raw install, build, QA, recovery and compatibility file
paths and discards unknown observation fields.

For each artifact, set `install_ref` and `install_sha256` to the retained JSON
file and its hash. The observation has `kind: "package-install"`,
`artifact_kind`, `artifact_sha256`, `source_sha`, `distribution`, `version`,
`conclusion: "success"`, and true `isolated`, `import_verified`, and
`outside_checkout` results. Its `ci_receipt_ref` matches a required successful
CI observation on the delivered SHA. The package verifier checks this binding.
The trusted CI runner makes the installation and import observations.

Repository publishers can use [GitHub Release assets](https://docs.github.com/en/repositories/releasing-projects-on-github/managing-releases-in-a-repository)
for the wheel, sdist, checksums and sanitized manifest. Consult the
[supported GitHub Packages registries](https://docs.github.com/en/packages/working-with-a-github-packages-registry)
before choosing a registry. A release asset is a downloadable file. Retain
credentials, private workflow artifacts and runtime data outside public assets.

```sh
python -m aak.release_manifest --repo checkout --artifact-dir dist \
  --evidence-dir private-evidence --policy release-policy.json --observations observed.json --candidate
python -m aak.release_manifest --repo checkout --artifact-dir dist \
  --evidence-dir private-evidence --policy release-policy.json --observations published.json --verify release.json
```

Candidate mode allows an unassigned tag when the tag's absence was observed.
An existing same-name tag blocks a missing tag observation. With an explicit
first-release policy the manifest can describe a known prior ancestor as an
untagged baseline. This does not create a fictional previous release. After
publication, re-read the tag and verify the full manifest again. The verifier
performs no ref mutation, uploads or installation.

## Recovery rehearsal

Use an isolated clone and synthetic database. Pin the old and delivered
commits. Exercise the delivered behavior, then create a new recovery branch
and revert the exact release delta. For the two-stage merge in the fixture,
`git revert -m 1 --no-edit <delivered-merge-sha>` restores the previous code
and committed configuration while preserving history. Confirm the resulting
tree, run the previous code and retain its log and duration.

When migrations changed, the tested rollback path keeps the applied schema.
Record matching schema digests before and after code recovery and run a data
compatibility check for the earlier application. Git recovery alone has no
effect on the database. If compatibility fails, stop that recovery path.
Prepare a forward fix or a separately rehearsed database restoration under
the applicable policy. This verifier accepts the demonstrated compatible
code recovery path. It does not run migration or restoration commands.

The `release-recovery` JSON observation referenced by `log_ref` and
`log_sha256` carries the release, previous and recovery SHAs, restored
`recovered_tree_oid`, exact `migration_paths`, `result`, elapsed milliseconds
and code and configuration smoke flags. For changed migrations,
`database_compatibility_ref` and `database_compatibility_sha256` identify a
second JSON observation carrying the same revisions, tree and migration paths,
`kind: "database-compatibility"`, database strategy, matching pre- and
post-recovery schema digests and `data_compatible: true`. Missing files, wrong
hashes and inconsistent content block release.

The fixture creates real Git merges, tags, a revert and a disposable SQLite
database with an applied additive migration. It checks that the old
configuration works and that the migrated column and data remain. Hosted CI
and package installation observations in the fixture are synthetic. These
checks do not run against staging or production.

```sh
python -m pytest -q -s tests/test_release_manifest.py
```
