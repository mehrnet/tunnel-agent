# Session-preserving O2 load balancer tooling

These files are the source of the O2 tunnel load balancer, drain-first lane
health monitor, sustained soak test, and telemetry exporter that run on the
domestic O2 nodes and the `hbd-nl1` soak host.

## Files and size limits

| File | Bundle location | Maximum physical lines |
| --- | --- | --- |
| `tunnel-lb2.c` | built by release workflow to `lb/tunnel-lb2` | 700 |
| `lb-health.py` | `lb/lb-health.py` | 350 |
| `lb_health_lib.py` | `lb/lb_health_lib.py` | 350 |
| `tunnel-soak.py` | `lb/tunnel-soak.py` on `hbd-nl1` | 400 |
| `export-lb-telemetry.py` | `lb/export-lb-telemetry.py` | 400 |
| `lb-regression-test.py` | CI only | 200 |

Build the LB locally as a static binary:

```bash
musl-gcc -O2 -static -Wall -Wextra -o tunnel-lb2 tunnel-lb2.c
```

## Bundle and install

The signed release archive ships these runtime files under `tunnel-agent/lb/`
inside the immutable bundle. The release workflow builds `tunnel-lb2` inside
the same target-architecture Alpine builder as the agent and other transports,
then `tools/bundle.sh` copies the binary, Python runtime, and this README into
the bundle and indexes them with `bundle-index.json`.

After `install.sh` extracts the bundle to `/opt/tunnel-agent/releases/<version>`
and updates `/opt/tunnel-agent/current`, it verifies the `lb/` runtime files are
present and, on fresh installs, creates `/opt/tunnel-agent/lb` as a stable
symlink to `current/lb`. Existing hosts that already have a real
`/opt/tunnel-agent/lb/` directory keep it untouched; update those hosts from
`/opt/tunnel-agent/current/lb/` or replace the old directory explicitly.

The Python entrypoints import `lb_health_lib.py` from the same directory, so
keep those two files together. Run the runtime from the bundle with:

```bash
/opt/tunnel-agent/current/lb/tunnel-lb2 /etc/tunnel-agent/lb-v2.conf
/usr/bin/python3 /opt/tunnel-agent/current/lb/lb-health.py
/usr/bin/python3 /opt/tunnel-agent/current/lb/export-lb-telemetry.py
```

Service units installed on O2 use the stable `/opt/tunnel-agent/lb/` path on
fresh hosts. Existing O2 hosts use their historical
`/opt/tunnel-agent/lb/tunnel-lb-v2` path until migrated.

## Safety invariants

- Existing TCP connections are never migrated between lanes. A front
  connection is sticky to one backend for its lifetime.
- New connections choose only healthy lanes. If no healthy lane exists in a
  group, the LB falls back to the configured lanes so the group is not
  hard-failed.
- The health monitor marks a lane unhealthy when its local TLS listener fails
  or when any established reverse-TCP socket for that lane shows RTO backoff,
  unsent data, or a failed passive TCP check.
- Busy unhealthy lanes are never killed. They are drained first and refreshed
  only after a settle period confirms zero ESTAB connections.
- If a group has zero genuinely healthy lanes, the monitor temporarily marks
  up to two least-degraded lanes as `serving` so the remaining lanes can drain
  and refresh. As soon as one genuinely healthy lane exists, all new traffic
  is steered to healthy lanes only.
- A failed local probe is retried after 120 seconds to avoid piling more
  unread TLS ClientHello sockets onto a wedged wstunnel process.
- A reverse TCP leg stuck in sustained retransmit backoff (`rto >= 8s`,
  `backoff >= 4`, with unacked or unsent data) for 15 seconds is recycled with
  `ss -K` on that exact tuple. This never restarts the lane or process; other
  reverse legs keep working, and the foreign wstunnel client reconnects a fresh
  leg.

## Host layout

- `/opt/tunnel-agent/current/lb/`: bundle-shipped LB binary and Python runtime.
- `/opt/tunnel-agent/lb/`: stable symlink to `current/lb` on fresh installs;
  may be a real directory on older hosts.
- `/etc/tunnel-agent/lb-v2.conf`: 20 front pairs (`26000-26019`,
  `26100-26119`) and their backend wstunnel reverse ports.
- `/etc/tunnel-agent/lb.conf`: legacy v1 configuration, kept only while v1
  drains pre-switch sessions.
- `/run/tunnel-lb-health`: `backend_port 0|1` for LB v2 hot reload.
- `/run/tunnel-lb-health.json`: per-lane passive health detail.
- `/run/tunnel-lb-stats.json`: LB v2 session, byte, duration, and close-reason
  counters.
- `/run/tunnel-lb-soak.json` (soak host only): soak aggregate counters.
- `/run/tunnel-lb-telemetry.json`: compact 60-second aggregate written by the
  exporter timer.
- journald tag `tunnel-lb-telemetry`: one compact JSON line per export.

## Emergency rollback

Do not stop `tunnel-agent-lb-v2.service` while customers are connected. If LB
v2 itself must be withdrawn, restore the public-ingress manifest revision that
points at the previous front ports, wait for new sessions to use the old
listeners, and retire v2 only after its ESTAB count reaches zero. The health
monitor can be stopped independently; LB v2 then keeps its last health file
state.

The legacy v1 LB is disabled on `mts-rsp2` and `mts-rsp3`. On `mts-mbn1`, leave
`tunnel-agent-lb.service` running until its ESTAB count reaches zero, then
disable it. Never stop it while it still has active sessions.

## Verification commands

```bash
systemctl is-active tunnel-agent-lb-v2.service tunnel-agent-lb-health.service
systemctl is-active tunnel-agent-lb-telemetry.timer
cat /run/tunnel-lb-health.json | python3 -m json.tool | head
journalctl -t tunnel-lb-telemetry --since "10 min ago" --no-pager
```

See `docs/OXYGEN-SESSION-STABILITY.md` for acceptance criteria, current
baseline, and the remaining resumable-transport work.
