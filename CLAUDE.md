# hermes-artifacts

## Filing issues and PRs

This repo inherits issue and PR templates from `miguelarios/.github`. They are
not in this checkout — resolve them through the API, never freehand the body.

Before filing, read the routing table:
https://github.com/miguelarios/.github/blob/main/CONTRIBUTING.md

Issues — pick the template by situation:

- `-T Bug` — wrong behavior. Requires expected vs actual, repro steps, logs,
  version, OS. Label `bug`.
- `-T Feature` — new capability. Requires a problem statement naming who is
  blocked, plus alternatives. Label `enhancement`.
- `-T Chore` — chore, refactor, bump, deploy. Requires acceptance criteria and
  rollback. Label `chore`.
- `-T Docs` — docs wrong or missing. Requires exact path, expected vs actual.
  Label `documentation`.

```bash
gh issue create -T Bug --title "fix: <symptom> when <trigger>" --label bug
```

PRs — always use the template and always link the issue:

```bash
gh pr create -T PULL_REQUEST_TEMPLATE.md --title "fix: <user-visible description>"
```

Alternate PR templates: `-T deploy.md` for container/image deploys,
`-T hotfix.md` for production incidents.

Rules that apply to every issue and PR here:

- Titles use Conventional Commit prefixes: `feat`, `fix`, `refactor`, `chore`,
  `docs`, `build`. Describe the user-visible effect, not the implementation.
- PRs carry a visible `Closes #<issue>` line.
- Every issue goes in a milestone (`--milestone "v<major>.<minor> <Theme>"`).
  Milestones are the roadmap; do not add a `ROADMAP.md`. File work as issues
  before building it.
- The verification section holds the real command and its real output. Never
  write "tested locally" or claim a passing test without pasting it. State
  explicitly what you could not verify.
- Redact tokens, API keys, and internal hostnames before pasting logs.

## This repo

- **It is public.** No personal names, domains, IP addresses, logins, home paths or
  real artifacts in code, tests, docs, issues or commit messages. Tests use
  `example.com`, `example.net` and the documentation IP ranges.
- Every deployment-specific value is a setting in `src/hermes_artifacts/config.py`.
  Add one there rather than writing a hostname or path into code.
- Artifact content is untrusted input. Changes to the Markdown sanitizer, page CSP,
  token code or visibility rules need a test that fails without the change.
- Publishing is private by default. Only an explicit visibility call makes an
  artifact public, and an unreadable or malformed flag counts as private.

```bash
uv sync
uv run ruff check . && uv run ruff format --check .
uv run pytest
```
