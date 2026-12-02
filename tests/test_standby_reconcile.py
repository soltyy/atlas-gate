"""Reconcile the durable transport pins used by the Linux selector."""
import http.client
import importlib.util
import json
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch


SOURCE = Path(__file__).resolve().parents[1] / "deploy/router-standby/preflight.py"
spec = importlib.util.spec_from_file_location("standby_preflight", SOURCE)
preflight = importlib.util.module_from_spec(spec)
spec.loader.exec_module(preflight)


class Proof:
    def __init__(self):
        self.env = {"ATLAS_FILE_LANES": "1"}
        self.boots = {}
        self.calls = []
        for i, name in enumerate(preflight.NAMES):
            self.env[name + "_NODE_ID"] = name.lower()
            self.env[name + "_CHECK_TOKEN"] = "synthetic-only"
            for j, role in enumerate(("DIRECT", "STANDBY", "LISTEN", "FILE_DIRECT", "FILE_STANDBY", "FILE_LISTEN")):
                port = 10000 + 10 * i + j
                self.env[f"{name}_{role}_PORT"] = str(port)
                self.boots[port] = name.lower() + "-new"

    def read(self, port, expected_id, token, expected_boot=None):
        self.calls.append((port, expected_boot))
        value = self.boots[port]
        if isinstance(value, Exception):
            raise value
        if expected_boot is not None and expected_boot != value:
            raise ValueError("bootId differs")
        return value


@unittest.skipUnless(os.name == "posix", "uses Linux advisory lock and POSIX modes")
class PinWriterTest(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.path = Path(work.name) / "verified-boots.env"
        self.nodes = Proof()
        self.old = {"CODEX": "codex-old", "CLAUDE": "claude-old"}
        self.new = {"CODEX": "codex-new", "CLAUDE": "claude-new"}

    def saved(self, values, mode=0o644):
        self.path.write_text(preflight.pin_contents(values), encoding="ascii")
        self.path.chmod(mode)

    def verify(self, reconcile=True, read=None):
        with patch.object(preflight, "node_boot", side_effect=read or self.nodes.read):
            preflight.update_pins(self.nodes.env, self.path, reconcile=reconcile)

    def test_initial_registration_and_manual_enrol_require_both_full_proofs(self):
        self.nodes.boots[10014] = "unexpected"
        for reconcile in (False, True):
            with self.assertRaisesRegex(ValueError, "CLAUDE FILE_STANDBY"):
                self.verify(reconcile)
            self.assertFalse(self.path.exists())
        self.saved(self.old)
        with self.assertRaises(ValueError):
            self.verify(reconcile=False)
        self.assertEqual(preflight.read_pins(self.path), self.old)

    def test_partial_outage_only_updates_proven_peer(self):
        self.saved(self.old)
        self.nodes.boots[10000] = OSError("down")
        with self.assertRaisesRegex(ValueError, "CODEX DIRECT"):
            self.verify()
        self.assertEqual(preflight.read_pins(self.path), {**self.old, "CLAUDE": "claude-new"})
        self.assertEqual(self.nodes.calls, [(10000, None), (10010, None),
                                           (10011, "claude-new"), (10013, "claude-new"),
                                           (10014, "claude-new"), (10010, "claude-new")])

    def test_second_reboot_at_final_direct_refuses_that_pin(self):
        self.saved(self.old)
        def reboots(port, expected_id, token, expected_boot=None):
            if port == 10000 and expected_boot is not None:
                self.nodes.boots[port] = "third-boot"
            return self.nodes.read(port, expected_id, token, expected_boot)
        with self.assertRaisesRegex(ValueError, "CODEX DIRECT"):
            self.verify(read=reboots)
        self.assertEqual(preflight.read_pins(self.path), {**self.old, "CLAUDE": "claude-new"})

    def test_legacy_mode_migrates_once_then_no_rewrite_or_peer_probes(self):
        self.saved(self.new, 0o600)
        self.verify()
        current = self.path.stat()
        self.assertEqual(stat.S_IMODE(current.st_mode), 0o644)
        self.assertEqual(stat.S_IMODE(self.path.with_name(".pins.lock").stat().st_mode), 0o600)
        self.assertEqual(self.nodes.calls, [(10000, None), (10010, None)])
        self.nodes.calls.clear()
        self.verify()
        self.assertEqual(self.path.stat().st_ino, current.st_ino)
        self.assertEqual(self.path.stat().st_mtime_ns, current.st_mtime_ns)
        self.assertEqual(self.nodes.calls, [(10000, None), (10010, None)])

    def test_enrol_and_timer_hold_same_lock_across_proof_and_replace(self):
        import fcntl
        def assert_locked():
            with self.path.with_name(".pins.lock").open("rb") as lock:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        def read(*args):
            assert_locked()
            return self.nodes.read(*args)
        save = preflight.save_pins
        def write(*args):
            assert_locked()
            return save(*args)
        for reconcile in (True, False):
            self.saved(self.old)
            with patch.object(preflight, "save_pins", side_effect=write):
                self.verify(reconcile, read)
            self.assertEqual(preflight.read_pins(self.path), self.new)

    def test_invalid_existing_record_does_not_authorize_partial_repair(self):
        bad = b"CODEX_BOOT_ID=one\nCODEX_BOOT_ID=two\nCLAUDE_BOOT_ID=three\n"
        self.path.write_bytes(bad)
        with self.assertRaises(ValueError):
            self.verify()
        self.assertEqual(self.path.read_bytes(), bad)
        self.assertEqual(self.nodes.calls, [])
        self.verify(reconcile=False)
        self.assertEqual(preflight.read_pins(self.path), self.new)


class IdentityTest(unittest.TestCase):
    def test_candidate_pin_checked_in_headers_and_body(self):
        body = {"nodeId": "codex", "bootId": "new-boot", "protocolVersion": 1}
        with patch.object(http.client, "HTTPConnection") as ctor:
            conn = ctor.return_value
            conn.getresponse.return_value.status = 200
            conn.getresponse.return_value.read.return_value = json.dumps(body).encode()
            self.assertEqual(preflight.node_boot(10000, "codex", "t", "new-boot"), "new-boot")
            conn.request.assert_called_once_with("GET", "/v1/node/identity", headers={
                "X-Atlas-Token": "t", "X-Atlas-Node": "codex", "X-Atlas-Boot": "new-boot"})
            with self.assertRaises(ValueError):
                preflight.node_boot(10000, "codex", "t", "old-boot")
            for raw in (b'{"protocolVersion":1,"bootId":"x","bootId":"y","nodeId":"codex"}',
                        json.dumps({**body, "bootId": "x"*129}).encode(),
                        json.dumps({**body, "protocolVersion": True}).encode()):
                conn.getresponse.return_value.read.return_value = raw
                with self.assertRaises(ValueError):
                    preflight.node_boot(10000, "codex", "t")
