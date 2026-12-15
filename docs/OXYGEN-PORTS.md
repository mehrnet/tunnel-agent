# Oxygen public TCP and UDP ports

Each row defines five mappings on each Oxygen domestic node. Both TCP and UDP
use the same public port and origin port. Customer data, including TLS, is
passed through unchanged. Only the WSTunnel carrier uses TLS at the domestic
node. The foreign connector reaches the specified origin.

| Origin | Origin IP | Proposed public ports | Origin ports | Foreign connector |
| --- | --- | --- | --- | --- |
| CH1 | `195.15.207.231` | `31000-31004` | `48500-48504` | `hbd-nl1` |
| CH2 | `195.15.207.149` | `31010-31014` | `48500-48504` | `hnd-nl2` |
| CH3 | `83.228.231.209` | `32000-32004` | `48500-48504` | `hbd-nl1` |
| CH4 | `83.228.231.182` | `32010-32014` | `48500-48504` | `hnd-nl2` |
| DE1 | `91.107.161.220` | `31020-31024` | `29724-29728` | `hzn-de1` |
| FI1 | `65.109.191.247` | `31030-31034` | `29724-29728` | `hzn-fi1` |

In order, the five ports are O2-DIRECT, O2-OUT-NL, O2-OUT-FR, O2-OUT-UK,
and O2-OUT-US. CH1-CH4 are O2 shared nodes: the same `48500-48504` listeners
serve the premium, kovira-vip, and aedark-tun panels. The original four-origin
rollout has 20 mappings per node and 120 across six nodes. The 2026-12-15
CH3/CH4 expansion added 201 public ingress routes while keeping all CH1/CH2
routes. The new O2 public ports are `32000-32004` for CH3 and `32010-32014`
for CH4; aex-tun and kovira-vip use the `32100-32114` and `32200-32214`
blocks on the same destinations.
The existing `prm-amn1:8071` mapping is outside this rollout.
See [the full mapping CSV](oxygen-port-mappings.csv) for each IP, port, and
verification status.

On 2026-11-21, the API and agent deployed all 120 routes. The 80 routes on
`prm-amn1`, `prm-amn2`, `prm-rsp1`, and `mts-rsp2` passed TCP TLS handshakes
and UDP round trips from another domestic node. The 40 routes on `mts-fva1`
and `mts-rtl1` have kernel rules but no established WSTunnel reverse listeners.
Check the foreign-to-domestic carrier connectivity on TCP `47000-47019`
before publishing those 40 ports as working.

UDP verification used temporary source-restricted echo listeners that exited
after testing. The production origin containers still only serve TCP on
these five profiles. A working UDP transport is not a production UDP service.

On 2026-12-08 the CH1 and CH2 origins moved to `195.15.207.231` and
`195.15.207.149`. Both are O2 shared nodes whose five O2 listeners are
`48500-48504`, shared across the premium, kovira-vip, and aedark-tun panels.
The API documents, tunnel intents, foreign connectors, and the CH1/CH2 CSV
rows now target those ports. All five listeners were verified from the
connectors through WSTunnel and the managed HPNSSH paths, presenting the
`gofuc7f.ir` certificate. The previous destination port blocks
(`29306-29310`, `29500-29504`, `29602-29606`, and `29724-29728`) are retired
for these two origins; verification results elsewhere describe the previous
origins.

On 2026-12-15, CH3 (`83.228.231.209`) and CH4 (`83.228.231.182`) were added as
additional origins alongside CH1 and CH2. All 249 existing O2 lanes were
cloned with `+16000` control and reverse ports; CH1 maps to CH3 through
`hbd-nl1`, and CH2 maps to CH4 through `hnd-nl2`. The 201 new public ingress
routes use the `32000-32500` range. The production agent binary validated all
nine modified manifests, and D1 manifests and tunnel intents matched exactly
with zero mismatches. Public TLS through the new lanes passed on `prm-rsp1`
for `32000-32004`, `32010-32014`, and loopback reverse ports `64010-64019`.
Other reachable agents applied their revisions. `prm-amn2` and `mts-rtl1`
remain network-unreachable from the foreign connectors, so their new rows are
not marked as publicly verified.

## Rollout

1. Confirm the public port blocks and select an enrolled foreign connector for
   each origin. Verify the connector can reach the origin over both protocols.
2. Apply API migration 0016 and canary a release with TCP+UDP capability.
   Wait for both endpoints to report `public_forward_v2` before enabling.
3. Provision a verified WSTunnel carrier certificate on each domestic node
   and ensure the connector trusts its CA. Reserve a unique TCP carrier port
   and a distinct loopback port for every lane on each listening node.
4. Enable one fixed lane and verify TCP and UDP round trips through its
   public port, including provider firewall rules, before applying the remainder.
   Roll back by removing the public mapping before disabling the lane.

## Future path selection

Keep the external address and port stable. Model a mapping as an ordered list of
eligible data lanes to the same origin. Prefer active/standby before balancing
connections. Base promotion on recent end-to-end checks for the relevant protocol,
with hysteresis and a recovery hold-down. A TCP connect or an open UDP socket
alone is not an end-to-end health signal. Switch new flows only; existing TCP
connections and cached UDP flows can continue on the old path until they expire.
Keep management lanes outside candidate selection.
