import assert from "node:assert/strict";
import { execFile, spawnSync } from "node:child_process";
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import { parseArgs } from "node:util";
import { DIGEST, TARGETS, VERSION, snapshot } from "./canary-state.mjs";

const repo = fileURLToPath(new URL("../", import.meta.url));
const repository = "mehrnet/tunnel-agent";

function run(binary, args, options = {}) {
  const result = spawnSync(binary, args, {
    cwd: repo, encoding: "utf8", timeout: 45000, maxBuffer: 256 * 1024,
    stdio: ["ignore", "pipe", "pipe"], ...options,
  });
  if (result.status !== 0) {
    throw new Error(`${binary} failed: ${result.error?.code ?? result.signal ?? result.status}`);
  }
  return result.stdout;
}

export function releaseIdentity(version) {
  assert.match(version, VERSION, "version must be an exact release tag, not latest or stable");
  const ref = `refs/tags/${version}`;
  const refs = run("git", ["ls-remote", "--tags", `https://github.com/${repository}.git`, ref, ref + "^{}"]);
  const sha = Object.fromEntries(refs.trim().split("\n").map(line => line.split("\t").reverse()));
  const commit = sha[ref + "^{}"] ?? sha[ref];
  assert.match(commit ?? "", /^[a-f0-9]{40}$/, "release tag does not resolve to a commit");
  const scratch = mkdtempSync(join(tmpdir(), "tunnel-canary-"));
  try {
    run("gh", ["release", "download", version, "--repo", repository, "--dir", scratch, "--pattern", "*.tar.gz.sha256"]);
    const assets = Object.fromEntries(Object.entries(TARGETS).map(([arch, platform]) => {
      const file = `tunnel-agent-${version}-${platform}-unknown-linux-musl.tar.gz`;
      const [hash, listed] = readFileSync(join(scratch, file + ".sha256"), "utf8").trim().split(/\s+/);
      assert.match(hash, DIGEST, "missing release checksum");
      assert.equal(listed?.replace(/^\*/, "").replace(/^release\//, ""), file, "unexpected release checksum filename");
      return [arch, hash];
    }));
    return { version, commit, assets };
  } finally {
    rmSync(scratch, { recursive: true, force: true });
  }
}

function signingKey() {
  const source = readFileSync(join(repo, "tunnel-agent/src/capsule.rs"), "utf8");
  const key = /const API_SIGNING_PUBLIC_KEY: &str = "([A-Za-z0-9+/]{43}=)"/.exec(source)?.[1];
  assert(key, "could not read the agent's pinned release key");
  return key;
}

export function connectionArgs(node, user) {
  assert.match(user, /^[a-z_][a-z0-9_-]*$/, "invalid SSH user");
  const args = ["-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
    "-o", "ConnectTimeout=8", "-o", "ClearAllForwardings=yes"];
  if (process.env.CANARY_KNOWN_HOSTS_FILE) {
    args.push("-o", `UserKnownHostsFile=${process.env.CANARY_KNOWN_HOSTS_FILE}`, "-o", "GlobalKnownHostsFile=/dev/null");
  }
  if (process.env.CANARY_SSH_KEY_FILE) {
    args.unshift("-F", "/dev/null");
    args.push("-i", process.env.CANARY_SSH_KEY_FILE, "-o", "IdentitiesOnly=yes", "-o", "IdentityAgent=none");
  }
  return [...args, `${user}@${node.address}`];
}

async function probeNode(node, cluster, release, { admin, upgradeStartedAt, observeSeconds }) {
  const { id, role, revision, lanes } = node;
  const request = { id, cluster, role, revision, lanes, release, signing_key: signingKey(),
    upgrade_started_at: upgradeStartedAt, observe_seconds: observeSeconds };
  let input = JSON.stringify(request);
  const args = connectionArgs(node, admin ? "root" : (process.env.CANARY_SSH_USER ?? "root"));
  if (admin) {
    // Local operators may run the read-only probe without first provisioning the forced command.
    args.push("python3", "-");
    const source = readFileSync(join(repo, "tools/canary-probe.py"), "utf8");
    input = "from io import BytesIO, TextIOWrapper\nimport sys\n" +
      `sys.stdin = TextIOWrapper(BytesIO(bytes.fromhex('${Buffer.from(input).toString("hex")}')))\n` + source;
  } else {
    args.push("tunnel-canary-probe");
  }
  const timeout = (170 + observeSeconds) * 1000;
  const result = await new Promise(resolve => {
    const child = execFile("ssh", args, { encoding: "utf8", timeout, maxBuffer: 64 * 1024 },
      (error, stdout) => resolve({ status: error ? (error.code ?? error.signal) : 0, stdout }));
    child.stdin.on("error", () => {}); // The exit status reports failed SSH connections.
    child.stdin.end(input);
  });
  if (!result.stdout?.trim()) {
    return { errors: [`${node.name}: SSH probe did not return a report (${result.status})`] };
  }
  try {
    const observation = JSON.parse(result.stdout);
    validateObservation(node, release.version, observation, result.status, { upgradeStartedAt, observeSeconds });
    return observation;
  } catch {
    return { errors: [`${node.name}: invalid or incomplete remote probe report`] };
  }
}

export function validateObservation(node, version, observation, status, settings) {
  assert(Array.isArray(observation.errors) && observation.errors.every(error => typeof error === "string"));
  assert.equal(status, Number(observation.errors.length > 0));
  if (status !== 0) return;
  assert.equal(observation.version, version);
  assert.equal(observation.revision, node.revision);
  assert(Number.isInteger(observation.running_pid) && observation.running_pid > 0);
  validateUptime(observation.uptime, settings);
  if (node.role === "foreign") {
    assert.deepEqual(observation.lanes, []);
    return;
  }
  const received = observation.lanes.map(lane => {
    assert(lane.revision === node.revision && Number.isInteger(lane.blob_bytes) && lane.blob_bytes > 0);
    assert(Number.isInteger(lane.elapsed_ms) && lane.elapsed_ms >= 0);
    return [lane.transport, lane.port];
  });
  assert.deepEqual(received, node.lanes.map(lane => [lane.transport, lane.port]));
}

function validateUptime(uptime, { upgradeStartedAt, observeSeconds }) {
  assert.equal(uptime.requested_seconds, observeSeconds);
  assert.equal(uptime.expected_restarts, 1);
  assert.equal(uptime.unexpected_restarts, 0);
  assert(Number.isSafeInteger(uptime.activated_at_us) && uptime.activated_at_us >= upgradeStartedAt * 1_000_000);
  assert(Number.isInteger(uptime.samples) && uptime.samples >= 2);
  assert(Number.isInteger(uptime.observed_ms) && uptime.observed_ms >= observeSeconds * 1000);
  assert(Number.isInteger(uptime.process_uptime_ms) && uptime.process_uptime_ms >= uptime.observed_ms);
  assert(Number.isInteger(uptime.systemd_restart_counter) && uptime.systemd_restart_counter >= 1);
  assert.match(uptime.invocation, /^[a-f0-9]{32}$/);
}

export function probeSettings(startedAt, duration, now = Date.now()) {
  assert.match(startedAt ?? "", /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$/,
    "--upgrade-started-at must be UTC, e.g. 2026-11-21T12:47:50Z");
  const started = Date.parse(startedAt);
  assert(started > 0 && started <= now && new Date(started).toISOString().replace(".000", "") === startedAt,
    "invalid or future rollout start time");
  assert.match(duration, /^\d{2,3}$/, "--observe-seconds must be an integer from 10 to 600");
  const observeSeconds = Number(duration);
  assert(observeSeconds >= 10 && observeSeconds <= 600, "--observe-seconds must be 10 to 600");
  return { upgradeStartedAt: started / 1000, observeSeconds };
}

async function main() {
  const { values } = parseArgs({ options: {
    version: { type: "string" }, cluster: { type: "string" }, "report": { type: "string" },
    "admin-ssh": { type: "boolean", default: false },
    "upgrade-started-at": { type: "string" }, "observe-seconds": { type: "string", default: "120" },
  } });
  assert(values.report, "--report is required");
  assert(!process.env.GITHUB_ACTIONS || !values["admin-ssh"], "admin SSH is local-only");
  const report = {
    schema: 2, gate: "management-smoke", status: "failed", promotion_ready: false,
    cluster: values.cluster, started_at: new Date().toISOString(), nodes: [], errors: [],
    not_tested: ["live failover", "interrupted update", "rollback", "soak", "native arm64", "domestic mirrors"],
  };
  try {
    const settings = probeSettings(values["upgrade-started-at"], values["observe-seconds"]);
    report.upgrade_started_at = values["upgrade-started-at"];
    report.observation_seconds = settings.observeSeconds;
    const release = releaseIdentity(values.version ?? "");
    report.release = release;
    const before = snapshot(repo, values.cluster ?? "", release.version, release.assets);
    report.tracks = { stable: before.stable, testing: before.testing };
    report.nodes = await Promise.all(before.nodes.map(async node => ({
      name: node.name, role: node.role, ...await probeNode(node, values.cluster, before.testing[0],
        { ...settings, admin: values["admin-ssh"] }),
    })));
    const after = snapshot(repo, values.cluster, release.version, release.assets);
    assert.deepEqual(after, before, "release tracks or canary topology changed during the test");
    assert(report.nodes.every(node => !node.errors.length), "one or more canary checks failed");
    report.status = "passed";
  } catch (error) {
    report.errors.push(error.message.split("\n")[0]);
  }
  report.finished_at = new Date().toISOString();
  writeFileSync(values.report, JSON.stringify(report, null, 2) + "\n", { mode: 0o600 });
  console.log(`Management smoke gate ${report.status}; report: ${values.report}`);
  return Number(report.status !== "passed");
}

if (process.argv[1] && pathToFileURL(process.argv[1]).href === import.meta.url) {
  process.exitCode = await main();
}
