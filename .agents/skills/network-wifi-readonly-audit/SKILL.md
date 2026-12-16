---
name: network-wifi-readonly-audit
description: 'Audit Wi-Fi and LAN from an authorized local endpoint using read-only observations to diagnose channel congestion, weak signal, or unfamiliar devices.'
license: MIT
metadata:
  version: '1.0.0'
---

# Wi-Fi and LAN read-only audit

## Scope and inputs

Use this skill to investigate intermittent connections, weak reception, or
unfamiliar entries visible from an authorized local endpoint. Record the
operating system, symptom, approximate time, affected band, and measurement
location using generic labels. Gather evidence locally and redact it before
sharing. Never request or store router or modem credentials.

## Collect observations

- On Windows, use `netsh wlan show interfaces` for the current connection and
  `netsh wlan show networks mode=bssid` for nearby channel and signal
  observations. Record bands, channels, and signal percentages without retaining
  SSIDs or BSSIDs in the report. Repeat from approved locations or times when
  comparing coverage. Use the OS-reported units consistently.
- Use `arp -a` to view the local IPv4 neighbor cache. Compare observations
  with the authorized inventory and label unfamiliar entries as unverified.
  Suppress raw addresses and hardware identifiers in all retained evidence.
  A cache entry may be stale and the cache covers only recently seen neighbors.
- For basic latency, use a small number of probes to an explicitly authorized
  reachable endpoint, for example `ping -n 4 "<authorized-local-endpoint>"`
  on Windows or `ping -c 4 "<authorized-local-endpoint>"` on Unix-like systems.
  Record packet loss and round-trip time in aggregate. Filtered replies can
  leave the result inconclusive. Keep probing to the agreed endpoints.

## Interpret and report

- Compare channel overlap and signal by band and location. A list of visible
  networks can suggest contention. Mark actual channel utilization as unknown
  unless measured. Compare latency across locations or against an authorized
  wired baseline where available.
- Confirm unfamiliar entries with the network owner. Account for stale cache
  entries, guest devices, and MAC randomization before drawing conclusions.
- Return a sanitized findings table with observations, confidence, and manual
  recommendations such as checking access point placement or reviewing
  channel settings with the operator.
- Keep the audit read-only. Exclude router or modem changes, device blocking,
  traffic capture, and network-wide discovery sweeps. Omit raw outputs, private
  IP addresses, and MAC addresses from repository files and review records.
