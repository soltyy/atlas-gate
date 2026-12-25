"""Linux #198. Run in an isolated network namespace with only lo up.

Use real TLS with a temporary CA, both shipped HAProxy configurations, the
installed Lua logic and the production reconciler. The owner witness is a
separate test object. No production config, credentials or SSH link are used.
"""
import contextlib
from http.server import ThreadingHTTPServer
import os
from pathlib import Path
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading

from direct_mtls_selector import CONFIG, STANDBY, NAMES, Edge, certificates
from router_standby_canary import selector, selector_pins, wait_for

sys.path[:0] = [str(STANDBY), str(CONFIG)]
import preflight
import recover


class TestEdge(Edge):
    """Report the actual backend and boot on the selected data connection."""

    def do_GET(self):
        if self.path != "/canary":
            return super().do_GET()
        name = self.headers["Host"].split(".", 1)[0]
        if not self.connection.getpeercert() or self.headers.get("X-Atlas-Token") != "test-" + name:
            return self.send_error(403)
        self.server.reads.append((name, self.server.boot[name]))
        body = f"{self.server.road} {self.server.boot[name]}".encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def main(root, stack):
    if not __debug__ or {n for _, n in socket.if_nameindex()} != {"lo"}:
        raise RuntimeError("Run under unshare --net, loopback only, without -O")
    pins, permit, watcher = root / "pins", root / "permit", root / "watcher.lua"
    status = root / "pins.sock"
    lua = (CONFIG / "direct_only.lua").read_bytes()
    marker = b'local permit_file = "/usr/local/lib/atlas-direct-656/permit"'
    assert lua.count(marker) == 1
    watcher.write_bytes(lua.replace(marker, f'local permit_file = "{permit}"'.encode()))

    certificates(root)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(root / "edge.crt", root / "edge.key")
    tls.load_verify_locations(root / "ca.pem")
    tls.verify_mode = ssl.CERT_REQUIRED
    env = dict(PATH=os.defpath, ROUTER_PATH_WATCHER=str(watcher),
               ROUTER_CA_FILE=str(root / "ca.pem"), GATE_PROBE_PEM=str(root / "gate.pem"),
               ROUTER_VERIFIED_PINS=str(pins), ROUTER_APPLIED_PIN_DIR=str(root),
               ROUTER_PIN_STATUS_SOCKET=str(status), ATLAS_FILE_LANES="0",
               ROUTER_PATH_CHECK_INTERVAL="80ms", ROUTER_PATH_CHECK_TIMEOUT="500ms")
    original = {name: "original-" + name for name in NAMES}
    owner = original.copy()

    def edge(road):
        server = ThreadingHTTPServer(("127.0.0.1", 0), TestEdge)
        server.socket = tls.wrap_socket(server.socket, server_side=True)
        server.road, server.boot, server.down, server.reads = road, original.copy(), False, []
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        stack.callback(server.server_close)
        thread.start()
        stack.callback(thread.join)
        stack.callback(server.shutdown)
        env[f"ROUTER_{road.upper()}_ADDR"] = f"127.0.0.1:{server.server_port}"
        return server

    direct, fi = edge("direct"), edge("fi")
    with contextlib.ExitStack() as ports:
        for name in NAMES:
            prefix = name.upper()
            env[prefix + "_BOOT_ID"] = original[name]
            env[prefix + "_NODE_ID"] = name
            env[prefix + "_CHECK_TOKEN"] = "test-" + name
            for role in ("DIRECT", "STANDBY", "LISTEN"):
                sock = ports.enter_context(socket.socket())
                sock.bind(("127.0.0.1", 0))
                env[f"{prefix}_{role}_PORT"] = str(sock.getsockname()[1])

    def start(conf):
        cmd = [shutil.which("haproxy") or "/usr/sbin/haproxy", "-f", str(conf)]
        subprocess.run([*cmd, "-c"], env=env, check=True)
        return stack.enter_context(selector(cmd, conf, env))

    def enroll():
        try:
            preflight.update_pins(env, pins, reconcile=False)
        except (OSError, ValueError):
            return False
        return True

    probes = start(CONFIG / "probes.cfg")
    wait_for("mTLS on all four paths", probes, enroll)
    official = pins.read_bytes()
    proc = start(CONFIG / "selector.cfg")

    def get(name):
        host = name + ".router.internal"
        port = env[name.upper() + "_LISTEN_PORT"]
        r = subprocess.run(["curl", "-q", "--silent", "--fail", "--max-time", "2", "--noproxy", "*",
                            "--resolve", f"{host}:{port}:127.0.0.1", "--cacert", str(root / "ca.pem"),
                            "--cert", str(root / "gate.crt"), "--key", str(root / "gate.key"),
                            "-H", "X-Atlas-Token: test-" + name, f"https://{host}:{port}/canary"],
                           capture_output=True)
        if r.returncode in (35, 52, 56):  # HAProxy has no eligible backend
            return None
        r.check_returncode()
        return r.stdout.decode("ascii")

    def routes(label, **expected):
        def match():
            for n, road in expected.items():
                reads = len(direct.reads) + len(fi.reads)
                if get(n) != (f"{road} {owner[n]}" if road else None):
                    return False
                if road is None:
                    assert len(direct.reads) + len(fi.reads) == reads
            return True

        wait_for(label, proc, match)
        assert probes.poll() is None
        print("PASS", label, flush=True)

    def witness(name, node, token, expected_boot):
        assert name.lower() == node and token == "test-" + node
        return owner[node]

    def sync():
        return recover.reconcile(env, pins, permit, witness)

    def refuse(fn, failure=ValueError):
        saved = permit.read_bytes() if permit.exists() else None
        try:
            fn()
        except failure:
            assert (permit.read_bytes() if permit.exists() else None) == saved
            assert pins.read_bytes() == official
            return
        raise AssertionError("an untrusted transition did not fail")

    def degraded(boots):
        owner.update(boots)
        direct.boot.update(boots)
        refuse(lambda: preflight.update_pins(env, pins, reconcile=True))
        routes("old proof rejects " + ",".join(boots), **{
            n: None if n in boots else "direct" for n in NAMES})
        assert recover.normal(env, pins, permit) == recover.CHANGED
        assert sync() is True
        routes("only exact direct " + ",".join(boots.values()), codex="direct", claude="direct")
        assert pins.read_bytes() == official
        before = (permit.stat().st_ino, permit.stat().st_mtime_ns, permit.read_bytes())
        assert sync() is False
        assert recover.normal(env, pins, permit) == 1
        assert before == (permit.stat().st_ino, permit.stat().st_mtime_ns, permit.read_bytes())

    wait_for("initial two-path pins", proc, lambda: selector_pins(status) == original)
    routes("initial pair", codex="direct", claude="direct")
    fi.down = True
    owner.update({n: "prior-" + n for n in NAMES})
    direct.boot.update(owner)
    routes("both blocked without operator permission", codex=None, claude=None)
    refuse(sync, FileNotFoundError)
    # This is the one operator-approved direct-only enrolment, preceding the outage.
    permit.write_text("v1\n" + "".join(f"{n} {n} {original[n]} {owner[n]}\n" for n in NAMES))
    routes("initial operator grant", codex="direct", claude="direct")
    degraded({n: "second-" + n for n in NAMES})
    degraded({n: "third-" + n for n in NAMES})
    degraded({"claude": "only-claude"})

    direct.boot["codex"] = "wrong-codex"
    routes("direct differs from witness", codex=None, claude="direct")
    refuse(sync)
    direct.boot["codex"] = owner["codex"]
    routes("original verified direct returns", codex="direct", claude="direct")

    fi.boot.update(owner)
    fi.boot["claude"] = "foreign"
    fi.down = False
    routes("foreign FI blocks affected recovery lane", codex="direct", claude=None)
    refuse(sync)
    fi.boot.update(owner)
    routes("FI restored but still only direct", codex="direct", claude="direct")
    direct.down = True
    routes("no FI traffic on direct-only permission", codex=None, claude=None)
    direct.down = False
    routes("direct before normal promotion", codex="direct", claude="direct")
    assert not fi.reads
    preflight.update_pins(env, pins, reconcile=True)
    assert preflight.read_pins(pins) == {n.upper(): owner[n] for n in NAMES}
    wait_for("both officially pinned after joint proof", proc, lambda: selector_pins(status) == owner)
    assert sync() is False
    direct.down = True
    routes("FI admitted by normal preflight", codex="fi", claude="fi")
    direct.down = False
    routes("direct primary again", codex="direct", claude="direct")
    assert probes.poll() is None and proc.poll() is None


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as work, contextlib.ExitStack() as resources:
        main(Path(work), resources)
