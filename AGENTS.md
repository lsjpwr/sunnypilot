<!-- CODEGRAPH_START -->
## CodeGraph

In repositories indexed by CodeGraph (a `.codegraph/` directory exists at the repo root), reach for it BEFORE grep/find or reading files when you need to understand or locate code:

- **MCP tool** (when available): `codegraph_explore` answers most code questions in one call — the relevant symbols' verbatim source plus the call paths between them, including dynamic-dispatch hops grep can't follow. Name a file or symbol in the query to read its current line-numbered source. If it's listed but deferred, load it by name via tool search.
- **Shell** (always works): `codegraph explore "<symbol names or question>"` prints the same output.

If there is no `.codegraph/` directory, skip CodeGraph entirely — indexing is the user's decision.
<!-- CODEGRAPH_END -->

## Agent skills

### Issue tracker

Specs and tickets live in GitHub Issues for `lsjpwr/sunnypilot`. Before reading or publishing them, read `docs/agents/issue-tracker.md`.

### Triage labels

Before assigning a triage role, read `docs/agents/triage-labels.md` for its label.

### Domain docs

Before exploring domain behavior or changing its terminology, read `docs/agents/domain.md`.

### Upstream sync

Before reviewing, merging, testing, or pushing commaai, sunnypilot, or fork changes into korea-dev, read `docs/agents/upstream-sync.md`.

### Device updates

Before downloading, installing, or troubleshooting an update on a comma device, read `docs/agents/device-updates.md`. Use pinned shallow downloads and the documented tinygrad exclusions; preserve the active checkout and respect the requested download/install scope.
