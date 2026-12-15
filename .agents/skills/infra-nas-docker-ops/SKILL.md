---
name: infra-nas-docker-ops
description: 'Review NAS and Docker operations in read-only mode and draft checklists, a Compose configuration, private access, and backup plans for human review.'
license: MIT
metadata:
  version: '1.0.0'
---

# NAS and Docker operations

## Scope and inputs

Use this skill to review a NAS or container design and prepare checklists and
configuration drafts. Work from sanitized inventories and explicitly authorized
read-only observations. Collect drive counts and capacities, recovery targets,
storage areas, access roles, workload dependencies, and backup destination
requirements. Use placeholders for hosts, addresses, accounts, and mount
points. Never request or store credentials.

## Storage and access checklist

- Compare mirroring and parity options using usable capacity, tolerated drive
  failures, and rebuild impact. State platform limits and assumptions. Plan
  independent backups even when the array tolerates drive failure.
- Separate shares by area and workload. Draft an access matrix with owners and
  read, write, or denied access for each role. Give services their own identities
  and mount only the directories they need. Use read-only mounts where possible.
- Specify private access through Tailscale or WireGuard. Document who may
  connect, which services they may reach, and how to revoke access. Keep NAS
  management and container admin interfaces off the public Internet.

## Compose draft

Prepare a reviewable `docker-compose.yml` when requested. Pin reviewed images
to immutable digests when known and flag placeholders that require replacement.
Set service users, narrowly scoped volumes and networks, health checks, and
resource limits where appropriate. Prefer non-root processes, dropped
capabilities, read-only root filesystems, and services without published host
ports when the workload allows. Exclude privileged mode and Docker socket
mounts. Reference operator-managed secrets at runtime, keeping their values
out of the draft, examples, and review evidence.

## Backup and review

- Identify what must be backed up, including persistent data and the service
  configuration required for recovery. Specify schedules, retention, encryption,
  and an independent off-site destination. Evaluate an offline or immutable copy
  and keep backup access separate from routine service identities.
- Specify how an operator will test backup integrity and restore into an
  isolated destination. Check the result against recovery time and recovery
  point targets. Record the last known successful restore or list it as pending.
- Deliver the checklist, access matrix, any Compose draft, and steps for a
  reviewer to validate against the target platform. Keep the workflow at the
  read-only review stage. Array creation, permission and VPN changes,
  container operations, and restores require manual operator execution.
