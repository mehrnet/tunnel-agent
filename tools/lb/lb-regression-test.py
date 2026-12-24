#!/usr/bin/env python3
"""Regression test: a full/unresponsive backend must not block the LB event loop."""
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time


def free_port(sock_type=socket.SOCK_STREAM):
    sock = socket.socket(socket.AF_INET, sock_type)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def read_response(sock, timeout=1.0):
    sock.settimeout(timeout)
    chunks = []
    while True:
        try:
            chunk = sock.recv(4096)
        except socket.timeout:
            if not chunks:
                raise TimeoutError("response timeout")
            break
        if not chunk:
            break
        chunks.append(chunk)
    return b"".join(chunks)


def healthy_backend(port, stop):
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", port))
    server.listen(128)
    server.settimeout(0.2)
    while not stop.is_set():
        try:
            conn, _ = server.accept()
        except socket.timeout:
            continue
        except OSError:
            break
        try:
            conn.settimeout(1.0)
            payload = conn.recv(4096)
            conn.sendall(b"OK:" + payload)
            conn.shutdown(socket.SHUT_WR)
        except OSError:
            pass
        finally:
            conn.close()
    server.close()


def blackhole_backend(port, stop):
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", port))
    server.listen(1)
    fillers = []
    for _ in range(2):
        client = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        client.settimeout(1.0)
        client.connect(("127.0.0.1", port))
        fillers.append(client)
    stop.wait()
    for client in fillers:
        client.close()
    server.close()


def wait_for_file(path, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if os.path.exists(path):
            return
        time.sleep(0.05)
    raise TimeoutError(f"missing file {path}")


def request(front_port, payload=b"ping"):
    started = time.monotonic()
    with socket.create_connection(("127.0.0.1", front_port), timeout=1.0) as sock:
        sock.sendall(payload)
        response = read_response(sock)
    return response, time.monotonic() - started


def main():
    if len(sys.argv) != 2:
        raise SystemExit(f"usage: {sys.argv[0]} TUNNEL_LB_BINARY")
    binary = sys.argv[1]
    with tempfile.TemporaryDirectory(prefix="tunnel-lb-test-") as tmp:
        blackhole_port = free_port()
        healthy_port = free_port()
        front_a = free_port()
        front_b = free_port()
        config = os.path.join(tmp, "lb.conf")
        stats = os.path.join(tmp, "stats.json")
        health = os.path.join(tmp, "health")
        with open(config, "w", encoding="utf-8") as fh:
            fh.write(f"{front_a} {front_b} {blackhole_port} {healthy_port}\n")
        with open(health, "w", encoding="utf-8") as fh:
            fh.write(f"{blackhole_port} 1\n{healthy_port} 1\n")

        stop = threading.Event()
        threads = [
            threading.Thread(target=healthy_backend, args=(healthy_port, stop), daemon=True),
            threading.Thread(target=blackhole_backend, args=(blackhole_port, stop), daemon=True),
        ]
        for thread in threads:
            thread.start()
        process = subprocess.Popen([binary, config, stats, health], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            wait_for_file(stats)
            responses = []
            for _ in range(5):
                response, elapsed = request(front_a)
                assert response == b"OK:ping", f"unexpected response: {response!r}"
                assert elapsed < 1.0, f"request stalled for {elapsed:.2f}s"
                responses.append(elapsed)

            for _ in range(3):
                stale_mtime = os.stat(stats).st_mtime_ns
                time.sleep(1.1)
                request(front_a)
                assert os.stat(stats).st_mtime_ns > stale_mtime, "stats stopped updating while backend was stuck"

            time.sleep(1.1)
            with open(stats, encoding="utf-8") as fh:
                stats_snapshot = json.load(fh)
            assert stats_snapshot["total_sessions"] >= 8, stats_snapshot
            assert stats_snapshot["connect_failures"] >= 1, "blackhole backend connect was not attempted/timed out"
            group = stats_snapshot["groups"][0]
            assert [b["port"] for b in group["backends"]] == [blackhole_port, healthy_port], group
            assert process.poll() is None, "LB exited unexpectedly"
            print(
                f"LB regression passed (requests max {max(responses):.3f}s, "
                f"connect_failures={stats_snapshot['connect_failures']})"
            )
        finally:
            process.terminate()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
            stop.set()


if __name__ == "__main__":
    main()
