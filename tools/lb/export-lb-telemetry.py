#!/usr/bin/env python3
"""Export compact LB, passive-health, and soak telemetry to file and journald."""
import json
import os
import socket
import syslog
import time

OUT = "/run/tunnel-lb-telemetry.json"
STALE_SECONDS = 180


def load_json(path):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return None


def fresh_snapshot(snapshot, now):
    if not snapshot:
        return None
    try:
        sampled = int(snapshot.get("generated_at", 0))
    except Exception:
        return None
    return snapshot if sampled > 0 and now - sampled <= STALE_SECONDS else None


def lb_summary(lb_snapshot):
    if not lb_snapshot:
        return None
    groups = lb_snapshot.get("groups") or []
    backends = [backend for group in groups for backend in (group.get("backends") or [])]
    return {
        "active_sessions": lb_snapshot.get("active_sessions", 0),
        "half_closed_sessions": lb_snapshot.get("half_closed_sessions", 0),
        "total_sessions": lb_snapshot.get("total_sessions", 0),
        "closed_sessions": lb_snapshot.get("closed_sessions", 0),
        "connect_failures": lb_snapshot.get("connect_failures", 0),
        "bytes_client_to_backend": lb_snapshot.get("bytes_client_to_backend", 0),
        "bytes_backend_to_client": lb_snapshot.get("bytes_backend_to_client", 0),
        "recent_closed_duration_ms": lb_snapshot.get("recent_closed_duration_ms") or {},
        "close_reasons": lb_snapshot.get("close_reasons") or {},
        "groups_total": len(groups),
        "lanes_total": len(backends),
        "lanes_active": sum(1 for backend in backends if backend.get("active", 0) > 0),
        "lanes_multiple_active": sum(1 for backend in backends if backend.get("active", 0) > 1),
        "backend_resets": sum(int(backend.get("resets", 0)) for backend in backends),
        "backend_connect_failures": sum(
            int(backend.get("connect_fail", 0)) for backend in backends
        ),
    }


def health_summary(health_snapshot):
    if not health_snapshot:
        return None
    lanes = health_snapshot.get("lanes") or []
    return {
        "lanes_total": health_snapshot.get("lanes_total", len(lanes)),
        "lanes_healthy": health_snapshot.get("lanes_healthy", 0),
        "lanes_serving": sum(1 for lane in lanes if lane.get("serving")),
        "lanes_fallback": sum(1 for lane in lanes if lane.get("fallback")),
        "lanes_degraded": health_snapshot.get("lanes_degraded", 0),
        "lanes_no_backhaul": health_snapshot.get("lanes_no_backhaul", 0),
        "lanes_probe_failed": health_snapshot.get("lanes_probe_failed", 0),
        "degraded_sockets": sum(int(lane.get("degraded_sockets", 0)) for lane in lanes),
        "worst_rto_ms": max((int(lane.get("rto_ms", 0)) for lane in lanes), default=0),
        "worst_backoff": max((int(lane.get("backoff", 0)) for lane in lanes), default=0),
        "unsent_bytes": sum(int(lane.get("notsent", 0)) for lane in lanes),
        "cycle_ms": health_snapshot.get("cycle_ms", 0),
    }


def soak_summary(soak_snapshot):
    if not soak_snapshot:
        return None
    return {
        "uptime_sec": soak_snapshot.get("uptime_sec", 0),
        "streams_configured": soak_snapshot.get("streams_configured", 0),
        "active_sessions": soak_snapshot.get("active_sessions", 0),
        "total_connections": soak_snapshot.get("total_connections", 0),
        "completed_requests": soak_snapshot.get("completed_requests", 0),
        "disconnects": soak_snapshot.get("disconnects", 0),
        "handshake_errors": soak_snapshot.get("handshake_errors", 0),
        "recent_session_duration_sec": soak_snapshot.get("recent_session_duration_sec") or {},
    }


def load_lb_snapshot(now):
    for path in ("/run/tunnel-lb-stats-v3.json", "/run/tunnel-lb-stats.json"):
        snapshot = fresh_snapshot(load_json(path), now)
        if snapshot:
            return snapshot
    return None


def main():
    now = int(time.time())
    payload = {
        "sampled_at": now,
        "hostname": socket.gethostname(),
        "lb": lb_summary(load_lb_snapshot(now)),
        "health": health_summary(
            fresh_snapshot(load_json("/run/tunnel-lb-health.json"), now)
        ),
        "soak": soak_summary(fresh_snapshot(load_json("/run/tunnel-lb-soak.json"), now)),
    }
    line = json.dumps(payload, separators=(",", ":"), sort_keys=True)
    temporary = OUT + ".tmp"
    with open(temporary, "w", encoding="utf-8") as fh:
        fh.write(line + "\n")
    os.replace(temporary, OUT)
    syslog.openlog("tunnel-lb-telemetry", syslog.LOG_PID, syslog.LOG_INFO)
    syslog.syslog(line)


if __name__ == "__main__":
    main()
