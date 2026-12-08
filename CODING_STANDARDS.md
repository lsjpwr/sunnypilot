# Coding standards

Read during review. Formatting and lint are ruff's job (`docs/agents/upstream-sync/testing.md`, Lint).

## Comments name today's sources

When a diff removes or replaces an outside source (an API, an SDK, the phone app), every comment in the repo that still names the old source is a finding, not only those in the diff. Search for the old name, list each hit with its line, and fix them in the same commit. A comment names the source the code reads now: after comma stopped fetching TMAP routes (`3438930e886`), "the TMAP line" became "the phone's route line".
