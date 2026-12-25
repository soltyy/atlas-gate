"""Сверка прямого и резервного SSH-портов перед допуском резерва."""

import argparse
from contextlib import contextmanager
import http.client
import json
import os
from pathlib import Path
import re
import sys
import tempfile

MAX_NODE_BYTES = 2048
IDENTIFIER = re.compile(r"[a-zA-Z0-9_-]{1,128}")
NAMES = ("CODEX", "CLAUDE")


def unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("повторное поле в /v1/node/identity")
    return fields


def node_boot(port, expected_id, token, expected_boot=None, *, verify_socket=None):
    # Ограничение относится только к диагностическому GET на loopback.
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        if verify_socket is not None:
            conn.connect()
            # Never reconnect to an unverified listener, even if this socket closes.
            conn.auto_open = False
            verify_socket(conn.sock)
        headers = {"X-Atlas-Token": token, "X-Atlas-Node": expected_id}
        if expected_boot is not None:
            headers["X-Atlas-Boot"] = expected_boot
        conn.request("GET", "/v1/node/identity", headers=headers)
        response = conn.getresponse()
        if response.status != 200:
            raise ValueError(f"HTTP {response.status}")
        data = response.read(MAX_NODE_BYTES + 1)
        if len(data) > MAX_NODE_BYTES:
            raise ValueError("слишком большой ответ /v1/node/identity")
        node = json.loads(data.decode("ascii"), object_pairs_hook=unique_fields)
        if (not isinstance(node, dict) or node.keys() != {"nodeId", "bootId", "protocolVersion"}
                or node.get("nodeId") != expected_id
                or type(node.get("protocolVersion")) is not int or node["protocolVersion"] != 1):
            raise ValueError("не совпали nodeId или protocolVersion")
        boot = node.get("bootId")
        if not isinstance(boot, str) or not IDENTIFIER.fullmatch(boot):
            raise ValueError("неподдерживаемый bootId")
        if expected_boot is not None and boot != expected_boot:
            raise ValueError("bootId различается между путями или изменился при сверке")
        return boot
    finally:
        conn.close()


def configured_nodes(env):
    used_ports = set()
    used_ids = set()
    nodes = {}
    for name in NAMES:
        ports = {}
        roles = ["DIRECT", "STANDBY", "LISTEN"]
        if env.get("ATLAS_FILE_LANES") == "1":
            roles.extend(("FILE_DIRECT", "FILE_STANDBY", "FILE_LISTEN"))
        for role in roles:
            port = int(env[f"{name}_{role}_PORT"])
            if not 1 <= port <= 65535 or port in used_ports:
                raise ValueError(f"{name}_{role}_PORT вне диапазона или используется дважды")
            used_ports.add(port)
            ports[role] = port
        expected_id = env[f"{name}_NODE_ID"]
        if not IDENTIFIER.fullmatch(expected_id) or expected_id in used_ids:
            raise ValueError(f"недопустимый или повторный {name}_NODE_ID")
        used_ids.add(expected_id)
        token = env[f"{name}_CHECK_TOKEN"]
        if not token or any(not 33 <= ord(c) <= 126 for c in token):
            raise ValueError(f"некорректный {name}_CHECK_TOKEN")

        nodes[name] = (ports, expected_id, token)
    return nodes


def unavailable(exc):
    return isinstance(exc, (TimeoutError, ConnectionRefusedError)) or (
        isinstance(exc, ValueError) and str(exc) in {"HTTP 502", "HTTP 503", "HTTP 504"}
    )


def verify_node(name, node, saved_boot=None, *, unavailable_standby=None):
    ports, expected_id, token = node
    checks = ["DIRECT", "STANDBY"]
    if "FILE_DIRECT" in ports:
        checks.extend(("FILE_DIRECT", "FILE_STANDBY"))
    candidate = None
    for role in (*checks, "DIRECT"):
        try:
            candidate = node_boot(ports[role], expected_id, token, candidate)
        except (OSError, http.client.HTTPException, ValueError) as exc:
            if role == "STANDBY" and unavailable_standby is not None and unavailable(exc):
                # This observation is only a wake-up hint, never a new pin.
                unavailable_standby[name] = candidate
            raise ValueError(f"{name} {role} ({ports[role]}): {exc}") from None
        if candidate == saved_boot:
            # The existing proof remains valid. No new pin is being admitted.
            return candidate
    return candidate


def verify(env):
    return {name: verify_node(name, node) for name, node in configured_nodes(env).items()}


def pin_contents(boots):
    return "".join(f"{name}_BOOT_ID={boots[name]}\n" for name in NAMES)


def read_pins(path):
    with path.open("rb") as f:
        data = f.read(321)
    fields = {}
    for line in data.decode("ascii").splitlines():
        match = re.fullmatch(r"(CODEX|CLAUDE)_BOOT_ID=([a-zA-Z0-9_-]{1,128})", line)
        if not match or match[1] in fields:
            raise ValueError("неверный файл закреплённых bootId")
        fields[match[1]] = match[2]
    if len(data) > 320 or fields.keys() != set(NAMES):
        raise ValueError("неполный или слишком большой файл закреплённых bootId")
    return fields


@contextmanager
def writer_lock(path):
    # This is deployment code for systemd/Linux. Lock the stable directory,
    # not verified-boots.env, whose inode changes with every atomic replace.
    import fcntl
    fd = os.open(path.parent / ".pins.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def save_pins(path, contents):
    # The enrol unit owns this directory. The live selector only reads its pins.
    with tempfile.NamedTemporaryFile(mode="w", encoding="ascii", newline="\n",
                                     dir=path.parent, delete=False) as pending:
        pending_path = Path(pending.name)
        try:
            pending.write(contents)
            pending.flush()
            # The selector has a read-only mount of this directory. The file
            # contains exactly two public identifiers; credentials live in /etc.
            os.fchmod(pending.fileno(), 0o644)
            os.fsync(pending.fileno())
        except BaseException:
            pending.close()
            pending_path.unlink(missing_ok=True)
            raise
    try:
        os.replace(pending_path, path)
        if os.name == "posix":
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        pending_path.unlink(missing_ok=True)


def update_pins(env, path, *, reconcile, unavailable_standby=None):
    nodes = configured_nodes(env)
    with writer_lock(path):
        try:
            saved = read_pins(path)
        except FileNotFoundError:
            saved = None
        except ValueError:
            if reconcile:
                raise
            saved = None  # Manual enrol can replace invalid data after full verification.
        if not reconcile or saved is None:
            verified = {name: verify_node(name, node) for name, node in nodes.items()}
            if saved != verified or path.stat().st_mode & 0o777 != 0o644:
                save_pins(path, pin_contents(verified))
            return

        # Migrate the original owner-only file even when no boot has changed.
        if path.stat().st_mode & 0o777 != 0o644:
            save_pins(path, pin_contents(saved))
        failures = []
        for name, node in nodes.items():
            try:
                verified_boot = verify_node(name, node, saved[name], unavailable_standby=unavailable_standby)
            except ValueError as exc:
                failures.append(str(exc))
                continue
            if verified_boot != saved[name]:
                saved[name] = verified_boot
                save_pins(path, pin_contents(saved))
                print(f"{name}: подтверждён bootId={verified_boot}", flush=True)
        if failures:
            raise ValueError("; ".join(failures))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--write-pins", type=Path,
                       help="зарегистрировать boot ID после полной проверки обоих узлов")
    modes.add_argument("--reconcile-pins", type=Path,
                       help="перепроверить текущие boot ID и обновить подтверждённые узлы")
    modes.add_argument("--check-selector", action="store_true",
                        help="прочитать /v1/node/identity через селекторы и сравнить с сохранёнными boot ID")
    args = parser.parse_args()
    try:
        if args.check_selector:
            for name in NAMES:
                roles = ("LISTEN", "FILE_LISTEN") if os.environ.get("ATLAS_FILE_LANES") == "1" else ("LISTEN",)
                for role in roles:
                    boot = node_boot(int(os.environ[f"{name}_{role}_PORT"]),
                                     os.environ[f"{name}_NODE_ID"], os.environ[f"{name}_CHECK_TOKEN"])
                    if boot != os.environ[f"{name}_BOOT_ID"]:
                        raise ValueError(f"{name} {role}: селектор вернул другой bootId")
                    print(f"{name} {role}: HTTP 200, identity OK")
        elif args.write_pins or args.reconcile_pins:
            update_pins(os.environ, args.write_pins or args.reconcile_pins,
                        reconcile=args.reconcile_pins is not None)
        else:
            sys.stdout.write(pin_contents(verify(os.environ)))
    except (KeyError, OSError, http.client.HTTPException, ValueError) as error:
        sys.exit(f"Сверка не пройдена: {error}")
