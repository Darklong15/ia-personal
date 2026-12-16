---
name: repository-development
description: 'Implement and review changes in IA Personal through governed branches, automated tests, security checks, and pull requests to develob.'
metadata:
  author: Darklong15
  version: '1.0.0'
---

# Repository development

Use this workflow for code, configuration, test, and documentation changes in IA
Personal.

## Prepare

1. Classify the task with the automatic policy before changing files.
2. Inspect repository instructions and preserve unrelated work.
3. Start from an up-to-date `develob` and create one purpose-specific branch:
   `feature/*`, `fix/*`, `chore/*`, `docs/*`, `test/*`, or `refactor/*`.
4. Define observable acceptance criteria and the smallest useful change.

## Implement

- Add or update tests with the behavior.
- Keep provider-specific integrations behind adapters.
- Avoid new dependencies unless their benefit, license, and security impact are
  documented.
- Never place credentials, private prompts, generated environments, or temporary
  artifacts in the repository.
- Commit coherent changes using Conventional Commits.

## Verify

Run at least:

```bash
python -m unittest discover -s tests -v
python scripts/check_repository.py
python -m ai_workspace.cli skills validate
```

Use additional checks proportional to the affected behavior. A command starting
successfully is not proof that the requested outcome works.

## Review and publish

Before opening a PR, read and apply the
[review checklist](references/review-checklist.md). Integrate all work through
an approved PR into `develob`. Only `release/*` and `hotfix/*` branches may be
promoted to `main`, through an approved PR.

Never suggest or run `git checkout main` or a local `git merge` into `main`.

Do not merge automatically. Leave the final merge decision to the authorized
human reviewer after required checks pass.
