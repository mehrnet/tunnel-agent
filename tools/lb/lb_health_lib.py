#!/usr/bin/env python3
"""Low-level TCP health probing, parsing, and socket recycling helpers."""
import asyncio
import json
import os
import re
import ssl
import subprocess
import time

TIMEOUT = 2.0
CONCURRENCY = 32
SNI = "gofuc7f.ir"
RTO_DEGRADED_MS = 1500
BACKOFF_DEGRADED = 2
DEAD_RTO_MS = 8000
DEAD_BACKOFF = 4
DEAD_SOCKET_GRACE = 15.0
MGMT_SERVER_PORTS = {42001, 45100, 45101, 45102, 45103, 45104}
SSL_CTX = ssl.create_default_context()


def load_groups(conf_path):
    groups = []
    with open(conf_path, "r", encoding="utf-8") as fh:
        for line in fh:
            parts = line.split()
            if len(parts) < 3 or parts[0].startswith("#"):
                continue
            groups.append((parts[0], [int(port) for port in parts[2:]]))
    return groups


def load_backends(conf_path):
    ports = set()
    for _front, backs in load_groups(conf_path):
        ports.update(backs)
    return sorted(ports)


def load_reverse_ports(manifest_path):
    try:
        with open(manifest_path, "r", encoding="utf-8") as fh:
            manifest = json.load(fh)
    except Exception:
        return {}
    mapping = {}
    for tunnel in manifest.get("tunnels", []):
        if tunnel.get("contract") != "wstunnel.server.v1":
            continue
        listener = tunnel.get("listener") or {}
        try:
            mapping[int(listener.get("port"))] = int(tunnel.get("fixed_reverse_port"))
        except Exception:
            continue
    return mapping


def parse_int(pattern, text, default=0):
    match = re.search(pattern, text)
    return int(match.group(1)) if match else default


def collect_tcp_health(reverse_ports):
    try:
        lines = subprocess.run(
            ["ss", "-tinp", "state", "established"],
            capture_output=True,
            text=True,
            timeout=5,
        ).stdout.splitlines()
    except Exception:
        return {}
    lanes = {}
    index = 0
    while index < len(lines):
        line = lines[index]
        index += 1
        if "wstunnel" not in line or index >= len(lines):
            continue
        detail = lines[index]
        index += 1
        parts = line.split()
        if len(parts) < 4:
            continue
        try:
            local_ip, local_port = parts[2].rsplit(":", 1)
            listener_port = int(local_port)
            remote_ip, remote_port = parts[3].rsplit(":", 1)
            remote_port = int(remote_port)
        except Exception:
            continue
        lane_port = reverse_ports.get(listener_port)
        if lane_port is None:
            continue
        entry = {
            "listener_port": listener_port,
            "local_ip": local_ip,
            "remote_ip": remote_ip,
            "remote_port": remote_port,
            "rto_ms": parse_int(r"rto:(\d+)", detail),
            "backoff": parse_int(r"backoff:(\d+)", detail),
            "unacked": parse_int(r"unacked:(\d+)", detail),
            "notsent": parse_int(r"notsent:(\d+)", detail),
            "retrans_bytes": parse_int(r"bytes_retrans:(\d+)", detail),
            "cwnd": parse_int(r"cwnd:(\d+)", detail),
            "rtt_ms": parse_int(r"rtt:(\d+)", detail),
        }
        entry["degraded"] = (
            entry["rto_ms"] >= RTO_DEGRADED_MS
            or entry["backoff"] >= BACKOFF_DEGRADED
            or entry["notsent"] > 0
        )
        lanes.setdefault(lane_port, []).append(entry)
    return lanes


def summarize_lane(port, sockets):
    if not sockets:
        return {
            "port": port, "tcp_ok": False, "connections": 0,
            "degraded_sockets": 0, "rto_ms": 0, "backoff": 0,
            "unacked": 0, "notsent": 0, "retrans_bytes": 0,
            "rtt_ms": 0, "remote_ips": [],
        }
    worst = max(sockets, key=lambda s: (s["rto_ms"], s["backoff"], s["notsent"], s["retrans_bytes"]))
    return {
        "port": port,
        "tcp_ok": True,
        "connections": len(sockets),
        "degraded_sockets": sum(1 for s in sockets if s["degraded"]),
        "rto_ms": worst["rto_ms"],
        "backoff": worst["backoff"],
        "unacked": worst["unacked"],
        "notsent": worst["notsent"],
        "retrans_bytes": worst["retrans_bytes"],
        "rtt_ms": worst["rtt_ms"],
        "remote_ips": sorted({s["remote_ip"] for s in sockets}),
    }


async def probe(port, semaphore):
    async with semaphore:
        started = time.monotonic()
        writer = None
        ok = 0
        try:
            _reader, writer = await asyncio.wait_for(
                asyncio.open_connection("127.0.0.1", port, ssl=SSL_CTX, server_hostname=SNI),
                TIMEOUT,
            )
            ok = 1
        except Exception:
            ok = 0
        finally:
            if writer is not None:
                try:
                    writer.close()
                except Exception:
                    pass
        return port, ok, int((time.monotonic() - started) * 1000)


def listener_pid(port, bind="127.0.0.1"):
    try:
        output = subprocess.run(["ss", "-lntp"], capture_output=True, text=True, timeout=3).stdout
    except Exception:
        return None
    pattern = re.compile(re.escape(bind) + r":" + str(port) + r"\s.*pid=(\d+)")
    for line in output.splitlines():
        match = pattern.search(line)
        if match:
            return int(match.group(1))
    return None


def process_comm(pid):
    try:
        with open(f"/proc/{pid}/comm", "r", encoding="utf-8") as fh:
            return fh.read().strip()
    except Exception:
        return ""


def established_counts():
    try:
        output = subprocess.run(
            ["ss", "-tn", "state", "established"],
            capture_output=True,
            text=True,
            timeout=3,
        ).stdout
    except Exception:
        return {}
    counts = {}
    pattern = re.compile(r"127\.0\.0\.1:(\d+)\s")
    for line in output.splitlines()[1:]:
        match = pattern.search(line)
        if match:
            port = int(match.group(1))
            counts[port] = counts.get(port, 0) + 1
    return counts


def refresh_target(port):
    pid = listener_pid(port)
    if not pid:
        return None
    return pid if process_comm(pid) == "wstunnel" else None


def write_json_atomic(path, payload):
    temporary = path + ".tmp"
    with open(temporary, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, separators=(",", ":"))
        fh.write("\n")
    os.replace(temporary, path)


def recycle_stuck_sockets(tcp_by_lane, dead_sockets):
    now = time.monotonic()
    current = set()
    for lane_port, sockets in tcp_by_lane.items():
        for sock in sockets:
            if not (
                sock["rto_ms"] >= DEAD_RTO_MS
                and sock["backoff"] >= DEAD_BACKOFF
                and (sock["notsent"] > 0 or sock["unacked"] > 0)
            ):
                continue
            key = (sock["listener_port"], sock["remote_ip"], sock["remote_port"])
            current.add(key)
            first_seen = dead_sockets.setdefault(key, now)
            if now - first_seen < DEAD_SOCKET_GRACE:
                continue
            try:
                kill_result = subprocess.run(
                    [
                        "ss", "-K",
                        "src", sock["local_ip"], "sport", "=", str(sock["listener_port"]),
                        "dst", sock["remote_ip"], "dport", "=", str(sock["remote_port"]),
                    ],
                    capture_output=True,
                    text=True,
                    timeout=3,
                )
                if kill_result.returncode == 0:
                    print(
                        f"recycled stuck reverse socket lane={lane_port} "
                        f"peer={sock['remote_ip']}:{sock['remote_port']} "
                        f"rto={sock['rto_ms']}ms backoff={sock['backoff']} "
                        f"notsent={sock['notsent']}",
                        flush=True,
                    )
            except Exception:
                pass
            dead_sockets.pop(key, None)
    for key in list(dead_sockets):
        if key not in current:
            dead_sockets.pop(key, None)


def recycle_stuck_mgmt_sockets(dead_sockets):
    try:
        lines = subprocess.run(
            ["ss", "-tinp", "state", "established"],
            capture_output=True,
            text=True,
            timeout=5,
        ).stdout.splitlines()
    except Exception:
        return
    now = time.monotonic()
    current = set()
    index = 0
    while index < len(lines):
        line = lines[index]
        index += 1
        if "hpnsshd-session" not in line or index >= len(lines):
            continue
        detail = lines[index]
        index += 1
        parts = line.split()
        if len(parts) < 4:
            continue
        try:
            local_ip, local_port = parts[2].rsplit(":", 1)
            local_port = int(local_port)
            remote_ip, remote_port = parts[3].rsplit(":", 1)
            remote_port = int(remote_port)
        except Exception:
            continue
        if local_port not in MGMT_SERVER_PORTS or remote_ip == "127.0.0.1":
            continue
        rto = parse_int(r"rto:(\d+)", detail)
        backoff = parse_int(r"backoff:(\d+)", detail)
        unacked = parse_int(r"unacked:(\d+)", detail)
        notsent = parse_int(r"notsent:(\d+)", detail)
        if not (rto >= DEAD_RTO_MS and backoff >= DEAD_BACKOFF and (notsent > 0 or unacked > 0)):
            continue
        key = (local_ip, local_port, remote_ip, remote_port)
        current.add(key)
        first_seen = dead_sockets.setdefault(key, now)
        if now - first_seen < DEAD_SOCKET_GRACE:
            continue
        try:
            kill_result = subprocess.run(
                [
                    "ss", "-K", "src", local_ip, "sport", "=", str(local_port),
                    "dst", remote_ip, "dport", "=", str(remote_port),
                ],
                capture_output=True,
                text=True,
                timeout=3,
            )
            if kill_result.returncode == 0:
                print(
                    f"recycled stuck management socket local=:{local_port} "
                    f"peer={remote_ip}:{remote_port} rto={rto}ms backoff={backoff} "
                    f"notsent={notsent}",
                    flush=True,
                )
        except Exception:
            pass
        dead_sockets.pop(key, None)
    for key in list(dead_sockets):
        if key not in current:
            dead_sockets.pop(key, None)
