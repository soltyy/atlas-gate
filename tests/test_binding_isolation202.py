"""#202. One uncertain Router observation cannot close or block another chat."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from atlas_gate.gate import api
from atlas_gate.gate.errors import GateError
from atlas_gate.gate.nodes import Node, Nodes
from atlas_gate.gate.operations import Operations
from atlas_gate.gate.routing import Routing
from atlas_gate.gate.store import Store

from .test_network_gate import create, network  # noqa: F401
from .test_probe_isolation144 import info


@pytest.fixture
async def pair(tmp_path):
    store = Store(str(tmp_path / "gate.db"))
    nodes = Nodes(str(tmp_path / "empty.json"))
    for name in ("codex", "claude"):
        nodes.config[name] = Node(
            node_id=name, url="http://127.0.0.1:1", orgs=["org"], routes=[name], account_group=name
        )
    routing = Routing(store, nodes)
    operations = Operations(store)
    for n in ("codex", "claude"):
        store.device_create(
            dict(
                device_id=n,
                org="org",
                user_id=n,
                user_email="",
                user_name="",
                device_name="",
                platform="",
                device_secret="",
                created_at=1,
            )
        )
        store._exec(
            """INSERT INTO router_bindings
            (id,device_id,org,route,node_id,boot_id,local_id,model,roles,status,created,sdk_alias,sdk_id)
            VALUES (?,?,'org',?,?,?,'local','model','[]','ready',1,?,'native')""",
            (n, n, n, n, "boot-" + n, "alias-" + n),
        )
        store._exec(
            """INSERT INTO router_operations
            (id,device_id,session_id,turn_id,fingerprint,node_id,method,path,state,created)
            VALUES (?,?,?,'t','digest',?,'POST','/v1/sessions/local/prompt','unknown',1)""",
            (n,) * 4,
        )
    state = SimpleNamespace(routing=routing, nodes=nodes, store=store, operations=operations, calls=[])

    async def serve(request):
        node = request.url.host
        if request.url.path == "/v1/node":
            return httpx.Response(200, json=info(node))
        state.calls.append((node, request.method, request.url.path))
        doc = dict(id="local", nodeId=node, bootId="boot-" + node, closed=True, sdkSessionId="native")
        if node == "codex":
            return await state.fault(request, doc)
        return httpx.Response(200, json=doc)

    for n in nodes.config:
        nodes.clients[n] = httpx.AsyncClient(base_url="http://" + n, transport=httpx.MockTransport(serve))
    try:
        yield state
    finally:
        await nodes.close()
        state.store.close()


def status(pair, node="codex"):
    return pair.store._one(
        """SELECT b.status,o.state,o.finished,o.accounted FROM router_bindings b
        JOIN router_operations o ON o.session_id=b.id WHERE b.id=?""",
        (node,),
    )


@pytest.mark.parametrize(
    "bad",
    [
        b"{",
        b"[]",
        {"closed": "false"},
        {"closed": 1},
        {"closed": None},
        {"nodeId": "other"},
        {"id": "other"},
        {"bootId": "wrong"},
        {"sdkSessionId": "wrong"},
        {"inputRecovery": []},
        {"recoverable": True},
        {"sessionRecovery": None},
        {"closed": True, "sessionRecovery": {"busy": True}},
    ],
)
async def test_bad_metadata_never_ends_other_reconciliation(pair, bad):
    async def fault(request, doc):
        return (
            httpx.Response(200, content=bad) if isinstance(bad, bytes) else httpx.Response(200, json={**doc, **bad})
        )

    pair.fault = fault
    await pair.routing.sync_bindings()
    assert status(pair) == dict(status="ready", state="unknown", finished=0, accounted=0)
    assert status(pair, "claude") == dict(status="closed", state="unknown", finished=1, accounted=0)
    assert all(method == "GET" for _, method, _ in pair.calls)


@pytest.mark.parametrize("evidence", ["generic", "wrong-boot", "open", "missing"])
async def test_not_found_needs_guarded_confirmation(pair, evidence):
    async def fault(request, doc):
        if request.url.path.endswith("/reconcile"):
            return httpx.Response(
                404, json={"detail": "Not Found" if evidence == "generic" else "session_not_found"}
            )
        assert request.url.path.endswith("/reasoning") and request.headers["X-Atlas-Boot"] == "boot-codex"
        if evidence == "open":
            return httpx.Response(200, json={"version": 1})
        return httpx.Response(409 if evidence == "wrong-boot" else 404, json={"detail": "session_not_found"})

    pair.fault = fault
    await pair.routing.sync_bindings()
    assert status(pair) == dict(
        status="closed" if evidence == "missing" else "ready",
        state="unknown",
        finished=int(evidence == "missing"),
        accounted=0,
    )
    assert all(method == "GET" for _, method, _ in pair.calls)


@pytest.mark.parametrize("event", ["get", "delete"])
async def test_stale_close_cannot_overwrite_rebound_session(pair, event):
    if event == "delete":
        pair.store._exec("UPDATE router_bindings SET status='closing' WHERE id='codex'")

    async def fault(request, doc):
        if event == "delete" and request.method == "GET":
            return httpx.Response(200, json=dict(doc, closed=False))
        pair.store._exec("UPDATE router_bindings SET boot_id='new',status='ready' WHERE id='codex'")
        return httpx.Response(200, json=doc if event == "get" else {"ok": True})

    pair.fault = fault
    await pair.routing.sync_bindings()
    assert status(pair) == dict(status="ready", state="unknown", finished=0, accounted=0)
    assert sum(m == "DELETE" for _, m, _ in pair.calls) == int(event == "delete")


@pytest.mark.parametrize("code,ack", [(404, {}), (200, {"ok": "yes"}), (200, {"ok": False}), (200, {"ok": True})])
async def test_revocation_remains_effective_without_remote_ack(pair, code, ack):
    async def fault(request, doc):
        if request.method == "DELETE":
            assert request.headers["Idempotency-Key"] == "revoke:codex:codex"
            return httpx.Response(code, json=ack)
        return httpx.Response(200, json=dict(doc, closed=False))

    pair.fault = fault
    answer = await api.revoke_device(pair, "codex")
    assert pair.store.device("codex")["revoked_at"]
    assert answer["agent_sessions_closed"] == int(ack.get("ok") is True)
    assert status(pair)["status"] == ("closed" if ack.get("ok") is True else "closing")
    assert sum(m == "DELETE" for _, m, _ in pair.calls) == 1


async def test_lifespan_stalled_binding_does_not_block_others_or_receipts(pair, monkeypatch):
    entered, closed, released = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def fault(request, doc):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            released.set()

    pair.fault = fault
    pair.ready = asyncio.Event()
    pair.ready.set()
    pair.reload = pair.close = AsyncMock()
    pair.settings = SimpleNamespace(ATLAS_GATE_DB="", ATLAS_GATE_KEYS_FILE="")
    pair.key = SimpleNamespace(kid="")
    pair.context_windows = SimpleNamespace(run=AsyncMock())
    pair.operations.reconcile = AsyncMock()
    monkeypatch.setattr(api, "GateState", lambda app: pair)
    original = pair.store._all

    def observe(query, *args):
        if "LEFT JOIN router_usage_receipts" in query:
            closed.set()
        return original(query, *args)

    monkeypatch.setattr(pair.store, "_all", observe)
    async with api.lifespan(SimpleNamespace(state=SimpleNamespace())):
        async with asyncio.timeout(2):
            await entered.wait()
            await closed.wait()
            while status(pair, "claude")["status"] != "closed":
                await asyncio.sleep(0.01)
            assert not released.is_set()
    assert released.is_set() and status(pair)["status"] == "ready"


async def test_restart_after_unknown_delete_verifies_closed_without_replay(pair, tmp_path):
    async def lost(request, doc):
        if request.method == "DELETE":
            raise httpx.ReadTimeout("lost ack")
        return httpx.Response(200, json=dict(doc, closed=False))

    pair.fault = lost
    await api.revoke_device(pair, "codex")
    assert status(pair)["status"] == "closing"
    pair.store.close()
    pair.store = Store(str(tmp_path / "gate.db"))
    pair.routing = Routing(pair.store, pair.nodes)

    async def restored(request, doc):
        return httpx.Response(200, json=doc)

    pair.fault = restored
    await pair.routing.sync_bindings()
    await pair.routing.sync_bindings()
    assert status(pair) == dict(status="closed", state="unknown", finished=1, accounted=0)
    assert sum(m == "DELETE" for _, m, _ in pair.calls) == 1


async def test_confirm_absence_on_actual_guarded_router(network, monkeypatch):
    client, app, *_ = network
    sid = await create(client)
    state = app.state.gate
    # Keep the real session intact. Only the diagnostic Gate copy loses its local target.
    row = state.store._one("SELECT node_id,local_id FROM router_bindings WHERE id=?", (sid,))
    state.store._exec("UPDATE router_bindings SET local_id='missing-synthetic' WHERE id=?", (sid,))
    seen = []
    request = state.nodes.request

    async def record(node, method, path, **options):
        reply = await request(node, method, path, **options)
        if "missing-synthetic" in path:
            seen.append((method, path, reply.status_code))
        return reply

    monkeypatch.setattr(state.nodes, "request", record)
    await state.routing.sync_bindings()
    assert seen == [
        ("GET", "/v1/sessions/missing-synthetic/reconcile", 404),
        ("GET", "/v1/sessions/missing-synthetic/reasoning", 404),
    ]
    assert state.store._one("SELECT status FROM router_bindings WHERE id=?", (sid,))["status"] == "closed"
    preserved = await request(row["node_id"], "GET", "/v1/sessions/" + row["local_id"] + "/reconcile")
    assert preserved.json()["closed"] is False


@pytest.mark.parametrize("bad,code", [([], 200), (None, 200), ({"id": "other"}, True), ({"id": "other"}, 302)])
async def test_malformed_creation_receipt_only_defers_its_own_chat(pair, bad, code):
    pair.store._exec("UPDATE router_bindings SET status='unknown',local_id=NULL,request_key=id")
    if type(code) is int and code == 200:
        pair.store._exec(
            """UPDATE router_bindings SET reasoning_snapshot='{"selected":"medium"}' WHERE id='codex'"""
        )
    calls = []

    async def receipt(request):
        node = request.url.host
        calls.append((node, request.method, request.url.path))
        if request.url.path == "/v1/node/identity":
            return httpx.Response(200, json=dict(nodeId=node, bootId="boot-" + node, protocolVersion=1))
        assert request.url.path == "/v1/commands/create:" + node
        return httpx.Response(
            200,
            json=dict(
                requestId="create:" + node,
                state="complete",
                status=code if node == "codex" else 200,
                response=bad if node == "codex" else {"id": "live"},
            ),
        )

    for node in pair.nodes.config:
        await pair.nodes.clients[node].aclose()
        pair.nodes.clients[node] = httpx.AsyncClient(
            base_url="http://" + node, transport=httpx.MockTransport(receipt)
        )
    await pair.routing.reconcile()
    assert status(pair)["status"] == "unknown"
    assert status(pair, "claude")["status"] == "ready"
    assert all(method == "GET" for _, method, _ in calls)
    assert len(calls) == 4


async def test_malformed_direct_create_ack_preserves_uncertainty(pair):
    pair.store._exec("UPDATE router_bindings SET status='creating',local_id=NULL WHERE id='codex'")

    async def fault(request, doc):
        return httpx.Response(200, json=[])

    pair.fault = fault
    with pytest.raises(GateError) as failed:
        await pair.routing.dispatch_creation(
            "codex", "codex", "boot-codex", "key", b"{}", {"selected": "medium"}, None
        )
    assert failed.value.code == "command_outcome_unknown"
    assert status(pair)["status"] == "unknown"
    assert pair.calls == [("codex", "POST", "/v1/sessions")]
