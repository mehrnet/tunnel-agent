import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { isIP } from "node:net";
import { join } from "node:path";

export const VERSION = /^v(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.\d$/;
export const UUID = /^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/;
export const DIGEST = /^[a-f0-9]{64}$/;
export const TARGETS = { amd64: "x86_64", arm64: "aarch64" };
const TRANSPORTS = ["hpnssh", "rathole", "wstunnel"];

export function queryD1(repo, sql, timeout = 45000) {
  const api = join(repo, "tunnel-api");
  const response = execFileSync(join(api, "node_modules/.bin/wrangler"), [
    "d1", "execute", "tunnel-agent", "--remote", "--json", "--command", sql,
  ], { cwd: api, encoding: "utf8", timeout, stdio: ["ignore", "pipe", "pipe"] });
  const start = response.search(/^\[\s*$/m);
  assert(start >= 0, "no JSON response from D1");
  const result = JSON.parse(response.slice(start));
  assert(result.length === 1 && result[0].success, "D1 snapshot failed");
  return result[0].results;
}

function readCanaryNodes(repo, cluster) {
  assert.match(cluster, UUID, "invalid canary cluster ID");
  return queryD1(repo, `
    SELECT c.name AS cluster_name, n.id, n.name, n.address, n.node_class, n.status, d.revision,
      (SELECT COUNT(*) FROM cluster_nodes memberships WHERE memberships.node_id=n.id) AS memberships,
      COALESCE(json_extract(d.manifest_json,'$.agent.max_active_lanes'),1) AS max_active,
      (SELECT json_group_array(json_object(
         'transport',json_extract(l.value,'$.transport'),
         'direction',json_extract(l.value,'$.direction'),
         'role',json_extract(l.value,'$.role'),
         'peer',json_extract(l.value,'$.peer.node_id'),
         'priority',json_extract(l.value,'$.priority'),
         'enabled',COALESCE(json_extract(l.value,'$.enabled'),1),
         'bind',json_extract(l.value,'$.listener.bind'),
         'port',json_extract(l.value,'$.listener.port')))
       FROM json_each(d.manifest_json,'$.agent.lanes') l) AS lanes
    FROM clusters c JOIN owner_testing_clusters t ON t.cluster_id=c.id AND t.owner_id=c.owner_id
    JOIN cluster_nodes m ON m.cluster_id=c.id JOIN nodes n ON n.id=m.node_id
    JOIN node_documents d ON d.node_id=n.id WHERE c.id='${cluster}' ORDER BY n.name
  `);
}

function selectedLanes(row, peer) {
  assert(Number.isInteger(row.max_active) && row.max_active >= 3, `${row.name}: fewer than three active lanes`);
  const lanes = JSON.parse(row.lanes).filter(lane => lane.enabled === 1)
    .sort((a, b) => a.priority - b.priority).slice(0, row.max_active);
  assert.deepEqual(lanes.map(lane => lane.transport).sort(), TRANSPORTS, "expected exactly one active lane per transport");
  for (const lane of lanes) {
    assert(lane.direction === "foreign_to_domestic" && lane.peer === peer.id, "unexpected lane peer or direction");
    assert(lane.role === (row.node_class === "foreign" ? "client" : "server"), "unexpected lane role");
    assert(["127.0.0.1", "::1"].includes(lane.bind) && Number.isInteger(lane.port) &&
      lane.port >= 1024 && lane.port <= 65535, "invalid management listener");
  }
  return lanes.map(({ transport, bind, port }) => ({ transport, bind, port }));
}

export function canaryScope(rows) {
  assert.deepEqual(rows.map(row => [row.cluster_name, row.name, row.node_class, row.status, row.memberships]), [
    ["w4r-canary", "de-1", "foreign", "enrolled", 1],
    ["w4r-canary", "ir-6", "domestic", "enrolled", 1],
  ], "only the two enrolled w4r-canary nodes may be tested");
  const nodes = rows.map((row, index) => {
    assert.match(row.id, UUID);
    assert(isIP(row.address), "canary node must have an IP address");
    assert(Number.isInteger(row.revision) && row.revision > 0, "missing desired revision");
    return { id: row.id, name: row.name, role: row.node_class, address: row.address,
      revision: row.revision, lanes: selectedLanes(row, rows[1-index]) };
  });
  const keys = node => node.lanes.map(lane => `${lane.transport}:${lane.bind}:${lane.port}`).sort();
  assert.deepEqual(keys(nodes[0]), keys(nodes[1]), "management endpoints do not match");
  return nodes;
}

export function releasePointers(rows, version, assets) {
  const testing = rows.filter(row => row.testing === 1).sort((a, b) => a.architecture.localeCompare(b.architecture));
  const stable = rows.filter(row => row.active === 1).sort((a, b) => a.architecture.localeCompare(b.architecture));
  for (const track of [testing, stable]) {
    assert.deepEqual(track.map(row => row.architecture), Object.keys(TARGETS), "incomplete release track");
  }
  for (const row of testing) {
    assert.equal(row.version, version, "candidate is not on the testing track");
    assert.equal(row.sha256, assets[row.architecture], "testing digest differs from the immutable GitHub release");
    assert.match(row.inventory_sha256, DIGEST, "missing inventory digest");
  }
  const identity = row => ({ architecture: row.architecture, version: row.version,
    sha256: row.sha256, inventory_sha256: row.inventory_sha256 });
  return { testing: testing.map(identity), stable: stable.map(identity) };
}

export function snapshot(repo, cluster, version, assets) {
  const rows = queryD1(repo, "SELECT version, architecture, sha256, inventory_sha256, testing, active FROM bundle_releases WHERE testing=1 OR active=1");
  return { ...releasePointers(rows, version, assets), nodes: canaryScope(readCanaryNodes(repo, cluster)) };
}
