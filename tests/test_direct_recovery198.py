"""Linux #198. Real pin writer/lock, synthetic identity endpoints and owner."""
import importlib.util
import os
from pathlib import Path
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
    recover = load("recover", "direct-mtls/recover.py")


class Trigger(unittest.TestCase):
    def test_only_change_in_expected_unit_calls_reconcile(self):
        channel = Mock()
        with patch.dict(sys.modules, owner_channel=channel), patch.object(
            recover, "reconcile", return_value=False
        ) as sync, patch.object(sys, "argv", ["recover.py", "--on-failure"]):
            for name in ("", "other.service", "atlas-mtls-pins.service"):
                for code in ("", "killed", "exited"):
                    for status in ("", "1", "75"):
                        monitor = dict(MONITOR_UNIT=name, MONITOR_EXIT_CODE=code, MONITOR_EXIT_STATUS=status)
                        with self.subTest(**monitor), patch.dict(os.environ, monitor):
                            sync.reset_mock()
                            self.assertEqual(recover.main(), 0)
                            if (name, code, status) == ("atlas-mtls-pins.service", "exited", "75"):
                                sync.assert_called_once_with(os.environ, recover.PINS, recover.PERMIT,
                                                             channel.ssh_boot, audit=False)
                            else:
                                sync.assert_not_called()


@unittest.skipUnless(sys.platform == "linux", "Linux deployment uses flock and POSIX ownership")
class Recovery(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.permit, self.pins = root / "permit", root / "pins"
        self.env = {"ATLAS_FILE_LANES": "0"}
        for n, port in (("CODEX", 10000), ("CLAUDE", 11000)):
            self.env[n + "_NODE_ID"] = n.lower()
            self.env[n + "_CHECK_TOKEN"] = "test-" + n
            for i, role in enumerate(("DIRECT", "STANDBY", "LISTEN")):
                self.env[n + "_" + role + "_PORT"] = str(port + i)
        self.official = dict(CODEX="c0", CLAUDE="h0")
        self.allowed = dict(CODEX="c1", CLAUDE="h1")
        self.live = dict(CODEX="c2", CLAUDE="h2")
        self.owner = self.live.copy()
        self.fi = dict.fromkeys(pre.NAMES, "HTTP 503")
        pre.save_pins(self.pins, pre.pin_contents(self.official))
        self.initial = "v1\ncodex codex c0 c1\nclaude claude h0 h1\n"
        pre.save_pins(self.permit, self.initial)
        self.witness = Mock(side_effect=self.observe)
        fake = patch.object(pre, "node_boot", side_effect=self.probe)
        self.get = fake.start()
        self.addCleanup(fake.stop)

    def observe(self, name, node, token, expected):
        self.assertEqual((node, token, expected), (name.lower(), "test-" + name, self.live[name]))
        return self.owner[name]

    def probe(self, port, node, token, expected=None):
        name = node.upper()
        self.assertEqual(token, self.env[name + "_CHECK_TOKEN"])
        if port == int(self.env[name + "_STANDBY_PORT"]):
            if self.fi[name]:
                raise ValueError(self.fi[name])
        else:
            self.assertEqual(port, int(self.env[name + "_DIRECT_PORT"]))
        if expected is not None and self.live[name] != expected:
            raise ValueError("HTTP 409")
        return self.live[name]

    def sync(self, **kwargs):
        return recover.reconcile(self.env, self.pins, self.permit, self.witness, **kwargs)

    def normal(self):
        # Deployment trusts root. CI creates the entire fixture as the runner.
        snapshot = recover.snapshot

        def owned(path, *, owner_uid):
            self.assertEqual(owner_uid, 0)
            return snapshot(path, owner_uid=os.geteuid())

        with patch.object(recover, "snapshot", owned):
            return recover.normal(self.env, self.pins, self.permit)

    def denied(self):
        before = recover.snapshot(self.permit)
        with self.assertRaises(ValueError):
            self.sync()
        self.assertEqual(recover.snapshot(self.permit), before)
        self.assertEqual(pre.read_pins(self.pins), self.official)

    def test_steady_official_only_two_direct_probes(self):
        self.live.update(self.official)
        before = [recover.snapshot(p) for p in (self.pins, self.permit)]
        self.assertEqual(self.normal(), 0)
        self.assertEqual([x.args[0] for x in self.get.call_args_list], [10000, 11000])
        self.assertEqual([recover.snapshot(p) for p in (self.pins, self.permit)], before)

    def test_rotate_and_stable_direct_only(self):
        self.assertEqual(self.normal(), recover.CHANGED)
        self.assertEqual(self.get.call_count, 4)
        self.assertTrue(self.sync())
        self.assertEqual(self.witness.call_count, 2)
        self.assertEqual(self.permit.read_text(), "v1\ncodex codex c0 c2\nclaude claude h0 h2\n")
        before = recover.snapshot(self.permit)
        self.get.reset_mock()
        self.assertEqual(self.normal(), 1)
        self.assertEqual(self.get.call_count, 4)
        self.assertFalse(self.sync())
        self.assertEqual(self.witness.call_count, 2)
        self.assertEqual(recover.snapshot(self.permit), before)
        self.assertEqual(pre.read_pins(self.pins), self.official)

    def test_denial_or_bad_response_is_not_an_outage(self):
        for error in ("HTTP 401", "HTTP 403", "HTTP 409", "HTTP 404", "invalid JSON", "wrong node"):
            with self.subTest(error=error):
                self.fi = dict.fromkeys(pre.NAMES, error)
                self.assertEqual(self.normal(), 1)
                self.denied()
                self.fi["CODEX"] = "HTTP 503"
                self.denied()
        self.witness.assert_not_called()

    def test_cannot_swap_sibling_or_reuse_its_boot(self):
        for c, h in (("h2", "h2"), ("h0", "h2"), ("h1", "h2"), ("h1", "c1"), ("c2", "c0")):
            with self.subTest(c=c, h=h):
                self.live.update(CODEX=c, CLAUDE=h)
                self.owner.update(self.live)
                self.denied()
        self.witness.assert_not_called()

    def test_witness_must_confirm_both(self):
        for n in pre.NAMES:
            with self.subTest(node=n):
                self.owner = self.live.copy()
                self.owner[n] = "stale"
                self.denied()

    def test_each_direct_rechecked_after_witness(self):
        for n in pre.NAMES:
            with self.subTest(node=n):
                self.live.update(self.owner)
                def reboot(name, node, token, expected):
                    if name == "CLAUDE":
                        self.live[n] = "newer"
                    return self.owner[name]
                self.witness.side_effect = reboot
                self.denied()

    def test_concurrent_pin_or_grant_replacement_wins(self):
        for target in ("pins", "permit"):
            with self.subTest(target=target):
                pre.save_pins(self.pins, pre.pin_contents(self.official))
                pre.save_pins(self.permit, self.initial)
                path = getattr(self, target)
                other = self.permit if target == "pins" else self.pins
                content = pre.pin_contents(self.allowed) if target == "pins" else self.initial
                before = recover.snapshot(other)
                changed = []
                def replace(name, *args):
                    if name == "CLAUDE":
                        pre.save_pins(path, content)
                        changed.append(recover.snapshot(path))
                    return self.owner[name]
                self.witness.side_effect = replace
                with self.assertRaises(ValueError):
                    self.sync()
                self.assertEqual([recover.snapshot(path)], changed)
                self.assertEqual(recover.snapshot(other), before)

    def test_no_bootstrap_or_revival(self):
        self.permit.unlink()
        with self.assertRaises(FileNotFoundError):
            self.sync()
        self.assertFalse(self.permit.exists())
        for text in ("", "x" * 1100, self.initial.replace("v1", "v2"),
                     self.initial.replace("codex codex", "codex unknown"),
                     self.initial.replace("h1", "c1"), self.initial + "extra\n"):
            pre.save_pins(self.permit, text)
            with self.assertRaises(ValueError):
                self.sync()
            self.assertEqual(self.permit.read_text(), text)
        pre.save_pins(self.permit, self.initial)
        os.chmod(self.permit, 0o666)
        with self.assertRaises(ValueError):
            self.sync()
        self.get.assert_not_called()

    def test_partial_promotion_requires_new_pair_even_if_degraded_boot_is_unchanged(self):
        self.fi["CODEX"] = None
        self.live["CLAUDE"] = self.owner["CLAUDE"] = "h1"
        self.assertEqual(self.normal(), recover.CHANGED)
        self.assertEqual(pre.read_pins(self.pins), dict(CODEX="c2", CLAUDE="h0"))
        self.assertTrue(self.sync())
        self.assertEqual(self.permit.read_text(), "v1\ncodex codex c2 c2\nclaude claude h0 h1\n")
        self.assertEqual(self.normal(), 1)
        self.fi["CLAUDE"] = None
        self.assertEqual(self.normal(), 0)
        self.assertEqual(pre.read_pins(self.pins), self.live)
        self.assertFalse(self.sync())

    def test_audit_has_no_effect(self):
        before = recover.snapshot(self.permit)
        self.assertFalse(self.sync(audit=True))
        self.assertEqual(self.witness.call_count, 2)
        self.assertEqual(before, recover.snapshot(self.permit))


if __name__ == "__main__":
    unittest.main()
