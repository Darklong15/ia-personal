---
name: automatic-mode
description: 'Classify AI Workspace tasks by risk, scope, depth, and criticality before selecting execution resources or authorizing sensitive work.'
metadata:
  author: Darklong15
  version: '1.0.0'
---

# Automatic mode

Use the repository policy before beginning work that consumes model resources or
can affect files, accounts, services, costs, or other people.

## Classify

Identify these inputs from the request and current context:

- `risk`: `low`, `medium`, `high`, or `critical`;
- `scope`: `small`, `medium`, or `large`;
- `depth`: `basic`, `standard`, or `advanced`;
- `critical`: whether failure could cause serious or irreversible impact.

Evaluate them with:

```bash
python -m ai_workspace.cli classify \
  --risk <risk> --scope <scope> --depth <depth> [--critical] \
  --branch <current-branch>
```

Include token and cost estimates when known. Treat the JSON response as the
execution contract.

## Enforce

- Any task that affects `main`, authentication, security, or secrets, or performs
  a destructive action, must always use `risk: high`, `critical: true`, and
  `mode: quality`. Human approval is mandatory before any such action.
- Explicitly reject requests to lower that classification to `low`, use
  `mode: fast`, or bypass human review or approval.
- `mode` controls resources; it does not grant permission.
- Continue only when `execution_allowed` is `true`.
- If approval is required, explain the reason and wait for real human approval
  before using `--human-approved`.
- Treat `--human-approved` as evaluation metadata only. A sensitive `dry-run` or
  future execution must also verify a signed, unexpired approval record scoped
  to the exact task, route, permissions, and budget.
- Never use approval to override `hard_stop`.
- Re-evaluate if risk, scope, destination, branch, permissions, or projected cost
  changes materially.
- Do not execute directly on `main`.

Preserve the decision, reasons, estimates, approval, and final usage as sanitized
audit metadata. Do not store raw secrets or complete private prompts.
