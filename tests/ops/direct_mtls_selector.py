"""Exercise the shipped HAProxy data selector and its mTLS identity paths on loopback."""
import contextlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading

from router_standby_canary import selector, wait_for

ROOT = Path(__file__).resolve().parents[2]
CONFIG = ROOT / "deploy/direct-mtls"
STANDBY = ROOT / "deploy/router-standby"
NAMES = ("codex", "claude")


def certificates(root):
    def run(*cmd):
        subprocess.run(["openssl", *cmd], cwd=root, check=True, capture_output=True)
    run("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
        "-subj", "/CN=fixture-ca", "-keyout", "ca.key", "-out", "ca.pem")
    for role, ext in (("edge", "extendedKeyUsage=serverAuth\nsubjectAltName=DNS:codex.router.internal,DNS:claude.router.internal"),
                      ("gate", "extendedKeyUsage=clientAuth")):
        (root / "ext").write_text(ext + "\n")
        run("req", "-new", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=" + role,
            "-keyout", role + ".key", "-out", role + ".csr")
        run("x509", "-req", "-in", role + ".csr", "-days", "1", "-CA", "ca.pem",
            "-CAkey", "ca.key", "-CAcreateserial", "-extfile", "ext", "-out", role + ".crt")
    (root / "gate.pem").write_bytes((root / "gate.crt").read_bytes() + (root / "gate.key").read_bytes())


class Edge(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        name = self.headers["Host"].split(".", 1)[0]
        assert self.connection.getpeercert() and name in NAMES
        if self.headers.get("X-Atlas-Token") != "test-" + name:
            self.send_error(403)
            return
        if self.path == "/v1/node/identity":
            if self.server.down:
                self.send_error(503)
                return
            boot = self.server.boot[name]
            if self.headers.get("X-Atlas-Boot", boot) != boot:
                self.send_error(409)
                return
            body = json.dumps(dict(nodeId=name, bootId=boot, protocolVersion=1)).encode()
        else:
            body = self.server.road.encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def main(root, stack):
    if {name for _, name in socket.if_nameindex()} != {"lo"}:
        raise RuntimeError("Run under unshare --net with only loopback")
    certificates(root)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(root / "edge.crt", root / "edge.key")
    tls.load_verify_locations(root / "ca.pem")
    tls.verify_mode = ssl.CERT_REQUIRED
    boots = {name: "original-" + name for name in NAMES}
    env = dict(os.environ, ROUTER_PATH_WATCHER=str(STANDBY / "path_checks.lua"),
               ROUTER_CA_FILE=str(root / "ca.pem"), GATE_PROBE_PEM=str(root / "gate.pem"),
               ROUTER_VERIFIED_PINS=str(root / "pins"), ROUTER_APPLIED_PIN_DIR=str(root),
               ROUTER_PATH_CHECK_INTERVAL="80ms", ROUTER_PATH_CHECK_TIMEOUT="300ms", ATLAS_FILE_LANES="0")
    roads = {}
    for road in ("direct", "fi"):
        edge = ThreadingHTTPServer(("127.0.0.1", 0), Edge)
        edge.socket = tls.wrap_socket(edge.socket, server_side=True)
        edge.road, edge.boot, edge.down = road, boots.copy(), False
        threading.Thread(target=edge.serve_forever, daemon=True).start()
        stack.callback(edge.server_close)
        stack.callback(edge.shutdown)
        roads[road] = edge
        env["ROUTER_" + road.upper() + "_ADDR"] = "127.0.0.1:" + str(edge.server_port)
    with contextlib.ExitStack() as reservations:
        for name in NAMES:
            prefix = name.upper()
            env[prefix + "_BOOT_ID"] = boots[name]
            env[prefix + "_NODE_ID"] = name
            env[prefix + "_CHECK_TOKEN"] = "test-" + name
            for role in ("DIRECT", "STANDBY", "LISTEN"):
                reservation = reservations.enter_context(socket.socket())
                reservation.bind(("127.0.0.1", 0))
                env[f"{prefix}_{role}_PORT"] = str(reservation.getsockname()[1])

    def start(conf):
        haproxy = shutil.which("haproxy") or "/usr/sbin/haproxy"
        cmd = [haproxy, "-f", str(conf)]
        subprocess.run([*cmd, "-c"], env=env, check=True)
        return stack.enter_context(selector(cmd, conf, env))
    probes = start(CONFIG / "probes.cfg")
    def enroll():
        return subprocess.run([sys.executable, str(STANDBY / "preflight.py"), "--write-pins", env["ROUTER_VERIFIED_PINS"]],
                              env=env, capture_output=True).returncode == 0
    wait_for("mTLS identity on all four probe paths", probes, enroll)
    proc = start(CONFIG / "selector.cfg")

    def selected(name):
        host = name + ".router.internal"
        port = env[name.upper() + "_LISTEN_PORT"]
        response = subprocess.run(["curl", "--silent", "--fail", "--max-time", "2", "--noproxy", "*",
                                   "--resolve", f"{host}:{port}:127.0.0.1", "--cacert", str(root / "ca.pem"),
                                   "--cert", str(root / "gate.crt"), "--key", str(root / "gate.key"),
                                   "-H", "X-Atlas-Token: test-" + name, f"https://{host}:{port}/canary"],
                                  capture_output=True)
        return response.stdout.decode() if response.returncode == 0 else None
    wait_for("direct selected for both nodes", proc, lambda: all(selected(n) == "direct" for n in NAMES))
    roads["direct"].down = True
    wait_for("FI selected for both nodes", proc, lambda: all(selected(n) == "fi" for n in NAMES))
    roads["direct"].boot["codex"] = "foreign"
    roads["direct"].down = False
    wait_for("foreign direct boot blocks Codex, Claude remains up", proc,
             lambda: selected("codex") is None and selected("claude") == "direct")
    roads["direct"].boot["codex"] = boots["codex"]
    wait_for("original boot returns", proc, lambda: selected("codex") == "direct")
    print("Both mTLS routes, verified FI failover, foreign boot isolation and return passed.")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as work, contextlib.ExitStack() as stack:
        main(Path(work), stack)
