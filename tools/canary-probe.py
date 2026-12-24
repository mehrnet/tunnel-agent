#!/usr/bin/env python3
"""Read-only on-node smoke probe. Input is JSON; stdout never contains manifests or keys."""

import base64
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

ROOT = Path("/opt/tunnel-agent")
ETC = Path("/etc/tunnel-agent")
AGENT = ROOT / "current/bin/tunnel-agent"
LIMIT = 1024 * 1024
UNIT = "tunnel-agent.service"
UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
SHA256 = re.compile(r"[a-f0-9]{64}")
# Separate the expected upgrade handoff from any later restart or failed start.
UNIT_STARTED = "39f53479d3a045ac8e11786248231fbf"
UNIT_RESTART = "5eb03494b6584870a536b337290809b3"
UNIT_START_FAILED = "be02cf6855d2428ba40df7e9d022f03d"
UNIT_FAILURE_RESULT = "d9b373ed55a64feb8242e02dbe79a49c"
BOOT_ID = Path("/proc/sys/kernel/random/boot_id")
POLL_SECONDS = 2
SERVICE_FIELDS = ("ActiveState", "SubState", "Result", "MainPID", "InvocationID",
                  "NRestarts", "ExecMainStartTimestampMonotonic")


def require(ok, message):
    if not ok:
        raise ValueError(message)


def get_request():
    raw = sys.stdin.buffer.read(16_385)
    require(len(raw) <= 16_384, "oversized request")
    req = json.loads(raw)
    for key in ("id", "cluster"):
        require(UUID.fullmatch(req[key]), f"invalid {key}")
    require(req["role"] in ("domestic", "foreign"), "invalid node scope")
    require(type(req["revision"]) is int and req["revision"] > 0, "invalid revision")
    require(type(req["upgrade_started_at"]) is int and 0 < req["upgrade_started_at"] <= time.time(),
            "invalid rollout start time")
    require(type(req["observe_seconds"]) is int and 10 <= req["observe_seconds"] <= 600,
            "observation window must be 10 to 600 seconds")
    release = req["release"]
    require(release["architecture"] == "amd64", "expected the AMD64 canary bundle")
    require(re.fullmatch(r"v(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.[0-9]", release["version"]), "invalid version")
    for digest in ("sha256", "inventory_sha256"):
        require(SHA256.fullmatch(release[digest]), "invalid release digest")
    for lane in req["lanes"]:
        require(lane["bind"] in ("127.0.0.1", "::1"), "only loopback is allowed")
        require(type(lane["port"]) is int and 1024 <= lane["port"] <= 65535, "invalid lane port")
    require(sorted(lane["transport"] for lane in req["lanes"]) ==
            ["hpnssh", "rathole", "wstunnel"], "expected three management lanes")
    return req


def command(args, timeout=8, **kwargs):
    result = subprocess.run(args, capture_output=True, timeout=timeout, **kwargs)
    require(result.returncode == 0, f"{Path(args[0]).name} failed with status {result.returncode}")
    return result.stdout.decode("utf-8").strip()


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def service_sample():
    props = dict(line.split("=", 1) for line in command(
        ["systemctl", "show", UNIT] + [f"--property={field}" for field in SERVICE_FIELDS]).splitlines())
    require((props["ActiveState"], props["SubState"], props["Result"]) == ("active", "running", "success"),
            "agent service is not active and running successfully")
    pid, restarts, started = (int(props[field]) for field in
                              ("MainPID", "NRestarts", "ExecMainStartTimestampMonotonic"))
    require(pid > 0 and restarts >= 0 and started > 0, "missing service uptime properties")
    require(re.fullmatch(r"[0-9a-f]{32}", props["InvocationID"]) and int(props["InvocationID"], 16),
            "missing systemd invocation ID")
    return {"pid": pid, "restarts": restarts, "start_monotonic_us": started,
            "invocation": props["InvocationID"], "boot": BOOT_ID.read_text().strip().replace("-", "")}


def unit_journal(since, *filters, fields, limit):
    raw = command(["journalctl", "--quiet", "--no-pager", "--boot=0", "--since", f"@{since}",
                   "--output=json", "--output-fields=" + fields, "--lines", str(limit), *filters],
                  timeout=20)
    return [json.loads(line) for line in raw.splitlines()]


def verify_handoff(activation, lifecycle, service):
    require(len(activation) == 1, "expected one matching upgrade log; history is missing or ambiguous")
    event = activation[0]
    require(event["_BOOT_ID"] == service["boot"] and
            event["_SYSTEMD_INVOCATION_ID"] != service["invocation"] and
            re.fullmatch(r"[a-f0-9]{32}", event["_SYSTEMD_INVOCATION_ID"]),
            "upgrade was not logged by the previous invocation on this boot")
    activated = int(event["__MONOTONIC_TIMESTAMP"])
    require(0 < activated < service["start_monotonic_us"], "active process does not follow the upgrade")
    same_boot = [item for item in lifecycle if item["_BOOT_ID"] == service["boot"] and
                 int(item["__MONOTONIC_TIMESTAMP"]) >= activated]
    require([item["MESSAGE_ID"] for item in same_boot] == [UNIT_RESTART, UNIT_STARTED],
            "expected only the upgrade restart and one successful service start")
    started = int(same_boot[-1]["__MONOTONIC_TIMESTAMP"])
    require(started >= service["start_monotonic_us"], "journal start does not match the running service")
    return {"activated_at_us": int(event["__REALTIME_TIMESTAMP"]), "expected_restarts": 1}


def check_upgrade_history(req, service):
    upgrade = "foreign" if req["role"] == "foreign" else "seeded"
    version = re.escape(req["release"]["version"])
    activation = unit_journal(
        req["upgrade_started_at"], f"_SYSTEMD_UNIT={UNIT}", "_COMM=tunnel-agent",
        "--grep", rf"^activated {upgrade} bundle version={version}; restarting agent$",
        fields="_BOOT_ID,_SYSTEMD_INVOCATION_ID", limit=2)
    require(len(activation) == 1, "expected one matching upgrade log; history is missing or ambiguous")
    lifecycle = unit_journal(
        int(activation[0]["__REALTIME_TIMESTAMP"]) // 1_000_000, "_PID=1", f"UNIT={UNIT}",
        *(f"MESSAGE_ID={value}" for value in (UNIT_RESTART, UNIT_STARTED, UNIT_START_FAILED, UNIT_FAILURE_RESULT)),
        fields="_BOOT_ID,MESSAGE_ID", limit=8)
    return verify_handoff(activation, lifecycle, service)


def check_running_image(req, initial):
    sample = service_sample()
    require(sample == initial, "agent restarted, rebooted, or changed invocation during the smoke probe")
    exe = Path(f"/proc/{sample['pid']}/exe").resolve(strict=True)
    expected = ROOT / "releases" / req["release"]["version"]
    require((ROOT / "current").resolve() == expected and exe == expected / "bin/tunnel-agent",
            "active release or running executable changed during the smoke probe")


def observe_uptime(req, initial, result):
    started = time.monotonic()
    deadline = started + req["observe_seconds"]
    uptime = result["uptime"]
    while True:
        check_running_image(req, initial)
        uptime["samples"] += 1
        now = time.monotonic()
        uptime["observed_ms"] = int((now - started) * 1000)
        if now >= deadline:
            uptime["process_uptime_ms"] = time.monotonic_ns() // 1_000_000 - initial["start_monotonic_us"] // 1000
            return
        time.sleep(min(POLL_SECONDS, deadline - now))


def verify_local_lanes(req):
    spec = json.loads((ETC / "manifest.json").read_bytes())["agent"]
    active = sorted((lane for lane in spec["lanes"] if lane.get("enabled", True)),
                    key=lambda lane: lane["priority"])[:spec.get("max_active_lanes", 1)]
    lanes = {lane["transport"]: lane["listener"] for lane in active}
    expected = {lane["transport"]: {"bind": lane["bind"], "port": lane["port"]} for lane in req["lanes"]}
    require(lanes == expected, "requested lanes differ from the active local manifest")


def verify_running(req, pid):
    require(os.uname().machine == "x86_64", "host is not the expected AMD64 canary")
    release = req["release"]
    current = ROOT / "current"
    require(current.resolve() == ROOT / "releases" / release["version"], "active release symlink does not match candidate")
    require((ETC / "node-id").read_text().strip() == req["id"], "node identity mismatch")
    require(int((ROOT / "state/document-revision").read_text()) == req["revision"], "desired revision has not been applied")
    verify_local_lanes(req)
    offline = b"--offline" in Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
    require(offline == (req["role"] == "domestic"), "unexpected agent control mode")
    exe = Path(f"/proc/{pid}/exe")
    require(command([str(exe), "--version"]) == "tunnel-agent " + release["version"], "running binary version mismatch")
    require(exe.resolve() == AGENT.resolve(), "running binary is not from current bundle")
    index = (current / "bundle-index.json").read_bytes()
    require(digest(index) == release["inventory_sha256"], "installed inventory digest mismatch")
    inventory = json.loads(index)
    require((inventory["version"], inventory["architecture"]) ==
            (release["version"], release["architecture"]), "installed inventory identity mismatch")
    entry = next(entry for entry in inventory["files"] if entry["path"] == "bin/tunnel-agent")
    with exe.open("rb") as stream:
        require(hashlib.file_digest(stream, "sha256").hexdigest() == entry["sha256"], "running executable digest mismatch")
    return inventory


def get(lane, path, limit):
    started = time.monotonic()
    connection = http.client.HTTPConnection(lane["bind"], lane["port"], timeout=6)
    try:
        connection.request("GET", path, headers={"Connection": "close"})
        response = connection.getresponse()
        require(response.status == 200, f"{path.split('/')[2]} returned HTTP {response.status}")
        body = response.read(limit + 1)
        require(len(body) <= limit, "oversized relay response")
        require(time.monotonic() - started <= 8, "relay response exceeded time budget")
        return body
    finally:
        connection.close()


def base64url(value):
    return base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)


def verify_release(raw, req):
    outer = json.loads(raw)
    payload, signature = base64url(outer["p"]), base64url(outer["s"])
    key = base64.b64decode(req["signing_key"], validate=True)
    require(len(key) == 32 and len(signature) == 64, "invalid release key or signature")
    with tempfile.TemporaryDirectory(prefix="tunnel-canary-") as folder:
        temp = Path(folder)
        (temp / "key").write_bytes(bytes.fromhex("302a300506032b6570032100") + key)
        (temp / "payload").write_bytes(payload)
        (temp / "signature").write_bytes(signature)
        command(["openssl", "pkeyutl", "-verify", "-pubin", "-keyform", "DER",
                 "-inkey", str(temp / "key"), "-rawin", "-in", str(temp / "payload"),
                 "-sigfile", str(temp / "signature")])
    release = req["release"]
    expected = {"v": 1, "a": release["architecture"], "b": release["version"],
                "h": release["sha256"], "i": release["inventory_sha256"]}
    require(json.loads(payload) == expected, "signed release differs from the candidate")


def verify_lane(req, lane, entry):
    started = time.monotonic()
    raw = get(lane, "/v1/relay/" + req["id"], 512 * 1024)
    verified = command([str(AGENT), "verify-relay-document"], input=raw)
    expected = f"verified relay document cluster={req['cluster']} node={req['id']} revision={req['revision']}"
    require(verified == expected, "signed relay document does not match the desired revision")
    verify_release(get(lane, "/v1/release", 16_384), req)
    require(digest(get(lane, "/v1/index", LIMIT)) == req["release"]["inventory_sha256"], "relayed inventory digest mismatch")
    blob = get(lane, "/v1/blob/" + entry["sha256"], entry["bytes"])
    require(len(blob) == entry["bytes"] and digest(blob) == entry["sha256"], "relayed bundle blob digest mismatch")
    return {"transport": lane["transport"], "port": lane["port"], "revision": req["revision"],
            "blob_bytes": len(blob), "elapsed_ms": round((time.monotonic() - started) * 1000)}


def probe(req, result):
    service = service_sample()
    result["running_pid"] = service["pid"]
    inventory = verify_running(req, service["pid"])
    result["version"] = req["release"]["version"]
    result["revision"] = req["revision"]
    result["uptime"] = {"invocation": service["invocation"], "systemd_restart_counter": service["restarts"],
                        "requested_seconds": req["observe_seconds"], "samples": 0, "observed_ms": 0}
    result["uptime"].update(check_upgrade_history(req, service))
    if req["role"] == "domestic":
        entry = next(entry for entry in inventory["files"] if entry["path"] == "bundle.json")
        require(type(entry["bytes"]) is int and 0 < entry["bytes"] <= LIMIT and
                SHA256.fullmatch(entry["sha256"]), "missing small bundle fixture")
        for lane in req["lanes"]:
            try:
                result["lanes"].append(verify_lane(req, lane, entry))
            except (ValueError, OSError, StopIteration, KeyError, TypeError, http.client.HTTPException, subprocess.TimeoutExpired) as error:
                result["errors"].append(f"{lane['transport']}:{lane['port']}: {error}")
    observe_uptime(req, service, result)
    verify_running(req, service["pid"])
    check_running_image(req, service)
    result["uptime"]["unexpected_restarts"] = 0


def main():
    result = {"lanes": [], "errors": []}
    try:
        probe(get_request(), result)
    except (ValueError, OSError, StopIteration, KeyError, TypeError, subprocess.TimeoutExpired) as error:
        result["errors"].append(str(error))
    print(json.dumps(result))
    return int(bool(result["errors"]))


if __name__ == "__main__":
    sys.exit(main())
