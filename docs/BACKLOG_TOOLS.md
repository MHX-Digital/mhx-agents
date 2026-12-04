# Local dependency, feedback, and portfolio reports

These three commands process explicit local inputs. Review their reports before
sharing them. Do not use the reports to authorize changes or infer production
behavior. Each command is covered by the fictional fixtures in
`tests/test_epic_backlog.py`.

## Dependency impact

```sh
aak scan impact --repo-root ./catalog --commit "$FULL_COMMIT_SHA" \
  --changed src/catalog.py --changed supabase/migrations/001_catalog.sql
```

The manifest and source are read from the exact local commit. Set
`sourceRoots` to the directories you intend to scan, for example
`[src, supabase/migrations]`. The CLI emits sorted file edges and transitively
affected files. The edge points from the dependent file to its dependency.
Files outside the committed source roots, symlinks, submodules and known
generated directories are excluded. The CLI rejects a requested changed path
absent from the selected commit. To inspect a deletion, select the preimage
commit and path.

Supported extraction:

- Python static `import` and `from … import …`, including relative imports
  under a source root. Known calls to `__import__` and `import_module` are
  reported as gaps. Custom loaders, packaging aliases and actual import
  availability require manual inspection.
- Basic PostgreSQL `CREATE TABLE` with `REFERENCES` and flat
  `CREATE VIEW … AS SELECT` with `FROM` or `JOIN`. The lexer skips comments
  and masks strings and dollar bodies. Compare SQL names exactly as
  qualified in the input. Review search-path resolution, altered or renamed
  relations, routines, nested queries, generated SQL and data dependencies
  separately.

A missing or conflicting target yields a gap instead of a resolved edge. Paths
in other languages are explicitly marked unsupported. A clean result indicates
only coverage of the supported subset. The limits are 32 roots, 256 regular
files, 256 KiB per source blob, 4 MiB total Python/SQL input and 10,000 resolved
edges. Git queries are local-only and have byte and time limits.

## Reviewed duplication feedback

Keep the sanitized incident, proposed aliases and a rationale for any component
threshold change in a pull request. The reviewer prepares independent synthetic
cases that were withheld during proposal design. Include both relevant and
unrelated requests, with an expected canonical target or `null` and an ordered
list of expected candidate paths.

```sh
aak feedback evaluate --baseline old-policy.json --candidate proposed-policy.json \
  --map ARCHITECTURE_MAP.json --held-out held-out-cases.json
```

A legacy incident array implies a threshold of one. A versioned evaluation
input wraps an incident array in an object:

```json
{
  "schemaVersion": "1.0",
  "minimumComponentMatches": 2,
  "incidents": [
    {
      "businessTerms": ["catalog lookup"],
      "acceptedAliases": ["diagram index"],
      "canonicalTarget": {"path": "src/catalog.py", "symbol": "lookup"}
    }
  ]
}
```

The evaluator uses the same matching functions as the read-only MCP. It reports
input hashes, pass counts, improvements and regressions. A regression in
either the canonical target or the candidate list causes a nonzero exit.
The threshold counts distinct request words longer than three characters that
occur in a candidate path or export. It does not change incident alias matching.

For an accepted change, commit the approved incident **array** to the existing
incident file. Set `architecture.duplicationMinimumComponentMatches` in the
project manifest if the proposed threshold differs from the default. Review
both updates in the same PR, and verify its exact revision and evaluator receipt.
Restart the project-scoped MCP to load a changed manifest. Roll back by
reverting that change and restarting the same MCP. The evaluator does not
rewrite policy, collect prompts, certify reviewers or establish a real-world
precision rate.

## Curated portfolio export

Select only owned checkouts and approve each full source SHA and expiry. A
versioned allowlist has this shape:

```json
{
  "schemaVersion": "1.0",
  "projects": [
    {
      "id": "example/catalog",
      "path": "catalog",
      "owner": "catalog-maintainers",
      "sourceSha": "<full approved commit SHA>",
      "expiresAt": "2027-01-01T00:00:00Z"
    }
  ]
}
```

```sh
aak portfolio publish --root ./repos --allowlist ./approved-projects.json \
  --output ./exports/portfolio.json
```

The index contains owner, committed scoring signals, the source SHA and expiry.
Fresh means the selected local checkout is at the pinned commit and its approval
has yet to expire. A moved or expired checkout reports stale. An absent checkout
reports missing. An unverified local source reports unavailable. The CLI does
not fetch and the output contains no local checkout paths or source contents.
The publication receipt records these statuses, IDs removed from a previous
export and the new file digest. Inspect the expiry before consuming a saved
export and republish to refresh it. Use `--as-of` only with a separate fixture
output for replay. Readers must check expiry against the current time.

Use one publisher per output path in an operator-controlled directory outside
the directory that holds the selected repositories. Each refresh atomically
replaces the prior recognized export. To withdraw a project, remove its row
from the allowlist, republish, and verify the removal receipt. An empty
allowlist produces an empty index.
Copies already made by a reader follow that reader's retention rules. The
existing `aak portfolio scan` inventory command remains separate and unchanged.
