# Review checklist

Use this checklist when a change is ready for a pull request.

## Scope and evidence

- The diff contains only the intended change.
- Acceptance criteria have observable evidence.
- Tests cover success, rejection, and relevant boundary behavior.
- Documentation and changelog match the implementation.

## Safety

- `main` was not modified directly.
- No secret-shaped values or sensitive prompts are present.
- External writes, destructive actions, permissions, and costs are disclosed.
- Human approval requirements remain enforced by code, not just documentation.
- Dependencies are pinned or bounded and their licenses are acceptable.

## Pull request

- The title uses a Conventional Commit prefix.
- The description states risk, scope, depth, criticality, and expected mode.
- The destination is `develob` for ordinary work.
- CI and repository policy checks pass.
- Review conversations are resolved before merge.
