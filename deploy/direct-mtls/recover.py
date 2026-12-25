"""Rotate an existing, direct-only HAProxy grant. No application requests or session edits."""
import http.client
import os
from pathlib import Path
import stat
import sys

if __name__ == "__main__":
    # -I drops the script directory. Only installed, root-controlled modules.
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import preflight as pre

PINS = Path("/var/lib/atlas-mtls-pins/verified-boots.env")
PERMIT = Path("/usr/local/lib/atlas-direct-656/permit")
IO_ERRORS = (ValueError, KeyError, OSError, http.client.HTTPException)
CHANGED = 75


def check(ok):
    if not ok:
        raise ValueError("unconfirmed direct route")


def snapshot(path, *, owner_uid=None):
    # The direct permission is explicit. Never bootstrap it or revive a revoked file.
    metadata = path.lstat()
    check(stat.S_ISREG(metadata.st_mode) and metadata.st_nlink == 1
          and not metadata.st_mode & 0o022 and 0 < metadata.st_size < 1100)
    owner = path.parent.stat()
    if os.name == "posix":
        check(not path.parent.is_symlink() and metadata.st_uid == owner.st_uid
              == (os.geteuid() if owner_uid is None else owner_uid)
              and not owner.st_mode & 0o022)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        check(os.path.samestat(metadata, os.fstat(stream.fileno())))
        raw = stream.read(1100)
    check(len(raw) == metadata.st_size)
    return metadata.st_dev, metadata.st_ino, metadata.st_ctime_ns, raw.decode("ascii")


def identities(env):
    check(env.get("ATLAS_FILE_LANES") == "0")
    return pre.configured_nodes(env)


def grant(nodes, anchors, current):
    for row in (anchors, current):
        check(len({row[n] for n in pre.NAMES}) == len(pre.NAMES))
        check(all(pre.IDENTIFIER.fullmatch(row[n]) for n in pre.NAMES))
    return "v1\n" + "".join(
        f"{n.lower()} {nodes[n][1]} {anchors[n]} {current[n]}\n" for n in pre.NAMES
    )


def parse(nodes, text):
    lines = text.splitlines()
    check(len(lines) == 3 and lines[0] == "v1")
    anchors, current = {}, {}
    for name, line in zip(pre.NAMES, lines[1:]):
        _, _, anchors[name], current[name] = line.split()
    check(grant(nodes, anchors, current) == text)
    return anchors, current


def needs_proof(nodes, official, text, hint):
    old, allowed = parse(nodes, text)
    # A legitimate dual-path rotation of one sibling can invalidate the old
    # pair in Lua even if the remaining direct-only boot did not change.
    return bool(hint) and (any(allowed[n] != b for n, b in hint.items())
                           or any(official[n] not in (old[n], allowed[n]) for n in pre.NAMES))


def standby(node, expected):
    ports, node_id, token = node
    try:
        check(pre.node_boot(ports["STANDBY"], node_id, token, expected) == expected)
    except IO_ERRORS as exc:
        if pre.unavailable(exc):
            return False
        raise
    return True


def reconcile(env, pins, permit, witness, *, audit=False):
    """Prove both node identities independently, under the manual enrolment lock."""
    nodes = identities(env)
    with pre.writer_lock(pins):
        official = pre.read_pins(pins)
        before = snapshot(permit)
        _, allowed = parse(nodes, before[-1])
        direct = {n: pre.node_boot(ports["DIRECT"], node, token)
                  for n, (ports, node, token) in nodes.items()}
        proposed = grant(nodes, official, direct)
        # Do not reuse the identity of the other service across a rotation.
        for n in pre.NAMES:
            for other in pre.NAMES:
                if n != other:
                    check(direct[n] not in (official[other], allowed[other]))
        recovery = False
        for n, node in nodes.items():
            present = standby(node, direct[n])
            if not present and direct[n] != official[n]:
                recovery = True
        if not audit and (not recovery or not needs_proof(nodes, official, before[-1], direct)):
            return False
        for name, (_, node_id, token) in nodes.items():
            check(witness(name, node_id, token, direct[name]) == direct[name])
        for name, (ports, node_id, token) in nodes.items():
            check(pre.node_boot(ports["DIRECT"], node_id, token, direct[name]) == direct[name])
        check(pre.read_pins(pins) == official and snapshot(permit) == before)
        if audit or not recovery or proposed == before[-1]:
            return False
        pre.save_pins(permit, proposed)
        return True


def normal(env, pins, permit):
    # Use the existing timer's first DIRECT observation. No new steady-state GET.
    hint = {}
    try:
        pre.update_pins(env, pins, reconcile=True, unavailable_standby=hint)
    except IO_ERRORS as exc:
        print(f"Dual-path reconciliation failed: {exc}", file=sys.stderr)
        if hint:
            text = snapshot(permit, owner_uid=0)[-1]
            if needs_proof(identities(env), pre.read_pins(pins), text, hint):
                return CHANGED
        return 1
    return 0


def main():
    if sys.argv[1:] == ["--normal"]:
        return normal(os.environ, PINS, PERMIT)
    if sys.argv[1:] == ["--on-failure"]:
        # systemd passes MONITOR_* to ExecStart, not ExecCondition.
        if (os.getenv("MONITOR_UNIT"), os.getenv("MONITOR_EXIT_CODE"),
                os.getenv("MONITOR_EXIT_STATUS")) != ("atlas-mtls-pins.service", "exited", str(CHANGED)):
            return 0
    elif sys.argv[1:] != ["--audit"]:
        raise SystemExit("choose --normal, --on-failure or --audit")
    from owner_channel import ssh_boot

    changed = reconcile(os.environ, PINS, PERMIT, ssh_boot, audit=sys.argv[1] == "--audit")
    print("direct grant rotated" if changed else "direct proof checked, no change")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        sys.exit("Direct verification refused: " + type(exc).__name__)
