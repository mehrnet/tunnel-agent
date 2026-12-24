# O2 long-session stability and resumption

## Implemented

- **LB v2 (`tools/lb/tunnel-lb2.c`)** keeps one backend per TCP connection,
  selects the least-active healthy backend for each new connection, enables
  `TCP_NODELAY` plus TCP keepalive, forwards half-close, and expires only
  half-closed/idle sessions after 60 seconds. It exports aggregate and
  per-lane counters to `/run/tunnel-lb-stats.json` every second.
- **Zero-disruption port switch** moved new connections to front ports
  `26000-26019 / 26100-26119`; pre-switch sessions stayed on the old v1
  listener until they closed. No wstunnel processes were restarted by the
  manifest switch.
- **Passive health (`tools/lb/lb-health.py`)** combines a local TLS readiness
  check with kernel TCP state (`ss -tinp`) for each lane's reverse sockets.
  RTO backoff, unsent bytes, or missing reverse connections mark a lane
  unhealthy.
- **Drain-first recovery** writes health for hot reload, refuses to kill a
  lane with active ESTAB sessions, and refreshes only idle unhealthy lanes.
  When every lane in a group is degraded, up to two least-degraded lanes serve
  temporarily so the remaining lanes can drain and refresh; once one genuinely
  healthy lane exists, only healthy lanes receive new connections.
- **Guarded reverse-leg recycling** cleans individual TCP legs stuck in
  sustained retransmit backoff with `ss -K` after 15 seconds. It does not
  restart the lane or process; the foreign client reconnects a fresh leg while
  unaffected legs keep serving.
- **Local and journald telemetry (`tools/lb/export-lb-telemetry.py`)** writes
  `/run/tunnel-lb-telemetry.json` and logs a compact JSON line under journald
  tag `tunnel-lb-telemetry` every 60 seconds. It summarizes LB session/close
  reasons, passive health counts, and soak counters.
- **Bundle distribution** builds the static LB in the release workflow and
  ships `lb/tunnel-lb2`, the health/soak/exporter Python runtime, and its
  README inside the signed bundle. `install.sh` verifies the files and creates
  a stable `/opt/tunnel-agent/lb` link to `current/lb` on fresh installs.

## Current live findings (2026-12-23)

- A 78-stream persistent HTTP/TLS soak runs on `hbd-nl1`.
- Healthy O2 routes complete keep-alive requests in roughly 0.2 seconds.
- `mts-rsp3` accumulates wstunnel server processes that have reverse sockets
  stuck in TCP retransmit backoff and local connections stuck in `CLOSE-WAIT`.
  Some wedged processes stop accepting new TLS handshakes. rsp3's host
  firewall/NIC counters are clean and isolated pings show no loss; the stalls
  affect selected long-lived reverse TCP flows across all foreign connectors.
  Passive health drains/refreshes idle affected lanes, and the guarded
  `ss -K` recycler replaces individual stuck reverse legs, but busy wedged
  processes cannot be dropped without breaking the no-interruption invariant.
  Resumable transport (or moving traffic off the affected path) is still
  required for full stability on this path.
- Final observed health snapshot: mbn1 158/160 lanes healthy, rsp2 59/60,
  rsp3 oscillating around 53-70/120 while recycling stuck legs and refreshing
  idle lanes. Public fresh-connection curls to all rsp3 soak routes returned
  HTTP 404 in 0.44-0.53s.
- `mts-rsp2` and `mts-rsp3` no longer run v1 LB. `mts-mbn1` still runs v1 to
  preserve pre-switch sessions; disable it only after its ESTAB count is zero.
- Remote D1 `node_telemetry` does not yet include the LB/soak payload. The
  exporter currently exposes it as a local JSON file and journald records;
  forwarding it through the existing agent relay report remains required.

## Acceptance criteria

### Sustained soak

Run at least 300 concurrent streams across all three O2 nodes (current pilot:
78 streams) for 24 hours, with 10-second request cadence and persistent
TLS/HTTP keep-alive.

- New-session connect failure rate: `< 0.1%`.
- Sessions surviving 10/30/60 minutes: `>= 99.9% / 99.5% / 99%`.
- Reset rate: `< 1 reset per 1,000 sessions per hour` after resumable transport
  is enabled; reset reason and lane must be attributable.
- p95 request latency: `< 1.5s`, p99 `< 3s`, with no health-file staleness
  older than 30 seconds.
- LB connect failures: `0`; closed sessions must have explicit FIN/reset/timeout
  attribution.
- Health cycle time: `< 10s`.

### Lane-failure injection

On a controlled lane with active user sessions:

- New connections avoid the failed lane within `2` health cycles (`<= 40s`).
- Existing sessions are never proactively refreshed or migrated by health logic.
- With the resumable backhaul enabled: no user-visible TCP reset, failover in
  `<= 5s`, and p95 latency during failover `<= 2s`.
- With plain wstunnel lanes: the test records the expected reset on the failed
  lane and verifies all new sessions use surviving healthy lanes.
- The agent, healthy lanes, and unrelated sessions must not restart or drop.

## Pending work

1. Forward the compact LB/health/soak payload from the offline agent relay
   telemetry path into D1 and expose it in the observatory.
2. Install a public-CA certificate for a valid hostname on `mts-mbn1` so
   wstunnel clients can enable certificate verification.
3. Repair the `mts-rsp3` management relay (currently fails to contact the local
   seed source at `127.0.0.1:45304`) so manifest updates apply automatically.
4. Replace plain wstunnel lanes with a resumable multiplexed transport
   (encrypted stream IDs, sequence numbers, acknowledgments, replay buffer, and
   lane failover) and pilot it on one destination group before rollout.
5. Run the 24-hour soak and controlled lane-failure injection above.
