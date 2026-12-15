# kovira-vip on Oxygen

The rollout uses the existing Oxygen cluster:

| Edge | Public IPv4 | Rollout |
| --- | --- | --- |
| prm-amn1 | 109.94.165.85 | 20 public TLS handshakes passed |
| prm-amn2 | 46.38.137.97 | 20 public TLS handshakes passed |
| prm-rsp1 | 46.38.148.160 | 20 public TLS handshakes passed |
| mts-rsp2 | 94.183.180.181 | Held for memory pressure |

Each edge gets the same 20 public TCP+UDP port mappings. TLS passes through
unchanged. The columns are ordered Direct, Netherlands, France, UK, and US.

| Origin | Oxygen connector | Public ports | Destination |
| --- | --- | --- | --- |
| CH1 | hbd-nl1 | 31200-31204 | 195.15.207.231:48500-48504 |
| CH2 | hnd-nl2 | 31210-31214 | 195.15.207.149:48500-48504 |
| CH3 | hbd-nl1 | 32200-32204 | 83.228.231.209:48500-48504 |
| CH4 | hnd-nl2 | 32210-32214 | 83.228.231.182:48500-48504 |
| DE1 | hzn-de1 | 31220-31224 | 91.107.161.220:29500-29504 |
| FI1 | hzn-fi1 | 31230-31234 | 65.109.191.247:29500-29504 |

The original rollout reserves WSTunnel carrier ports 47200-47219 and loopback
ports 48200-48219 on each edge in the same origin order. Use each edge's
existing verified carrier TLS identity. Existing Oxygen and AEX port blocks
must stay unchanged. The CH3/CH4 CSV rows record their cloned carrier and
loopback ports; do not reuse the original blocks.

The three applied edges reached the default 128 inotify instances per user
while starting WSTunnel workers. They use
`/etc/sysctl.d/91-tunnel-agent-wstunnel-inotify.conf` to set the limit to 256.
The agents were not restarted.

Hold the 20 mappings for `mts-rsp2` until its available memory improves or a
canary demonstrates enough headroom. The host showed memory pressure, less
than 190 MiB available, and no swap. The other edge and origin ports in
Oxygen and AEX were not changed.

None of the origins is listening on UDP for these destination blocks;
the O2 listeners are TCP-only. TCP+UDP forwarding is configured on
the applied edges, but there is no production UDP service to verify. See the
[routing CSV](kovira-vip-port-mappings.csv) for per-port verification status.

On 2026-12-08 the CH1 and CH2 origins moved to `195.15.207.231` and
`195.15.207.149`. Both are O2 shared nodes whose five listeners are
`48500-48504`, shared with the premium and aedark-tun panels. All five were
verified from the connectors through WSTunnel and the managed HPNSSH paths,
presenting the `gofuc7f.ir` certificate. The earlier destination port blocks
for these origins are retired; the verification statuses above describe the
previous origins.

On 2026-12-15, CH3 and CH4 were added as additional O2 shared origins. Their
kovira-vip public ports are `32200-32204` and `32210-32214`, cloned from the
original `31200-31214` blocks, and both use `48500-48504` on the new origins.
Public TLS through the new lanes passed on `prm-rsp1`. `prm-amn1` and
`mts-rsp2` have no new kovira-vip routes; `mts-rsp2` remains held for memory
pressure. See [the routing CSV](kovira-vip-port-mappings.csv) for per-port
status.
