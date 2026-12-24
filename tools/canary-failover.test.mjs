import assert from "node:assert/strict";
import { test } from "node:test";
import { cases, freshEvidence, verifyPaths } from "./canary-failover.mjs";

test("exercises single losses and sole survivors without losing all paths", () => {
  assert.deepEqual(cases("all"), [
    { name: "without-hpnssh", blocked: ["hpnssh"] },
    { name: "without-wstunnel", blocked: ["wstunnel"] },
    { name: "without-rathole", blocked: ["rathole"] },
    { name: "only-hpnssh", blocked: ["wstunnel", "rathole"] },
    { name: "only-wstunnel", blocked: ["hpnssh", "rathole"] },
    { name: "only-rathole", blocked: ["hpnssh", "wstunnel"] },
  ]);
  assert.equal(cases("sole").length, 3);
  assert.throws(() => cases("something-else"));
});

test("only the surviving paths may deliver the new signed revision", () => {
  const sole = { applied: 11, paths: { hpnssh: null, wstunnel: 11, rathole: null } };
  const blocked = ["hpnssh", "rathole"];
  assert.doesNotThrow(() => verifyPaths(sole, 11, blocked));
  assert.throws(() => verifyPaths({ ...sole, applied: 10 }, 11, blocked), /has not been applied/);
  assert.throws(() => verifyPaths({ ...sole, paths: { ...sole.paths, wstunnel: 10 } }, 11, blocked), /intended fault/);
  assert.throws(() => verifyPaths({ ...sole, paths: { ...sole.paths, hpnssh: 11 } }, 11, blocked), /intended fault/);
});

test("fresh evidence must have both timestamps after the isolation and the expected reporter", () => {
  const sample = { heartbeat_at: 81, telemetry_at: 82, heartbeat_relay: "de-1", telemetry_relay: "de-1" };
  assert(freshEvidence([sample], "de-1", 80));
  assert(!freshEvidence([], "de-1", 80));
  assert(!freshEvidence([sample], "de-1", 81));
  assert(!freshEvidence([{ ...sample, telemetry_at: 79 }], "de-1", 80));
  assert(!freshEvidence([{ ...sample, heartbeat_relay: "other-node" }], "de-1", 80));
});
