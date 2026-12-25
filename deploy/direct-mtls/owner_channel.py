"""Independent boot witness on the existing, host-key-pinned OpenSSH link (Linux)."""
import ipaddress
import os
from pathlib import Path
import stat
import subprocess
import sys
import time

import preflight


UNIT = "atlas-gate-link.service"
USER = "atlas-gate-link"
HOSTS = Path("/etc/atlas/gate-link/known_hosts")
PORTS = {"CODEX": 8765, "CLAUDE": 8768}
PROC = Path("/proc")


def _require(ok):
    if not ok:
        raise ValueError("unverified Router SSH owner")


def _expected_command(host):
    # No extra -o, ProxyCommand, configuration or forwards. The service uses -F /dev/null.
    args = ["/usr/bin/ssh", "-F", "/dev/null", "-NT"]
    for option in ("BatchMode=yes", "IdentitiesOnly=yes", "StrictHostKeyChecking=yes",
                   "UpdateHostKeys=no", "HostKeyAlgorithms=ssh-ed25519",
                   f"UserKnownHostsFile={HOSTS}", "ExitOnForwardFailure=yes",
                   "ServerAliveInterval=5", "ServerAliveCountMax=3", "ConnectTimeout=6"):
        args.extend(("-o", option))
    args.extend(("-i", "/etc/atlas/gate-link/id_ed25519"))
    for port in PORTS.values():
        args.extend(("-L", f"127.0.0.1:{port}:127.0.0.1:{port}"))
    return args + [f"{USER}@{host}"]


def _service():
    import pwd
    state = subprocess.check_output(
        ["/usr/bin/systemctl", "show", UNIT, "--property=MainPID,ActiveState,User,ControlGroup"],
        timeout=4, text=True, stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    fields = dict(line.split("=", 1) for line in state.splitlines())
    pid, uid = int(fields["MainPID"]), pwd.getpwnam(USER).pw_uid
    _require(fields["ActiveState"] == "active" and fields["User"] == USER and pid > 1 and uid > 0
             and fields["ControlGroup"] == f"/system.slice/{UNIT}")
    return pid, uid


def _configuration():
    host, sep, port = os.environ["ROUTER_DIRECT_ADDR"].rpartition(":")
    _require(sep and port.isdecimal() and 0 < int(port) < 65536)
    try:
        addr = ipaddress.IPv4Address(host)
    except ValueError:
        raise ValueError("invalid SSH witness address") from None
    _require(not (addr.is_loopback or addr.is_multicast or addr.is_unspecified))
    for p in (HOSTS, *HOSTS.parents):
        st = p.lstat()
        _require(st.st_uid == 0 and not st.st_mode & 0o022 and
                 (stat.S_ISREG(st.st_mode) if p == HOSTS else stat.S_ISDIR(st.st_mode)))
    lines = [line.split() for line in HOSTS.read_text("ascii").splitlines()
             if line.strip() and not line.lstrip().startswith("#")]
    _require(len(lines) == 1 and len(lines[0]) >= 3 and lines[0][:2] == [host, "ssh-ed25519"])
    return host


def _process(pid, uid, host):
    p = PROC / str(pid)
    _require(os.readlink(p / "exe") == "/usr/bin/ssh")
    _require((p / "cgroup").read_text().splitlines() == [f"0::/system.slice/{UNIT}"])
    _require((p / "cmdline").read_bytes() == ("\0".join(_expected_command(host)) + "\0").encode())
    fields = [line.split()[1:] for line in (p / "status").read_text().splitlines() if line.startswith("Uid:")]
    _require(fields == [[str(uid)] * 4])
    # Field 22, after the (possibly parenthesised) comm.
    return (p / "stat").read_text().rsplit(")", 1)[1].split()[19]


def _endpoint(host, port):
    ip = int.from_bytes(ipaddress.IPv4Address(host).packed, sys.byteorder)
    return f"{ip:08X}:{port:04X}"


def _owned(pid, uid, host, port, local):
    """Match the accepted reverse tuple, not just a listener or unrelated SSH descriptor."""
    sockets = set()
    for fd in (PROC / str(pid) / "fd").iterdir():
        try:
            sockets.add(os.readlink(fd))
        except FileNotFoundError:
            continue  # Another forwarded connection closed.
    accepted = (_endpoint("127.0.0.1", port), _endpoint(*local))
    peer = _endpoint(host, 22)
    has_peer = has_accepted = False
    with (PROC / "net/tcp").open(encoding="ascii") as rows:
        next(rows)
        for line in rows:
            row = line.split()
            if row[3] != "01" or row[7] != str(uid) or row[9] == "0" or f"socket:[{row[9]}]" not in sockets:
                continue
            has_peer |= row[2] == peer
            has_accepted |= (row[1], row[2]) == accepted
    return has_peer and has_accepted


def _verify(sock, port):
    _require(sock.getpeername() == ("127.0.0.1", port))
    local = sock.getsockname()
    _require(local[0] == "127.0.0.1")
    host = _configuration()
    pid, uid = _service()
    stamp = _process(pid, uid, host)
    # TCP connect can finish before ssh accepts the socket. Only positive evidence is valid.
    for attempt in range(5):
        if _owned(pid, uid, host, port, local):
            _require(_process(pid, uid, host) == stamp and _service() == (pid, uid))
            return
        if attempt < 4:
            time.sleep(0.02)
    raise ValueError("unverified Router SSH socket")


def ssh_boot(name, node, token, expected_boot):
    """Issue only a guarded GET. Never resend or auto-connect outside the verified socket."""
    _require(sys.platform == "linux" and name in PORTS and node == "vdska-" + name.lower())
    if expected_boot is not None:
        _require(isinstance(expected_boot, str) and preflight.IDENTIFIER.fullmatch(expected_boot))
    port = PORTS[name]
    return preflight.node_boot(port, node, token, expected_boot, verify_socket=lambda sock: _verify(sock, port))
