#!/usr/bin/env python3
"""Drain-first lane health monitor with passive kernel TCP degradation checks."""
import argparse
import asyncio
import json
import os
import signal
import time

from lb_health_lib import (
    CONCURRENCY,
    TIMEOUT,
    collect_tcp_health,
    established_counts,
    load_backends,
    load_groups,
    load_reverse_ports,
    probe,
    refresh_target,
    recycle_stuck_mgmt_sockets,
    recycle_stuck_sockets,
    summarize_lane,
    write_json_atomic,
)

CONF_DEFAULT = "/etc/tunnel-agent/lb-v2.conf"
MANIFEST_DEFAULT = "/etc/tunnel-agent/manifest.json"
OUT_DEFAULT = "/run/tunnel-lb-health"
DETAIL_OUT_DEFAULT = "/run/tunnel-lb-health.json"
INTERVAL = 10
PROBE_RETRY_SECONDS = 120
FAILS_BEFORE_REFRESH = 3
REFRESH_COOLDOWN = 300
DRAIN_SETTLE_SECONDS = 2.0


def build_lane_detail(port, ok, probe_ms, passive):
    healthy = bool(ok) and passive["tcp_ok"] and passive["degraded_sockets"] == 0
    return {
        "port": port,
        "healthy": healthy,
        "serving": healthy,
        "fallback": False,
        "probe_ok": bool(ok),
        "probe_ms": probe_ms,
        **{key: value for key, value in passive.items() if key != "port"},
    }


def mark_fallback_lanes(groups, by_port):
    for front, backs in groups:
        if any(by_port[port]["healthy"] for port in backs):
            continue
        need = min(2, len(backs))
        candidates = [
            by_port[port]
            for port in backs
            if not by_port[port]["healthy"]
            and by_port[port]["probe_ok"]
            and by_port[port]["tcp_ok"]
        ]
        candidates.sort(key=lambda detail: (
            detail["degraded_sockets"],
            -detail["connections"],
            detail["rto_ms"],
            detail["backoff"],
            detail["port"],
        ))
        for chosen in candidates[:need]:
            chosen["serving"] = True
            chosen["fallback"] = True
            chosen["fallback_group"] = front


async def probe_lanes(ports, semaphore, probe_hold):
    monotonic_now = time.monotonic()
    probe_ports = [port for port in ports if probe_hold.get(port, 0.0) <= monotonic_now]
    results = await asyncio.gather(*(probe(port, semaphore) for port in probe_ports))
    result_map = {port: (ok, elapsed_ms) for port, ok, elapsed_ms in results}
    for port, ok, _elapsed_ms in results:
        if ok:
            probe_hold.pop(port, None)
        else:
            probe_hold[port] = time.monotonic() + PROBE_RETRY_SECONDS
    for port in ports:
        result_map.setdefault(port, (0, int(TIMEOUT * 1000)))
    return result_map


def write_health_files(out_path, detail_out_path, details, started):
    temporary = out_path + ".tmp"
    with open(temporary, "w", encoding="utf-8") as fh:
        for detail in details:
            fh.write(f"{detail['port']} {1 if detail['serving'] else 0}\n")
    os.replace(temporary, out_path)
    write_json_atomic(
        detail_out_path,
        {
            "generated_at": int(started),
            "cycle_ms": int((time.time() - started) * 1000),
            "lanes_total": len(details),
            "lanes_healthy": sum(1 for detail in details if detail["healthy"]),
            "lanes_degraded": sum(
                1 for detail in details
                if detail["tcp_ok"] and detail["degraded_sockets"] > 0
            ),
            "lanes_no_backhaul": sum(1 for detail in details if not detail["tcp_ok"]),
            "lanes_probe_failed": sum(1 for detail in details if not detail["probe_ok"]),
            "lanes": details,
        },
    )


def log_lane_state(details, down_counts, state):
    for detail in details:
        port = detail["port"]
        if detail["healthy"]:
            down_counts.pop(port, None)
            state.pop(port, None)
            continue
        down_counts[port] = down_counts.get(port, 0) + 1
        if detail["fallback"]:
            key = f"fallback:{detail.get('fallback_group', '')}"
            if state.get(port) != key:
                state[port] = key
                print(
                    f"serving fallback lane {port} group={detail.get('fallback_group', '')} "
                    f"bad_sockets={detail['degraded_sockets']}/{detail['connections']} "
                    f"rto={detail['rto_ms']}ms",
                    flush=True,
                )
            continue
        reason = (
            "probe_failed" if not detail["probe_ok"]
            else "no_backhaul" if not detail["tcp_ok"]
            else "tcp_degraded"
        )
        if state.get(port) != reason:
            state[port] = reason
            print(
                f"lane {port} unhealthy reason={reason} rto={detail['rto_ms']}ms "
                f"backoff={detail['backoff']} notsent={detail['notsent']} "
                f"conns={detail['connections']} bad_sockets={detail['degraded_sockets']}",
                flush=True,
            )


async def refresh_idle_lanes(details, down_counts, last_kill, state, probe_hold):
    fallback_ports = {detail["port"] for detail in details if detail["fallback"]}
    pending = [
        detail["port"]
        for detail in details
        if detail["port"] not in fallback_ports
        and down_counts.get(detail["port"], 0) >= FAILS_BEFORE_REFRESH
        and time.time() - last_kill.get(detail["port"], 0) > REFRESH_COOLDOWN
    ]
    if not pending:
        return
    await asyncio.sleep(DRAIN_SETTLE_SECONDS)
    active = established_counts()
    for port in pending:
        count = active.get(port, 0)
        if count > 0:
            if state.get(port) != f"draining:{count}":
                print(f"draining down lane {port} active={count}", flush=True)
            state[port] = f"draining:{count}"
            continue
        target = refresh_target(port)
        if not target:
            continue
        try:
            os.kill(target, signal.SIGTERM)
        except ProcessLookupError:
            pass
        last_kill[port] = time.time()
        down_counts[port] = 0
        state[port] = "refreshed"
        probe_hold.pop(port, None)
        print(f"refreshing idle down lane {port} pid={target}", flush=True)


async def run_cycle(args, semaphore, monitor_state):
    started = time.time()
    ports = load_backends(args.conf)
    probe_map = await probe_lanes(ports, semaphore, monitor_state["probe_hold"])
    reverse_ports = load_reverse_ports(args.manifest)
    tcp_by_lane = collect_tcp_health(reverse_ports)
    if not args.dry_run:
        recycle_stuck_sockets(tcp_by_lane, monitor_state["dead_sockets"])
        recycle_stuck_mgmt_sockets(monitor_state["dead_mgmt_sockets"])
    details = [
        build_lane_detail(
            port,
            *probe_map[port],
            summarize_lane(port, tcp_by_lane.get(port, [])),
        )
        for port in ports
    ]
    mark_fallback_lanes(load_groups(args.conf), {detail["port"]: detail for detail in details})
    write_health_files(args.out, args.detail_out, details, started)
    log_lane_state(details, monitor_state["down_counts"], monitor_state["state"])
    if not args.dry_run:
        await refresh_idle_lanes(
            details,
            monitor_state["down_counts"],
            monitor_state["last_kill"],
            monitor_state["state"],
            monitor_state["probe_hold"],
        )


def new_monitor_state():
    return {
        "down_counts": {},
        "last_kill": {},
        "state": {},
        "probe_hold": {},
        "dead_sockets": {},
        "dead_mgmt_sockets": {},
    }


def print_once_summary(args):
    try:
        detail = json.load(open(args.detail_out, encoding="utf-8"))
        healthy = {lane["port"] for lane in detail["lanes"] if lane["healthy"]}
        groups = {
            front: sum(1 for port in backs if port in healthy)
            for front, backs in load_groups(args.conf)
        }
        print(
            f"healthy={detail['lanes_healthy']}/{detail['lanes_total']} "
            f"degraded={detail['lanes_degraded']} no_backhaul={detail['lanes_no_backhaul']} "
            f"probe_failed={detail['lanes_probe_failed']} groups={groups}",
            flush=True,
        )
    except Exception as exc:
        print(f"detail error: {exc}", flush=True)


async def run_monitor(args):
    semaphore = asyncio.Semaphore(CONCURRENCY)
    monitor_state = new_monitor_state()
    while True:
        await run_cycle(args, semaphore, monitor_state)
        if args.once:
            print_once_summary(args)
            return
        await asyncio.sleep(INTERVAL)


def parse_args():
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--conf", default=CONF_DEFAULT)
    parser.add_argument("--manifest", default=MANIFEST_DEFAULT)
    parser.add_argument("--out", default=OUT_DEFAULT)
    parser.add_argument("--detail-out", default=DETAIL_OUT_DEFAULT)
    return parser.parse_args()


if __name__ == "__main__":
    asyncio.run(run_monitor(parse_args()))
