"""Synthetic socket ownership and pre-transmission checks. Never contact an actual Router."""
import http.client
import importlib.util
import os
from pathlib import Path
import socket
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1] / "deploy"


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


pre = load("preflight", "router-standby/preflight.py")
with patch.dict(sys.modules, preflight=pre):
    owner = load("owner_channel", "direct-mtls/owner_channel.py")


HOST = "192.0.2.7"
UID = 986
PID = 1227
LOCAL = ("127.0.0.1", 41233)


class Guard(unittest.TestCase):
    def test_denial_sends_no_token_or_bytes(self):
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            port = listener.getsockname()[1]
            seen = []

            def reject(sock):
                seen.append(sock.getpeername())
                raise ValueError("unverified")

            with self.assertRaisesRegex(ValueError, "unverified"):
                pre.node_boot(port, "synthetic", "synthetic-token", verify_socket=reject)
            self.assertEqual(seen, [listener.getsockname()])
            listener.settimeout(2)
            with listener.accept()[0] as peer:
                peer.settimeout(2)
                self.assertEqual(peer.recv(100), b"")

    def test_closed_connection_cannot_auto_reopen(self):
        with patch.object(http.client.HTTPConnection, "connect", autospec=True) as connect:
            with self.assertRaises(http.client.NotConnected):
                pre.node_boot(8765, "synthetic", "synthetic-token", verify_socket=lambda sock: None)
            self.assertEqual(connect.call_count, 1)

    def test_exact_nodes_and_boot(self):
        with patch.object(sys, "platform", "linux"), patch.object(pre, "node_boot", return_value="b") as get:
            with patch.object(owner, "_verify") as verify:
                for name, port in (("CODEX", 8765), ("CLAUDE", 8768)):
                    node = "vdska-" + name.lower()
                    self.assertEqual(owner.ssh_boot(name, node, "synthetic-token", "b"), "b")
                    self.assertEqual(get.call_args.args, (port, node, "synthetic-token", "b"))
                    get.call_args.kwargs["verify_socket"]("synthetic-socket")
                    verify.assert_called_with("synthetic-socket", port)
            for args in (("OTHER", "vdska-other", "b"), ("CODEX", "vdska-claude", "b"),
                         ("CLAUDE", "vdska-claude", "x\n"), ("CODEX", "vdska-codex", 1)):
                with self.assertRaises(ValueError):
                    owner.ssh_boot(args[0], args[1], "synthetic-token", args[2])
            self.assertEqual(get.call_count, 2)

    def test_unsupported_system_fails_closed(self):
        with patch.object(sys, "platform", "win32"), patch.object(pre, "node_boot") as get:
            with self.assertRaises(ValueError):
                owner.ssh_boot("CODEX", "vdska-codex", "synthetic-token", "b")
            get.assert_not_called()


class Ownership(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.p = self.root / str(PID)
        (self.p / "fd").mkdir(parents=True)
        for fd in ("7", "8"):
            (self.p / "fd" / fd).touch()
        (self.root / "net").mkdir()
        self.cmd = b"\0".join(a.encode() for a in owner._expected_command(HOST)) + b"\0"
        (self.p / "cmdline").write_bytes(self.cmd)
        (self.p / "status").write_text("Uid: " + " ".join([str(UID)] * 4))
        (self.p / "cgroup").write_text("0::/system.slice/atlas-gate-link.service\n")
        (self.p / "stat").write_text(f"{PID} (ssh) " + "0 " * 19 + "18516")
        p = patch.object(owner, "PROC", self.root)
        p.start()
        self.addCleanup(p.stop)
        link = patch.object(os, "readlink", side_effect=lambda path: {
            "exe": "/usr/bin/ssh", "7": "socket:[10]", "8": "socket:[11]"}[path.name])
        link.start()
        self.addCleanup(link.stop)

    def test_exact_process_and_configuration(self):
        self.assertEqual(owner._process(PID, UID, HOST), "18516")
        for a, b in ((b"StrictHostKeyChecking=yes", b"StrictHostKeyChecking=no"),
                     (b":8768:127.0.0.1:8768", b":8768:127.0.0.1:8765"),
                     (b"-NT", b"-NT\0-o\0ProxyCommand=foreign"),
                     (b"known_hosts", b"wrong_hosts"), (HOST.encode(), b"192.0.2.8")):
            (self.p / "cmdline").write_bytes(self.cmd.replace(a, b))
            with self.assertRaises(ValueError):
                owner._process(PID, UID, HOST)
        (self.p / "cmdline").write_bytes(self.cmd)
        with self.assertRaises(ValueError):
            owner._process(PID, UID + 1, HOST)
        (self.p / "cgroup").write_text("0::/system.slice/other.service")
        with self.assertRaises(ValueError):
            owner._process(PID, UID, HOST)

    def test_only_exact_established_socket_and_remote_ssh(self):
        def row(src, dst, inode, state="01", uid=UID):
            return f"1: {owner._endpoint(*src)} {owner._endpoint(*dst)} {state} 0 0 0 {uid} 0 {inode}\n"

        service = ("127.0.0.1", 8765)
        accepted = row(service, LOCAL, 10)
        transport = row(("192.0.2.2", 31500), (HOST, 22), 11)
        for a, b, ok in (
                (accepted, transport, True),
                (row(service, LOCAL, 0), transport, False),
                (row(service, LOCAL, 10, uid=UID + 1), transport, False),
                (row(service, LOCAL, 10, "0A"), transport, False),
                (row(service, LOCAL, 21), transport, False),
                (row(service, ("127.0.0.1", 41234), 10), transport, False),
                (accepted, row(("192.0.2.2", 31500), ("192.0.2.9", 22), 11), False),
                (accepted, "", False)):
            (self.root / "net/tcp").write_text("header\n" + a + b)
            self.assertEqual(owner._owned(PID, UID, HOST, 8765, LOCAL), ok)


class Replacements(unittest.TestCase):
    def test_accepted_socket_race_and_process_replacement(self):
        sock = Mock()
        sock.getpeername.return_value = ("127.0.0.1", 8765)
        sock.getsockname.return_value = LOCAL
        for pid2, stamp2, ok in ((PID, "a", True), (PID + 1, "a", False), (PID, "b", False)):
            with (patch.object(owner, "_configuration", return_value=HOST),
                  patch.object(owner, "_service", side_effect=[(PID, UID), (pid2, UID)]),
                  patch.object(owner, "_process", side_effect=["a", stamp2]),
                  patch.object(owner, "_owned", side_effect=[False, True])):
                if ok:
                    owner._verify(sock, 8765)
                else:
                    with self.assertRaises(ValueError):
                        owner._verify(sock, 8765)

    @unittest.skipUnless(sys.platform == "linux", "Linux systemd only")
    def test_service_is_fixed(self):
        with (patch("pwd.getpwnam", return_value=Mock(pw_uid=UID)),
              patch.object(owner.subprocess, "check_output") as cmd):
            data = f"MainPID={PID}\nUser={owner.USER}\nActiveState=active\nControlGroup=/system.slice/{owner.UNIT}\n"
            cmd.return_value = data
            self.assertEqual(owner._service(), (PID, UID))
            cmd.return_value = data.replace("=active", "=inactive")
            with self.assertRaises(ValueError):
                owner._service()
