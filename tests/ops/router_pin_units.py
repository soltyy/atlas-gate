"""Verify the shipped selector and timer together, with isolated identities and ports."""

import contextlib
from pathlib import Path
import os
import shutil
import socket
import subprocess
import tempfile
import time
import uuid

from router_standby_canary import Node, make_lane, request, selector_pins


def systemctl(*args, check=True):
    return subprocess.run(["systemctl", *args], check=check, text=True, capture_output=True)


def eventually(description, observe):
    deadline = time.monotonic() + 85  # only bounds a failed acceptance test
    while time.monotonic() < deadline:
        try:
            if observe():
                return
        except (OSError, ValueError):
            pass
        time.sleep(0.25)
    raise AssertionError(description)


def exercise(directory, prefix):
    source = Path(__file__).resolve().parents[2] / "deploy/router-standby"
    ctl = Path("/run/systemd/system")
    disk = Path("/var/lib") / prefix / "verified-boots.env"
    live = Path("/run") / (prefix + "-sel") / "pins.sock"
    names = {
        "atlas-router-selector": prefix + "-sel",
        "atlas-router-standby-enrol": prefix + "-enrol",
        "atlas-router-standby-reconcile": prefix + "-sync",
    }
    units = []
    with contextlib.ExitStack() as stack:
        nodes = {name: Node(name) for name in ("codex", "claude")}
        env, lanes, ports, fronts = {}, {}, {}, []
        for name, node in nodes.items():
            key = name.upper() + "_"
            env[key + "CHECK_TOKEN"], env[key + "NODE_ID"] = node.token, node.node_id
            for kind in ("", "FILE_"):
                ports[name, kind], lanes[name, kind] = make_lane(stack, node, fronts, env, key + kind)
        for front in fronts:
            front.close()
        env.update(ATLAS_FILE_LANES="1", ROUTER_PATH_CHECK_INTERVAL="300ms",
                   ROUTER_PATH_WATCHER=str(directory / "path_checks.lua"))
        for filename, values in (("runtime.env", env), ("file-lanes.env", {"ATLAS_FILE_LANES": "1"})):
            path = directory / filename
            path.write_text("".join(f"{key}={value}\n" for key, value in values.items()))
            path.chmod(0o600)
        for filename in ("path_checks.lua", "haproxy.cfg", "preflight.py"):
            shutil.copyfile(source / filename, directory / filename)
        try:
            for original, name in names.items():
                suffixes = (".service", ".timer") if name.endswith("-sync") else (".service",)
                for suffix in suffixes:
                    body = (source / (original + suffix)).read_text()
                    for old, new in names.items():
                        body = body.replace(old, new)
                    for old in ("/etc/atlas/router-standby", "/usr/local/lib/atlas-router-standby"):
                        body = body.replace(old, str(directory))
                    body = body.replace("atlas-router-standby", prefix).replace("atlas-router-verified", prefix + "-ro")
                    body = body.replace("[Service]\n", f"[Service]\nNetworkNamespacePath=/proc/{os.getpid()}/ns/net\n")
                    unit = ctl / (name + suffix)
                    with unit.open("x") as f:
                        f.write(body)
                    units.append(unit)
            systemctl("daemon-reload")
            selector, enrol, reconcile = names.values()
            systemctl("start", enrol)
            # Migrate the previous enrol writer's private file and directory.
            disk.chmod(0o600)
            disk.parent.chmod(0o700)
            systemctl("start", reconcile)
            assert disk.stat().st_mode & 0o777 == 0o644
            systemctl("start", selector)
            pid = systemctl("show", "-p", "MainPID", "--value", selector).stdout.strip()
            def working():
                return (selector_pins(live) == {key: n.boot_id for key, n in nodes.items()}
                        and all(request(port, nodes[name], "/canary/route")[0] == 200
                                for (name, _), port in ports.items()))
            eventually("initial routes or read-only socket unavailable", working)
            systemctl("start", reconcile + ".timer")
            systemctl("is-active", reconcile + ".timer")
            for name, node in nodes.items():
                node.boot_id = uuid.uuid4().hex
                for kind in ("", "FILE_"):
                    for route in lanes[name, kind].values():
                        route.identity = (node.node_id, node.boot_id)
            eventually("timer did not persist and apply both new boots", working)
            assert all(n.boot_id in disk.read_text() for n in nodes.values())
            assert pid == systemctl("show", "-p", "MainPID", "--value", selector).stdout.strip()
            print("PASS real systemd enrol -> legacy modes -> reconcile -> timer -> live HAProxy, same PID")
        except BaseException:
            for unit in units:
                subprocess.run(["journalctl", "--no-pager", "-n", "12", "-u", unit.name])
            raise
        finally:
            systemctl("stop", *[u.name for u in reversed(units)], check=False)
            if units:
                systemctl("clean", "--what=state", names["atlas-router-standby-enrol"], check=False)
                systemctl("clean", "--what=state", names["atlas-router-selector"], check=False)
            for unit in units:
                unit.unlink()
            systemctl("daemon-reload")


if __name__ == "__main__":
    assert {name for _, name in socket.if_nameindex()} == {"lo"}, "use an isolated network namespace"
    subprocess.run(["ip", "link", "set", "lo", "up"], check=True)
    with tempfile.TemporaryDirectory(prefix="axpin-", dir="/run") as tmp:
        directory = Path(tmp)
        directory.chmod(0o755)
        exercise(directory, directory.name)
