import assert from "node:assert/strict";
import { test } from "node:test";
import { canaryScope, releasePointers } from "./canary-state.mjs";
import { probeSettings, validateObservation } from "./canary-smoke.mjs";

const foreign = "67e9f012-5422-432b-a60f-355afea9822e";
const domestic = "bfad2cfd-4856-4b78-b936-e861260d2d33";
const transports = ["hpnssh", "wstunnel", "rathole"];

function node(node_class, id, peer) {
  const server = node_class === "domestic";
  return { cluster_name: "w4r-canary", name: server ? "ir-6" : "de-1",
    id, address: server ? "192.0.2.2" : "192.0.2.1", node_class,
    revision: 7, status: "enrolled", memberships: 1, max_active: 3,
    lanes: JSON.stringify(transports.map((transport, index) => ({ transport, peer,
      role: server ? "server" : "client", direction: "foreign_to_domestic",
      priority: index, enabled: 1, bind: "127.0.0.1", port: 42022 + index,
    }))) };
}

function nodes() {
  return [node("foreign", foreign, domestic), node("domestic", domestic, foreign)];
}

test("scope excludes shared or non-enrolled nodes", () => {
  assert.equal(canaryScope(nodes()).length, 2);
  const shared = nodes();
  shared[0].memberships = 2;
  assert.throws(() => canaryScope(shared), /only the two enrolled/);
  const pending = nodes();
  pending[1].status = "pending";
  assert.throws(() => canaryScope(pending), /only the two enrolled/);
});

test("scope requires all three active and paired management endpoints", () => {
  const standby = nodes();
  standby[0].max_active = 2;
  assert.throws(() => canaryScope(standby), /fewer than three/);
  const unmatched = nodes();
  unmatched[1].lanes = unmatched[1].lanes.replace("42022", "42122");
  assert.throws(() => canaryScope(unmatched), /endpoints do not match/);
});

test("both architectures must point to the exact GitHub candidate on testing", () => {
  const checksum = "a".repeat(64);
  const assets = { amd64: checksum, arm64: checksum };
  const rows = Object.keys(assets).flatMap(architecture => [
    { architecture, version: "v0.5.7", sha256: checksum, inventory_sha256: checksum, testing: 1, active: 0 },
    { architecture, version: "v0.5.5", sha256: checksum, inventory_sha256: checksum, testing: 0, active: 1 },
  ]);
  assert.equal(releasePointers(rows, "v0.5.7", assets).testing.length, 2);
  assert.throws(() => releasePointers(rows, "v0.5.8", assets), /not on the testing track/);
  assert.throws(() => releasePointers(rows.slice(0, 2), "v0.5.7", assets), /incomplete release track/);
  assert.throws(() => releasePointers(rows, "v0.5.7", { ...assets, arm64: "b".repeat(64) }), /digest differs/);
});

test("a passing report requires the expected running release, revision, and payload on each lane", () => {
  const [, server] = canaryScope(nodes());
  const observations = server.lanes.map(({ transport, port }) => ({
    transport, port, revision: server.revision, elapsed_ms: 10, blob_bytes: 60,
  }));
  const uptime = { invocation: "b".repeat(32), expected_restarts: 1, unexpected_restarts: 0,
    systemd_restart_counter: 1, activated_at_us: 300_000_000, samples: 6,
    requested_seconds: 10, observed_ms: 10_100, process_uptime_ms: 15_000 };
  const report = { running_pid: 24, revision: server.revision, version: "v0.5.7", errors: [], lanes: observations, uptime };
  const settings = { upgradeStartedAt: 200, observeSeconds: 10 };
  assert.doesNotThrow(() => validateObservation(server, "v0.5.7", report, 0, settings));
  assert.throws(() => validateObservation(server, "v0.5.6", report, 0, settings));
  assert.throws(() => validateObservation(server, "v0.5.7", { ...report, revision: 6 }, 0, settings));
  assert.throws(() => validateObservation(server, "v0.5.7", { ...report, lanes: [] }, 0, settings));
  assert.throws(() => validateObservation(server, "v0.5.7", report, 255, settings));
  for (const altered of [undefined, { ...uptime, observed_ms: 9000 },
    { ...uptime, unexpected_restarts: 1 }, { ...uptime, activated_at_us: 199_000_000 }]) {
    assert.throws(() => validateObservation(server, "v0.5.7", { ...report, uptime: altered }, 0, settings));
  }
});

test("bounded uptime checks require a valid rollout start time", () => {
  const now = Date.parse("2026-11-21T13:00:00Z");
  assert.deepEqual(probeSettings("2026-11-21T12:47:50Z", "120", now),
    { upgradeStartedAt: Date.parse("2026-11-21T12:47:50Z") / 1000, observeSeconds: 120 });
  assert.throws(() => probeSettings("2026-11-21T13:00:01Z", "120", now), /future/);
  assert.throws(() => probeSettings("2026-11-21 12:47:50", "120", now), /must be UTC/);
  assert.throws(() => probeSettings("2026-11-21T12:47:50Z", "601", now), /10 to 600/);
});
