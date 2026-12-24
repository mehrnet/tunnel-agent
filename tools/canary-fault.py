#!/usr/bin/env python3
"""Apply one bounded IPv4 loopback fault on the W4R domestic testing node."""

import errno
import fcntl
import http.client
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys

ETC = Path("/etc/tunnel-agent")
ROOT = Path("/opt/tunnel-agent")
UNIT = "tunnel-agent.service"
PREFIX = "ta-canary-mgmt-"
LOCK = "/run/lock/tunnel-canary-fault.lock"
TRANSPORTS = {"hpnssh", "wstunnel", "rathole"}


def require(ok, message):
    if not ok:
        raise ValueError(message)


def execute(args, *, payload=None, checked=True):
    result = subprocess.run(args, input=payload, capture_output=True, timeout=8)
    if checked:
        require(result.returncode == 0, f"{Path(args[0]).name} failed (exit {result.returncode})")
    return result


def request():
    raw = sys.stdin.buffer.read(8193)
    require(len(raw) <= 8192, "oversized fault request")
    req = json.loads(raw)
    require(re.fullmatch(r"[a-f0-9-]{36}", req["node"]) and
            re.fullmatch(r"[a-f0-9-]{36}", req["cluster"]), "invalid node or cluster")
    require(req["node"] == (ETC / "node-id").read_text().strip(), "unexpected on-node identity")
    require(re.fullmatch(r"v(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.\d", req["version"]), "invalid release")
    require(req["action"] in ("state", "block", "clear"), "invalid fault action")
    require(re.fullmatch(r"[a-f0-9]{12}", req["nonce"]), "invalid fault identifier")
    require(type(req["lease"]) is int and 60 <= req["lease"] <= 240, "unsafe fault lease")
    lanes = req["lanes"]
    require(set(lanes) == TRANSPORTS and len(set(lanes.values())) == 3 and all(
        type(port) is int and 1024 <= port <= 65535 for port in lanes.values()), "invalid fault ports")
    blocked = req["blocked"]
    require(isinstance(blocked, list) and len(set(blocked)) == len(blocked) <= 2 and
            set(blocked) <= TRANSPORTS, "a fault must leave at least one management lane")
    return req


def verify_manifest(req):
    manifest = json.loads((ETC / "manifest.json").read_bytes())
    require(manifest["node_scope"] == "domestic" and not manifest.get("tunnels") and
            not manifest.get("public_ingress") and not manifest.get("probe_job"), "canary hosts cannot carry customer fixtures during a fault")
    spec = manifest["agent"]
    active = sorted((lane for lane in spec["lanes"] if lane.get("enabled", True)),
                    key=lambda lane: lane["priority"])[:spec.get("max_active_lanes", 1)]
    listeners = {lane["transport"]: lane["listener"]["port"] for lane in active if
                 lane["role"] == "server" and lane["listener"]["bind"] == "127.0.0.1"}
    require(len(active) == 3 and listeners == req["lanes"], "fault ports differ from active domestic management lanes")
    sources = {f"http://127.0.0.1:{port}" for port in listeners.values()}
    fallback = spec.get("bundle_seed")
    require(fallback is None or fallback["source"] in sources, "unmeasured fallback path")


def rule(req):
    ports = ",".join(str(req["lanes"][kind]) for kind in sorted(req["blocked"]))
    return ["OUTPUT", "-o", "lo", "-s", "127.0.0.1/32", "-d", "127.0.0.1/32", "-p", "tcp",
            "-m", "multiport", "--dports", ports, "-m", "comment", "--comment", PREFIX + req["nonce"],
            "-j", "REJECT", "--reject-with", "tcp-reset"]


def change_fault(req, iptables):
    ipt = [iptables, "-w", "4"]
    firewall_rule = rule(req)
    name = PREFIX + req["nonce"]
    delete = [*ipt, "-D", *firewall_rule]
    require(req["blocked"], "cannot apply or remove an empty fault")
    present = lambda: name.encode() in execute([*ipt, "-S", "OUTPUT"]).stdout
    with open(LOCK, "a", encoding="ascii") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if req["action"] == "clear":
            if present():
                execute(delete, checked=False)
            require(not present(), "temporary fault rule could not be removed")
            execute(["systemctl", "stop", name + ".timer"], checked=False)
            return
        verify_manifest(req)
        output = execute([*ipt, "-S", "OUTPUT"]).stdout
        require(PREFIX.encode() not in output, "another management fault is active")
        execute(["systemd-run", "--quiet", "--unit=" + name, f"--on-active={req['lease']}s",
                 "--timer-property=AccuracySec=1s", *delete])
        execute(["systemctl", "is-active", "--quiet", name + ".timer"])
        execute([*ipt, "-I", "OUTPUT", "1", *firewall_rule[1:]])


def relay_revision(node, cluster, port):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request("GET", "/v1/relay/" + node, headers={"Connection": "close"})
        response = conn.getresponse()
        require(response.status == 200, f"relay HTTP {response.status}")
        data = response.read(512 * 1024 + 1)
    finally:
        conn.close()
    require(len(data) <= 512 * 1024, "oversized relay reply")
    verified = execute([str(ROOT / "current/bin/tunnel-agent"), "verify-relay-document"], payload=data).stdout
    prefix = f"verified relay document cluster={cluster} node={node} revision=".encode()
    require(verified.startswith(prefix), "signed configuration has a different identity")
    return int(verified[len(prefix):])


def path_state(req):
    verify_manifest(req)
    results = {}
    for kind, port in req["lanes"].items():
        if kind not in req["blocked"]:
            results[kind] = relay_revision(req["node"], req["cluster"], port)
            continue
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=3):
                raise ValueError(f"{kind} is still reachable")
        except OSError as error:
            require(error.errno in (errno.ECONNREFUSED, errno.ECONNRESET), f"{kind} did not reject the test request")
        results[kind] = None
    return {"paths": results, "applied": int((ROOT / "state/document-revision").read_text())}


def main():
    try:
        req = request()
        iptables = shutil.which("iptables")
        require(os.geteuid() == 0 and iptables, "fault probe requires root and IPv4 iptables")
        if req["action"] == "state":
            print(json.dumps(path_state(req)))
        else:
            change_fault(req, iptables)
            print(json.dumps({"action": req["action"], "nonce": req["nonce"]}))
    except (OSError, ValueError, KeyError, TypeError, http.client.HTTPException, subprocess.TimeoutExpired) as error:
        print(json.dumps({"error": str(error)}))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
