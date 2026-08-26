#!/usr/bin/env python3
"""Smoke test for all three hop implementations.

Runs each hop against a fake upstream proxy that demands Basic auth, then
drives it the way a browser does -- an ordinary http:// request and a CONNECT
tunnel -- and checks that the upstream saw the username the selectors should
have produced.

    python3 test/smoke.py            # all three
    python3 test/smoke.py python go  # a subset

Needs go and node on PATH for those two.
"""

import asyncio
import base64
import http.client
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOGIN = "pxu1000-0"
PASSWORD = "s3cret"
EXPECTED_USERNAME = "pxu1000-0+US+sess1"
BODY = b"HELLO-FROM-TARGET"


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


# --------------------------------------------------------------------------
# The target the browser is trying to reach.


class TargetHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Length", str(len(BODY)))
        self.end_headers()
        self.wfile.write(BODY)

    def log_message(self, *args):
        pass


# --------------------------------------------------------------------------
# A stand-in for x.botproxy.net: demands Basic auth, tunnels CONNECT, and
# fetches absolute-form GETs.


class FakeUpstream:
    def __init__(self, port):
        self.port = port
        self.seen_usernames = []
        self.expected = base64.b64encode(
            ("%s:%s" % (EXPECTED_USERNAME, PASSWORD)).encode()
        ).decode()

    async def start(self):
        self.server = await asyncio.start_server(self.handle, "127.0.0.1", self.port)

    async def handle(self, reader, writer):
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=10)
        except (asyncio.IncompleteReadError, asyncio.TimeoutError):
            writer.close()
            return

        lines = head.decode(errors="replace").split("\r\n")
        method, target = lines[0].split(" ")[0], lines[0].split(" ")[1]
        credentials = ""
        for line in lines[1:]:
            if line.lower().startswith("proxy-authorization:"):
                credentials = line.split(":", 1)[1].strip()

        if not credentials.startswith("Basic "):
            writer.write(b"HTTP/1.1 407 Proxy Authentication Required\r\n"
                         b"Proxy-Authenticate: Basic\r\nContent-Length: 0\r\n\r\n")
            await writer.drain()
            writer.close()
            return

        raw = base64.b64decode(credentials[6:]).decode()
        self.seen_usernames.append(raw.rsplit(":", 1)[0])
        if credentials[6:] != self.expected:
            writer.write(b"HTTP/1.1 401 Unauthorized\r\nContent-Length: 0\r\n\r\n")
            await writer.drain()
            writer.close()
            return

        if method.upper() == "CONNECT":
            host, _, port = target.rpartition(":")
            up_reader, up_writer = await asyncio.open_connection(host, int(port))
            writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            await writer.drain()
            await self.splice(reader, writer, up_reader, up_writer)
            return

        # absolute-form request: strip the scheme and host, forward the rest
        rest = target.split("//", 1)[1]
        hostport, _, path = rest.partition("/")
        host, _, port = hostport.rpartition(":")
        if not host:  # no ":" in the authority -- rpartition put it all in `port`
            host, port = port, "80"
        up_reader, up_writer = await asyncio.open_connection(host, int(port))
        forwarded = ["%s /%s HTTP/1.1" % (method, path)]
        for line in lines[1:]:
            if line and not line.lower().startswith(("proxy-", "connection:")):
                forwarded.append(line)
        forwarded.append("Connection: close")
        up_writer.write(("\r\n".join(forwarded) + "\r\n\r\n").encode())
        await up_writer.drain()
        await self.splice(reader, writer, up_reader, up_writer)

    async def splice(self, reader, writer, up_reader, up_writer):
        async def pump(src, dst):
            try:
                while True:
                    chunk = await src.read(65536)
                    if not chunk:
                        break
                    dst.write(chunk)
                    await dst.drain()
            except (ConnectionError, asyncio.CancelledError):
                pass
            finally:
                try:
                    dst.close()
                except OSError:
                    pass

        await asyncio.gather(
            pump(reader, up_writer), pump(up_reader, writer), return_exceptions=True
        )


def run_upstream(upstream):
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    loop.run_until_complete(upstream.start())
    loop.run_forever()


# --------------------------------------------------------------------------
# Driving a hop the way a browser does.


def wait_for_port(port, proc=None, timeout=20):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc is not None and proc.poll() is not None:
            raise RuntimeError("hop exited early with code %s" % proc.returncode)
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                return
        except OSError:
            time.sleep(0.05)
    raise RuntimeError("hop did not start listening on %d" % port)


def check_plain(hop_port, target_port):
    conn = http.client.HTTPConnection("127.0.0.1", hop_port, timeout=10)
    conn.request("GET", "http://127.0.0.1:%d/" % target_port)
    resp = conn.getresponse()
    body = resp.read()
    conn.close()
    assert resp.status == 200, "plain HTTP: got %s" % resp.status
    assert body == BODY, "plain HTTP: got %r" % body


def check_tunnel(hop_port, target_port):
    conn = http.client.HTTPConnection("127.0.0.1", hop_port, timeout=10)
    conn.set_tunnel("127.0.0.1", target_port)
    conn.request("GET", "/")
    resp = conn.getresponse()
    body = resp.read()
    conn.close()
    assert resp.status == 200, "CONNECT tunnel: got %s" % resp.status
    assert body == BODY, "CONNECT tunnel: got %r" % body


def check_bad_credentials(hop_port, target_port):
    """A rejected credential must surface as the upstream's own status, not as
    a generic 502 -- that is the difference between "fix your password" and
    "something is broken somewhere"."""
    conn = http.client.HTTPConnection("127.0.0.1", hop_port, timeout=10)
    conn.request("GET", "http://127.0.0.1:%d/" % target_port)
    resp = conn.getresponse()
    resp.read()
    conn.close()
    assert resp.status == 401, "bad credentials: got %s, want 401" % resp.status


# --------------------------------------------------------------------------

IMPLEMENTATIONS = {
    "python": lambda: [sys.executable, os.path.join(ROOT, "python", "proxy_hop.py")],
    "node": lambda: ["node", os.path.join(ROOT, "node", "proxy-hop.js")],
    "go": lambda: [os.path.join(ROOT, "test", "proxy-hop-test-binary")],
}


def build_go():
    binary = os.path.join(ROOT, "test", "proxy-hop-test-binary")
    subprocess.run(
        ["go", "build", "-o", binary, "."],
        cwd=os.path.join(ROOT, "go"), check=True,
    )
    return binary


def run_case(name, argv, upstream_port, target_port, password=PASSWORD):
    hop_port = free_port()
    cmd = argv + [
        "--listen", "127.0.0.1:%d" % hop_port,
        "--upstream", "127.0.0.1:%d" % upstream_port,
        "--user", LOGIN,
        "--pass", password,
        "--country", "us",
        "--session", "sess1",
    ]
    proc = subprocess.Popen(cmd, cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        wait_for_port(hop_port, proc)
        return proc, hop_port
    except Exception:
        proc.kill()
        raise


def main():
    wanted = sys.argv[1:] or list(IMPLEMENTATIONS)
    for name in wanted:
        if name not in IMPLEMENTATIONS:
            sys.exit("unknown implementation: %s" % name)
    if "go" in wanted and not shutil.which("go"):
        sys.exit("go is not on PATH")
    if "node" in wanted and not shutil.which("node"):
        sys.exit("node is not on PATH")

    target_port = free_port()
    target = ThreadingHTTPServer(("127.0.0.1", target_port), TargetHandler)
    threading.Thread(target=target.serve_forever, daemon=True).start()

    upstream_port = free_port()
    upstream = FakeUpstream(upstream_port)
    threading.Thread(target=run_upstream, args=(upstream,), daemon=True).start()
    wait_for_port(upstream_port)

    if "go" in wanted:
        build_go()

    failures = 0
    for name in wanted:
        argv = IMPLEMENTATIONS[name]()
        for label, password, checks in (
            ("good credentials", PASSWORD, [check_plain, check_tunnel]),
            ("bad credentials", "wrong-password", [check_bad_credentials]),
        ):
            proc, hop_port = run_case(name, argv, upstream_port, target_port, password)
            try:
                for check in checks:
                    check(hop_port, target_port)
                print("ok   %-6s %s" % (name, label))
            except AssertionError as err:
                failures += 1
                print("FAIL %-6s %s: %s" % (name, label, err))
            except Exception as err:  # noqa: BLE001 - report and keep going
                failures += 1
                print("FAIL %-6s %s: %r" % (name, label, err))
            finally:
                proc.terminate()
                proc.wait(timeout=5)

    seen = set(upstream.seen_usernames)
    if seen != {EXPECTED_USERNAME}:
        failures += 1
        print("FAIL username: upstream saw %s, want {%r}" % (sorted(seen), EXPECTED_USERNAME))
    else:
        print("ok   username  %s" % EXPECTED_USERNAME)

    binary = os.path.join(ROOT, "test", "proxy-hop-test-binary")
    if os.path.exists(binary):
        os.remove(binary)

    print("\n%s" % ("FAILED" if failures else "all good"))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
