#!/usr/bin/env python3
import asyncio
import json
import os
import ssl
import time

OUT = "/run/tunnel-lb-soak.json"
INTERVAL = 10.0
STREAMS_PER_TARGET = 6
TARGETS = [
    ("mbn1-31000", "87.107.40.52", 31000, "gofuc7f.ir"),
    ("mbn1-31010", "87.107.40.52", 31010, "gofuc7f.ir"),
    ("mbn1-31020", "87.107.40.52", 31020, "gofuc7f.ir"),
    ("mbn1-31034", "87.107.40.52", 31034, "gofuc7f.ir"),
    ("mbn1-31200", "87.107.40.52", 31200, "gofuc7f.ir"),
    ("rsp2-32011", "94.183.180.181", 32011, "gofuc7f.ir"),
    ("rsp2-32100", "94.183.180.181", 32100, "gofuc7f.ir"),
    ("rsp2-31011", "94.183.180.181", 31011, "gofuc7f.ir"),
    ("rsp3-31000", "94.183.180.93", 31000, "gofuc7f.ir"),
    ("rsp3-31200", "94.183.180.93", 31200, "gofuc7f.ir"),
    ("rsp3-31010", "94.183.180.93", 31010, "gofuc7f.ir"),
    ("rsp3-31330", "94.183.180.93", 31330, "gofuc7f.ir"),
    ("rsp3-32102", "94.183.180.93", 32102, "gofuc7f.ir"),
]

CTX = ssl.create_default_context()
STARTED = time.time()
TARGET_STATS = {}
for name, _, _, _ in TARGETS:
    TARGET_STATS[name] = {
        "connected": 0,
        "total_connections": 0,
        "disconnects": 0,
        "handshake_errors": 0,
        "requests": 0,
        "bytes_tx": 0,
        "bytes_rx": 0,
        "reasons": {},
    }
DURATION_RING = []
MAX_DURATION_RING = 2048


def add_reason(name, reason):
    stats = TARGET_STATS[name]
    stats["reasons"][reason] = stats["reasons"].get(reason, 0) + 1


def percentile(values, q):
    if not values:
        return 0
    s = sorted(values)
    return s[min(len(s) - 1, int(len(s) * q))]


async def read_response(reader, writer):
    buf = bytearray()
    while True:
        chunk = await asyncio.wait_for(reader.read(4096), 6.0)
        if not chunk:
            raise ConnectionError("eof")
        buf.extend(chunk)
        marker = buf.find(b"\r\n\r\n")
        if marker >= 0:
            head = bytes(buf[:marker])
            body = buf[marker + 4:]
            break
    text = head.decode("latin1", errors="replace").split("\r\n")
    headers = {}
    for line in text[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            headers[k.strip().lower()] = v.strip()
    clen = int(headers.get("content-length", "0") or 0)
    while len(body) < clen:
        chunk = await asyncio.wait_for(reader.read(clen - len(body)), 6.0)
        if not chunk:
            raise ConnectionError("eof_body")
        body += chunk
    if "transfer-encoding" in headers and "chunked" in headers["transfer-encoding"].lower():
        # not expected for current 404 responses
        pass
    return len(head), len(body[:clen])


async def stream_worker(name, host, port, sni):
    stats = TARGET_STATS[name]
    while True:
        writer = None
        reader = None
        session_start = time.time()
        try:
            stats["total_connections"] += 1
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(host, port, ssl=CTX, server_hostname=sni),
                8.0,
            )
            stats["connected"] += 1
            req = (
                f"GET / HTTP/1.1\r\nHost: {sni}\r\nConnection: keep-alive\r\n\r\n"
            ).encode()
            while True:
                writer.write(req)
                stats["bytes_tx"] += len(req)
                await asyncio.wait_for(writer.drain(), 6.0)
                head_len, body_len = await read_response(reader, writer)
                stats["bytes_rx"] += head_len + body_len
                stats["requests"] += 1
                await asyncio.sleep(INTERVAL)
        except Exception as exc:
            stats["connected"] = max(0, stats["connected"] - 1)
            stats["disconnects"] += 1
            reason = type(exc).__name__
            if isinstance(exc, ConnectionError) and "eof" in str(exc):
                reason = "eof"
            elif isinstance(exc, asyncio.TimeoutError):
                reason = "timeout"
            elif isinstance(exc, ssl.SSLError):
                reason = "tls"
            add_reason(name, reason)
            DURATION_RING.append(max(0, time.time() - session_start))
            if len(DURATION_RING) > MAX_DURATION_RING:
                del DURATION_RING[: len(DURATION_RING) - MAX_DURATION_RING]
            try:
                if writer is not None:
                    writer.close()
            except Exception:
                pass
            await asyncio.sleep(2.0)


def snapshot():
    total_connected = sum(s["connected"] for s in TARGET_STATS.values())
    total_conns = sum(s["total_connections"] for s in TARGET_STATS.values())
    total_reqs = sum(s["requests"] for s in TARGET_STATS.values())
    total_disc = sum(s["disconnects"] for s in TARGET_STATS.values())
    total_hs = sum(s["handshake_errors"] for s in TARGET_STATS.values())
    return {
        "generated_at": int(time.time()),
        "uptime_sec": int(time.time() - STARTED),
        "streams_configured": len(TARGETS) * STREAMS_PER_TARGET,
        "active_sessions": total_connected,
        "total_connections": total_conns,
        "completed_requests": total_reqs,
        "disconnects": total_disc,
        "handshake_errors": total_hs,
        "recent_session_duration_sec": {
            "count": len(DURATION_RING),
            "p50": round(percentile(DURATION_RING, 0.50), 2),
            "p95": round(percentile(DURATION_RING, 0.95), 2),
            "max": round(max(DURATION_RING) if DURATION_RING else 0, 2),
        },
        "targets": TARGET_STATS,
    }


def write_snapshot():
    tmp = OUT + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(snapshot(), fh, indent=2)
        fh.write("\n")
    os.replace(tmp, OUT)


async def stats_loop():
    while True:
        write_snapshot()
        await asyncio.sleep(5.0)


async def main():
    tasks = [stats_loop()]
    for target in TARGETS:
        for _ in range(STREAMS_PER_TARGET):
            tasks.append(stream_worker(*target))
    await asyncio.gather(*tasks)


if __name__ == "__main__":
    asyncio.run(main())
