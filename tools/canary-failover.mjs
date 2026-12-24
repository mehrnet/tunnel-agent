import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { randomBytes } from "node:crypto";
import { readFileSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { setTimeout as sleep } from "node:timers/promises";
import { fileURLToPath, pathToFileURL } from "node:url";
import { parseArgs } from "node:util";
import { connectionArgs, releaseIdentity } from "./canary-smoke.mjs";
import { queryD1, snapshot, UUID } from "./canary-state.mjs";

const repo = fileURLToPath(new URL("../", import.meta.url));
const faultSource = readFileSync(join(repo, "tools/canary-fault.py"), "utf8");
const TRANSPORTS = ["hpnssh", "wstunnel", "rathole"];
const RUNNING = String.raw`
import json, subprocess
from pathlib import Path
result = subprocess.check_output(["systemctl", "show", "tunnel-agent.service",
    "-p", "ActiveState", "-p", "SubState", "-p", "MainPID", "-p", "InvocationID", "-p", "NRestarts"],
    text=True, timeout=8)
service = dict(line.split("=", 1) for line in result.splitlines())
assert service["ActiveState"] == "active" and service["SubState"] == "running"
pid = int(service["MainPID"])
assert pid > 0
exe = Path(f"/proc/{pid}/exe")
version = subprocess.check_output([str(exe), "--version"], text=True, timeout=8).strip()
children = subprocess.check_output(["ps", "-o", "pid=", "--ppid", str(pid)], text=True, timeout=8)
workers = {}
for child in children.split():
    path = Path(f"/proc/{child}/exe")
    try:
        name = path.resolve(strict=True).name
    except FileNotFoundError:
        continue
    if name in {"tunnel-agent", "hpnssh", "hpnsshd", "rathole", "wstunnel"}:
        workers[child] = name
print(json.dumps({"service": service, "version": version, "workers": workers}))
`;

function remote(node, source, input) {
  const args = connectionArgs(node, "root");
  const prelude = input ? "from io import BytesIO, TextIOWrapper\nimport sys\n" +
    `sys.stdin = TextIOWrapper(BytesIO(bytes.fromhex('${Buffer.from(JSON.stringify(input)).toString("hex")}')))\n` : "";
  try {
    const output = execFileSync("ssh", [...args, "python3", "-"], {
      input: prelude + source, encoding: "utf8", timeout: 35000, maxBuffer: 65536,
    });
    return JSON.parse(output);
  } catch (error) {
    let reason;
    if (typeof error.stdout === "string" && error.stdout.length > 0) {
      try {
        reason = JSON.parse(error.stdout).error;
      } catch (parseError) {
        reason = `unparseable probe output (${parseError.message})`;
      }
    }
    throw new Error(`${node.name}: ${reason ?? `probe failed (${error.code ?? error.signal ?? error.status ?? "parse error"})`}`);
  }
}

function processSnapshot(nodes, version) {
  return nodes.map(node => {
    const result = remote(node, RUNNING);
    const required = node.role === "domestic"
      ? ["hpnsshd", "rathole", "wstunnel"] : ["hpnssh", "rathole", "tunnel-agent", "wstunnel"];
    assert.equal(result.version, `tunnel-agent ${version}`, `${node.name}: candidate is not running`);
    assert.deepEqual(Object.values(result.workers).sort(), required, `${node.name}: unexpected worker layout`);
    return result;
  });
}

export function cases(mode) {
  assert(["all", "single", "sole"].includes(mode), "--cases must be all, single, or sole");
  const singles = TRANSPORTS.map(kind => ({ name: `without-${kind}`, blocked: [kind] }));
  const sole = TRANSPORTS.map(kind => ({ name: `only-${kind}`, blocked: TRANSPORTS.filter(t => t !== kind) }));
  return mode === "all" ? [...singles, ...sole] : mode === "single" ? singles : sole;
}

export function verifyPaths(result, revision, blocked) {
  assert.equal(result.applied, revision, "desired revision has not been applied");
  const expected = Object.fromEntries(TRANSPORTS.map(kind => [kind, blocked.includes(kind) ? null : revision]));
  assert.deepEqual(result.paths, expected, "signed relay paths do not match the intended fault");
}

export function freshEvidence(rows, foreign, since) {
  const sample = rows[0];
  return rows.length === 1 && sample.heartbeat_relay === foreign && sample.telemetry_relay === foreign &&
    Number.isSafeInteger(sample.heartbeat_at) && sample.heartbeat_at > since &&
    Number.isSafeInteger(sample.telemetry_at) && sample.telemetry_at > since;
}

function evidence(domestic) {
  assert.match(domestic, UUID);
  return queryD1(repo, `
    SELECT h.observed_at AS heartbeat_at, h.observer_node_id AS heartbeat_relay,
           t.sampled_at AS telemetry_at, t.reporter_node_id AS telemetry_relay
    FROM node_heartbeats h JOIN node_telemetry t ON t.node_id=h.node_id WHERE h.node_id='${domestic}'
  `, 15000);
}

function advanceRevision(cluster, snapshot) {
  const [foreign, domestic] = snapshot.nodes;
  const nodes = [foreign, domestic].map(node => {
    assert.match(node.id, UUID);
    assert(Number.isSafeInteger(node.revision) && node.revision > 0);
    return `(n.id='${node.id}' AND d.revision=${node.revision})`;
  }).join(" OR ");
  assert.match(cluster, UUID);
  const rows = queryD1(repo, `
    UPDATE node_documents SET revision=revision+1, updated_at=unixepoch()
    WHERE node_id='${domestic.id}' AND revision=${domestic.revision}
      AND 2=(SELECT COUNT(*) FROM cluster_nodes WHERE cluster_id='${cluster}')
      AND 2=(SELECT COUNT(*) FROM cluster_nodes m JOIN owner_testing_clusters t ON t.cluster_id=m.cluster_id
        JOIN clusters c ON c.id=t.cluster_id AND c.owner_id=t.owner_id
        JOIN node_documents d ON d.node_id=m.node_id JOIN nodes n ON n.id=d.node_id
        WHERE m.cluster_id='${cluster}' AND c.name='w4r-canary' AND n.status='enrolled' AND (${nodes})
          AND (SELECT COUNT(*) FROM cluster_nodes siblings WHERE siblings.node_id=n.id)=1
          AND COALESCE(json_array_length(d.manifest_json,'$.tunnels'),0)=0
          AND COALESCE(json_array_length(d.manifest_json,'$.public_ingress'),0)=0
          AND json_extract(d.manifest_json,'$.probe_job') IS NULL)
      AND 2=(SELECT COUNT(*) FROM bundle_releases r WHERE r.testing=1 AND (
        ${snapshot.testing.map(row => `(r.architecture='${row.architecture}' AND r.version='${row.version}' AND r.sha256='${row.sha256}')`).join(" OR ")}))
    RETURNING revision, updated_at
  `, 15000);
  assert.equal(rows.length, 1, "desired revision or testing scope changed");
  assert.equal(rows[0].revision, domestic.revision + 1);
  assert(Number.isSafeInteger(rows[0].updated_at));
  return rows[0];
}

function request(cluster, version, domestic, scenario, lease) {
  const lanes = Object.fromEntries(domestic.lanes.map(({ transport, bind, port }) => {
    assert.equal(bind, "127.0.0.1", "live fault test requires IPv4 loopback only");
    return [transport, port];
  }));
  return { cluster, version, node: domestic.id, lanes, blocked: scenario.blocked,
    nonce: randomBytes(6).toString("hex"), lease };
}

async function waitForRelay(foreign, domestic, req, next, limit) {
  let lastError;
  do {
    await sleep(4000);
    try {
      const samples = evidence(domestic.id);
      if (freshEvidence(samples, foreign.id, next.updated_at)) {
        verifyPaths(remote(domestic, faultSource, { ...req, action: "state" }), next.revision, req.blocked);
        assert(Date.now() < limit, "failover evidence arrived after the deadline");
        return samples[0];
      }
    } catch (error) {
      lastError = error.message;
    }
  } while (Date.now() < limit);
  throw new Error(lastError ?? "no fresh relayed heartbeat and telemetry before the deadline");
}

async function exercise(cluster, release, before, scenario, budget, processes, result) {
  const [foreign, domestic] = before.nodes;
  const req = request(cluster, release.version, domestic, scenario, budget + 50);
  const state = blocked => remote(domestic, faultSource, { ...req, action: "state", blocked });
  result.cleanup = "not-started";
  verifyPaths(state([]), domestic.revision, []);
  let failed = false;
  try {
    const limit = Date.now() + budget * 1000;
    result.cleanup = "watchdog";
    remote(domestic, faultSource, { ...req, action: "block" });
    verifyPaths(state(req.blocked), domestic.revision, req.blocked);
    const next = advanceRevision(cluster, before);
    domestic.revision = next.revision;
    result.revision = next.revision;
    result.evidence = await waitForRelay(foreign, domestic, req, next, limit);
    assert.deepEqual(processSnapshot(before.nodes, release.version), processes, "agent or worker restarted during fault");
  } catch (error) {
    failed = true;
    throw error;
  } finally {
    try {
      remote(domestic, faultSource, { ...req, action: "clear" });
      result.cleanup = "rule-removed";
      verifyPaths(state([]), domestic.revision, []);
      assert.deepEqual(processSnapshot(before.nodes, release.version), processes, "agent or worker restarted during recovery");
      result.cleanup = "all-paths-verified";
    } catch (error) {
      result.cleanup_error = error.message.split("\n")[0];
      if (!failed) throw error;
    }
  }
}

async function main() {
  const { values } = parseArgs({ options: {
    version: { type: "string" }, cluster: { type: "string" }, report: { type: "string" },
    cases: { type: "string", default: "all" }, "run-live": { type: "boolean", default: false },
    "recovery-seconds": { type: "string", default: "150" },
  } });
  assert(values.report, "--report is required");
  assert(values["run-live"] && !process.env.GITHUB_ACTIONS, "requires explicit --run-live from the operator workstation");
  const budget = Number(values["recovery-seconds"]);
  assert(Number.isInteger(budget) && budget >= 90 && budget <= 180, "recovery window must be 90 to 180 seconds");
  const report = { schema: 1, gate: "management-failover", status: "failed", promotion_ready: false,
    cluster: values.cluster, started_at: new Date().toISOString(), cases: [], errors: [] };
  try {
    const release = report.release = releaseIdentity(values.version ?? "");
    const before = snapshot(repo, values.cluster ?? "", release.version, release.assets);
    report.tracks = { testing: before.testing, stable: before.stable };
    report.mode = values.cases;
    const processes = processSnapshot(before.nodes, release.version);
    for (const scenario of cases(values.cases)) {
      const result = { ...scenario, status: "failed" };
      report.cases.push(result);
      console.log(`Testing ${scenario.name}`);
      await exercise(values.cluster, release, before, scenario, budget, processes, result);
      assert.deepEqual(snapshot(repo, values.cluster, release.version, release.assets), before,
        "testing scope or release tracks changed during the test");
      result.status = "passed";
      console.log(`Passed ${scenario.name}; all three paths restored`);
    }
    report.status = "passed";
  } catch (error) {
    report.errors.push(error.message.split("\n")[0]);
  }
  report.finished_at = new Date().toISOString();
  writeFileSync(values.report, JSON.stringify(report, null, 2) + "\n", { mode: 0o600 });
  console.log(`Management failover gate ${report.status}; report: ${values.report}`);
  return Number(report.status !== "passed");
}

if (process.argv[1] && pathToFileURL(process.argv[1]).href === import.meta.url) {
  process.exitCode = await main();
}
