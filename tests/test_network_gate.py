"""Два настоящих Router через HTTP; тестовая зависимость на их исходники, без SDK входа."""
import asyncio
import contextlib
import json
import os
from pathlib import Path
import socket
import sys
import httpx
import pytest
import uvicorn
from atlas_gate.main import create_app
from atlas_gate.settings import Settings


async def reclaim_idle_session(router, local):
    """Exercise the Router's own idle closure and journal in paired fixtures."""
    registry = router.state.registry
    if hasattr(registry, "reclaim_idle"):
        assert await registry.reclaim_idle(reason="capacity") == [local]
    else:
        # Router <= 0.8.45 evicted by age. Only advance its fixture clock.
        import time
        assert local in await registry.sweep_idle(time.time() + 7200)


@contextlib.asynccontextmanager
async def serve(app, *, port=0, **options):
    from sse_starlette.sse import AppStatus
    AppStatus.should_exit = False
    options.setdefault("timeout_graceful_shutdown", 5)
    if not port:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", **options))
    task = asyncio.create_task(server.serve())
    try:
        for _ in range(500):
            if server.started:
                break
            if task.done():
                task.result()
                raise RuntimeError("server exited")
            await asyncio.sleep(0.01)
        else:
            raise TimeoutError("server startup")
        yield f"{'https' if options.get('ssl_certfile') else 'http'}://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, 15)


@pytest.fixture
async def network(tmp_path, monkeypatch, request):
    root = os.environ.get("ATLAS_TEST_ROUTER_ROOT")
    if not root:
        pytest.skip("ATLAS_TEST_ROUTER_ROOT: path to Router checkout with /v1/node")
    sys.path.insert(0, root)
    from atlas_router.main import create_app as router_app
    from atlas_router.settings import Settings as RouterSettings
    nodes = []
    apps = []
    server_tls, client_tls = {}, {}
    if getattr(request, "param", None) == "direct_mtls":
        from .direct_mtls_pki import credentials
        server_tls, client_tls = credentials(tmp_path / "transport-pki")
    async with contextlib.AsyncExitStack() as stack:
        for name in ("a", "b"):
            app = router_app(RouterSettings(_env_file=None, ATLAS_BACKEND="stub", ATLAS_GATE_ENABLED=False,
                             ATLAS_DOCUMENTS_DIR=str(tmp_path / (name+'-docs')),
                             ATLAS_TRUST_LOCAL=False, ATLAS_TOKEN="test-router", ATLAS_NODE_ID=name, ATLAS_NODE_CAPACITY=4,
                             ATLAS_NODE_DB=str(tmp_path / (name + "-node.db"))))
            apps.append(app)
            url = await stack.enter_async_context(serve(app, **server_tls))
            nodes.append({"node_id": name, "url": url, "token_env": "NODE_TOKEN", "orgs": ["test-org"], "routes": ["claude-sub"], "account_group": name, **client_tls})
            if getattr(request, "param", None) == "file_url":
                # Independent TCP listener, same running Router instance and journal.
                nodes[-1]["file_url"] = await stack.enter_async_context(serve(app, lifespan="off"))
        monkeypatch.setenv("NODE_TOKEN", "test-router")
        file = tmp_path / "nodes.json"
        file.write_text(json.dumps(nodes))
        settings = Settings(_env_file=None, ATLAS_TOKEN="admin", ATLAS_GATE_TEST=True,
            ATLAS_GATE_DB=str(tmp_path / "gate.db"), ATLAS_GATE_KEY_PATH=str(tmp_path / "key.pem"),
            ATLAS_GATE_KEYRING_SECRET="test-secret", ATLAS_GATE_ORGS_DIR=str(tmp_path / "orgs"),
            ATLAS_GATE_KEYS_FILE=str(tmp_path / "no-keys"), ATLAS_GATE_NODES_FILE=str(file), ATLAS_GATE_AGENT_SESSIONS_PER_DEVICE=10)
        settings.ATLAS_GATE_NODE_PKI_DIR = str(tmp_path / "pki")
        if client_tls:
            settings.ATLAS_GATE_UPLOAD_BYTES_PER_SECOND = 128 * 1024
        gate_app = create_app(settings)
        url = await stack.enter_async_context(serve(gate_app))
        client = await stack.enter_async_context(httpx.AsyncClient(base_url=url, timeout=30))
        await gate_app.state.gate.ready.wait()
        async def enroll(name):
            start = (await client.post("/harness/enroll/start", json={"device_name": name, "platform": "test", "app_version": "1.0"})).json()
            approved = await client.post("/harness/enroll/approve", headers={"X-Atlas-Token": "admin"}, json={"user_code": start["user_code"], "org": "test-org", "user": {"id": name, "email": name + "@test.invalid", "name": name}})
            assert approved.status_code == 200, approved.text
            poll = await client.post("/harness/enroll/poll", json={"device_code": start["device_code"]})
            assert poll.status_code == 200, poll.text
            return poll.json()
        creds = await enroll("first")
        other = await enroll("other")
        client.headers["Authorization"] = "Bearer " + creds["device_token"]
        yield client, gate_app, apps, settings, creds, other


async def create(client):
    response = await client.post("/harness/agent/sessions", json={"system": "test", "model": "stub-fast", "tools": [{"name": "echo", "description": "echo", "parameters": {"type": "object"}}]})
    assert response.status_code == 200, response.text
    return response.json()["id"]


async def test_explicit_request_after_upgrade_ignores_persisted_old_quota(network):
    import time
    client, app, routers, *_ = network
    nodes = app.state.gate.nodes
    for name in nodes.config:
        nodes.observe_event(name, {"type": "rate_limit", "status": "rejected",
                                  "resetsAt": time.time() + 7200})
    assert app.state.gate.store._all("SELECT * FROM router_account_cooldowns")
    sid = await create(client)
    prefix = '/harness/agent/sessions/' + sid
    payload = {'id': 'after-upgrade', 'text': 'hello'}
    first = await client.post(prefix + '/prompt?mode=async', json=payload)
    assert first.status_code == 202, first.text
    for _ in range(100):
        result = (await client.get(prefix + '/turns/after-upgrade/events', params={'wait': 200})).json()
        if result['done']:
            break
    assert result['state'] == 'done', result
    replay = await client.post(prefix + '/prompt?mode=async', json=payload)
    assert replay.status_code == 202, replay.text
    assert app.state.gate.store._one(
        "SELECT COUNT(*) n FROM router_operations WHERE turn_id='after-upgrade'")['n'] == 1
    # Observations remain intact; recovery does not erase evidence/history.
    assert app.state.gate.store._all("SELECT * FROM router_account_cooldowns")


async def test_unlimited_gate_device_and_router_accept_more_than_four_sessions(network):
    client, app, routers, settings, *_ = network
    settings.ATLAS_GATE_AGENT_SESSIONS_PER_DEVICE = 0
    for router in routers:
        router.state.settings.ATLAS_NODE_CAPACITY = 0
        router.state.settings.ATLAS_NODE_TURN_CAPACITY = 0
    for node in app.state.gate.nodes.config.values():
        node.account_turn_capacity = 0
    ids = [await create(client) for _ in range(7)]
    assert len(set(ids)) == 7
    listing = await client.get('/harness/agent/sessions')
    assert listing.status_code == 200
    assert app.state.gate.store._one("SELECT COUNT(*) n FROM router_bindings WHERE status='ready'")['n'] == 7
    bindings = [app.state.gate.store._one('SELECT node_id FROM router_bindings WHERE id=?', (sid,))['node_id'] for sid in ids]
    assert set(bindings) == {'a', 'b'}


async def test_documents_bound_owner_retry_and_foreign_device(network, monkeypatch):
    import base64
    client, app, routers, settings, creds, other = network
    sid = await create(client)
    binding = app.state.gate.store._one('SELECT * FROM router_bindings WHERE id=?',(sid,))
    owner = routers[0 if binding['node_id']=='a' else 1]
    # SDK сценарный, PDF worker и вся HTTP/Gate проводка настоящие.
    monkeypatch.setattr(owner.state.backend, 'name', 'claude')
    data=(Path(__file__).parent/'fixtures'/'mixed.pdf').read_bytes()+b'\n%'+b'X'*920000
    payload={'id':'pdf', 'text':'read', 'attachments':[{'kind':'pdf','filename':'mixed.pdf',
        'data':base64.b64encode(data).decode(), 'sizeBytes':1}]}
    prefix='/harness/agent/sessions/'+sid
    first=await client.post(prefix+'/prompt?mode=async',json=payload)
    assert first.status_code==202, first.text
    for _ in range(100):
        result=(await client.get(prefix+'/turns/pdf/events',params={'wait':200})).json()
        if result['done']: break
    assert result['state']=='done',result
    duplicate=await client.post(prefix+'/prompt?mode=async',json=payload)
    assert duplicate.status_code==202
    docs=(await client.get(prefix+'/documents')).json()['documents']
    assert len(docs)==1 and docs[0]['pageCount']==2
    doc=docs[0]['id']
    page=await client.get(prefix+'/documents/'+doc,params={'operation':'image','page':2})
    assert page.status_code==200 and page.json()['image']['mediaType']=='image/jpeg'
    capability=await client.get(prefix+'/attachments')
    assert capability.json()['attachments']['pdfNative'] is True
    assert 'nodeId' not in capability.text
    assert len(owner.state.documents.list(str(owner.state.registry.get(binding['local_id']).session.session_id or binding['local_id'])))==1
    foreign=await client.get(prefix+'/documents/'+doc,headers={'Authorization':'Bearer '+other['device_token']})
    assert foreign.status_code in (403,404)
    bad=await client.post(prefix+'/prompt?mode=async',json={'id':'bad-pdf','text':'', 'attachments':[{'kind':'pdf','data':'oops'}]})
    assert bad.status_code==422 and bad.json()['error']['code']=='attachment_invalid'
    assert app.state.gate.store._one("SELECT COUNT(*) n FROM router_operations WHERE turn_id='bad-pdf'")['n']==0


@pytest.mark.asyncio
@pytest.mark.parametrize('window', [200000, 1000000, 258400, 828400])
async def test_context_comes_from_the_bound_router_not_the_profile(network, monkeypatch, window):
    client, app, routers, settings, creds, other = network
    sid = await create(client)
    binding = app.state.gate.store._one('SELECT * FROM router_bindings WHERE id=?', (sid,))
    owner = routers[0 if binding['node_id'] == 'a' else 1]
    session = owner.state.registry.get(binding['local_id']).session
    snapshot = {'totalTokens': 50000, 'maxTokens': window,
                'percentage': 50000 / window * 100, 'model': 'runtime-model'}
    async def context():
        return snapshot
    monkeypatch.setattr(session, 'context_usage', context)
    response = await client.get(f'/harness/agent/sessions/{sid}/context')
    assert response.status_code == 200, response.text
    assert response.json() == snapshot


@pytest.mark.asyncio
async def test_idle_close_releases_device_slot_and_offline_revoke_retries(network, monkeypatch):
    from atlas_gate.gate.api import revoke_device
    from atlas_gate.gate.errors import GateError
    client, app, routers, settings, creds, other = network
    state = app.state.gate
    settings.ATLAS_GATE_AGENT_SESSIONS_PER_DEVICE = 1
    sid = await create(client)
    binding = state.store._one("SELECT * FROM router_bindings WHERE id=?", (sid,))
    native = routers[0 if binding["node_id"] == "a" else 1]
    # Штатное удаление в Router (например idle sweeper), Gate ещё считает сессию живой.
    await native.state.registry.remove(binding["local_id"])
    replacement = await create(client)
    assert replacement != sid
    assert state.store._one("SELECT status FROM router_bindings WHERE id=?", (sid,))["status"] == "closed"
    original = state.nodes.request
    async def offline_delete(node, method, path, **kwargs):
        if method == "DELETE":
            raise GateError(503, "node_unavailable", "test disconnected node")
        return await original(node, method, path, **kwargs)
    monkeypatch.setattr(state.nodes, "request", offline_delete)
    await revoke_device(state, creds["device_id"])
    assert (await client.get("/harness/profile")).status_code == 401
    assert state.store._one("SELECT status FROM router_bindings WHERE id=?", (replacement,))["status"] == "closing"
    monkeypatch.setattr(state.nodes, "request", original)
    await state.routing.sync_bindings()
    assert state.store._one("SELECT status FROM router_bindings WHERE id=?", (replacement,))["status"] == "closed"
    assert sum(len(r.state.registry.list()) for r in routers) == 0


@pytest.mark.asyncio
async def test_usage_recovery_after_event_retention(network, monkeypatch):
    from atlas_gate.gate import agent
    client, app, routers, settings, creds, other = network
    state = app.state.gate
    async def offline_watcher(*args):
        return
    monkeypatch.setattr(agent, "_watch", offline_watcher)
    sid = await create(client)
    binding = state.store._one("SELECT * FROM router_bindings WHERE id=?", (sid,))
    started = await client.post(f"/harness/agent/sessions/{sid}/prompt?mode=async", json={"id": "retained", "text": "hello"})
    assert started.status_code == 202
    async with httpx.AsyncClient(base_url=state.nodes.config[binding["node_id"]].url, headers={"X-Atlas-Token": "test-router"}) as native_client:
        for _ in range(100):
            answer = await native_client.get(f"/v1/sessions/{binding['local_id']}/turns/retained/events", params={"wait": 100})
            if answer.json()["done"]:
                break
        else:
            raise AssertionError("native terminal event missing")
    assert state.store._one("SELECT COUNT(*) n FROM usage WHERE kind='agent'")["n"] == 0
    native = routers[0 if binding["node_id"] == "a" else 1]
    native.state.journal.purge(-1)
    for _ in range(2):
        expired = await client.get(f"/harness/agent/sessions/{sid}/turns/retained/events")
        assert expired.status_code == 410, expired.text
    assert state.store._one("SELECT COUNT(*) n FROM usage WHERE kind='agent'")["n"] == 1
    operation = state.store._one("SELECT finished,accounted FROM router_operations WHERE session_id=? AND turn_id='retained'", (sid,))
    assert operation["finished"] == operation["accounted"] == 1


@pytest.mark.asyncio
async def test_shared_account_capacity_and_drain(network):
    client, app, routers, settings, creds, other = network
    # Сессии открываются до нагрузки; аккаунт общий, поэтому другой узел не обходит лимит.
    sids = [await create(client) for _ in range(2)]
    state = app.state.gate
    for node in state.nodes.config.values():
        node.account_group = "shared"
        node.account_turn_capacity = 1
    first = await client.post(f"/harness/agent/sessions/{sids[0]}/prompt?mode=async", json={"id": "busy", "text": "call:echo"})
    assert first.status_code == 202, first.text
    call = next(e for e in await events(client, sids[0], "busy") if e["type"] == "tool_call")
    denied = await client.post(f"/harness/agent/sessions/{sids[1]}/prompt?mode=async", json={"id": "later", "text": "hello"})
    assert denied.status_code == 429, denied.text
    assert not state.store._one("SELECT id FROM router_operations WHERE turn_id='later'")
    assert (await client.post("/harness/agent/sessions", json={"system": "test", "model": "stub-fast", "tools": []})).status_code == 503
    await client.post(f"/harness/agent/sessions/{sids[0]}/tool_result", json={"callId": call["callId"], "content": "ok"})
    await events(client, sids[0], "busy", True)
    accepted = await client.post(f"/harness/agent/sessions/{sids[1]}/prompt?mode=async", json={"id": "later", "text": "hello"})
    assert accepted.status_code == 202, accepted.text


async def events(client, sid, turn, terminal=False):
    for _ in range(100):
        response = await client.get(f"/harness/agent/sessions/{sid}/turns/{turn}/events", params={"wait": 100})
        assert response.status_code == 200, response.text
        doc = response.json()
        if doc["done"] if terminal else any(e["type"] == "tool_call" for e in doc["events"]):
            return doc["events"]
        await asyncio.sleep(0.01)
    raise AssertionError("events timeout")


@pytest.mark.asyncio
async def test_harness_discovers_settings_and_uses_the_configured_router_model(network):
    from atlas_gate.gate.crypto import verify_profile
    client, app, routers, settings, creds, other = network
    discovery = await client.get('/harness/discovery', headers={'Authorization':''})
    assert discovery.status_code == 200, discovery.text
    doc = discovery.json()
    response = await client.get(doc['endpoints']['settings'])
    assert response.status_code == 200, response.text
    config = response.json()
    profile = verify_profile(config['profile_jws'], creds['profile_signing_key'])
    assert config['profile'] == profile
    routes = {r['id']:r for r in profile['routes']}
    model = next(m for m in profile['models'] if m['enabled'] and routes[m['route_id']]['kind']=='router-agent')
    agent = next(a for a in profile['agents'] if a['default'])
    created = await client.post(config['endpoints']['agent_sessions'], json={
        'model':model['model'], 'system':agent['system_prompt'], 'tools':[]})
    assert created.status_code == 200, created.text
    sid = created.json()['id']
    accepted = await client.post(f'/harness/agent/sessions/{sid}/prompt?mode=async', json={'id':'discovery','text':'hello'})
    assert accepted.status_code == 202, accepted.text
    result = next(e for e in await events(client, sid, 'discovery', True) if e['type']=='result')
    assert result['ok']
    context = config['endpoints']['agent_context'].format(session_id=sid)
    assert (await client.get(context)).status_code == 200


@pytest.mark.asyncio
async def test_http_tools_affinity_usage_and_gate_restart(network):
    client, app, routers, settings, creds, other = network
    profile = await client.get("/harness/profile")
    assert profile.status_code == 200
    sid1 = await create(client)
    first = app.state.gate.store._one("SELECT * FROM router_bindings WHERE id=?", (sid1,))
    response = await client.post(f"/harness/agent/sessions/{sid1}/prompt?mode=async", json={"id": "turn1", "text": "call:echo"})
    assert response.status_code == 202, response.text
    call = next(e for e in await events(client, sid1, "turn1") if e["type"] == "tool_call")
    # Новый запрос выбирает другой, свободный Router; прежняя беседа остаётся на первом.
    sid2 = await create(client)
    second = app.state.gate.store._one("SELECT * FROM router_bindings WHERE id=?", (sid2,))
    assert first["node_id"] != second["node_id"]
    wrong = await client.post(f"/harness/agent/sessions/{sid1}/tool_result", headers={"Authorization": "Bearer " + other["device_token"]}, json={"callId": call["callId"], "content": "wrong"})
    assert wrong.status_code == 404
    ok = await client.post(f"/harness/agent/sessions/{sid1}/tool_result", json={"callId": call["callId"], "content": "correct"})
    assert ok.status_code == 200, ok.text
    result = await events(client, sid1, "turn1", True)
    assert next(e for e in result if e["type"] == "result")["text"].endswith("correct")
    alias = next(e for e in result if e["type"] == "session")["sessionId"]
    assert alias == first["sdk_alias"]
    await events(client, sid1, "turn1", True)
    assert app.state.gate.store._one("SELECT COUNT(*) n FROM usage WHERE kind='agent'")["n"] == 1
    second_turn = await client.post(f"/harness/agent/sessions/{sid1}/prompt?mode=async", json={"id": "turn2", "text": "second message"})
    assert second_turn.status_code == 202
    await events(client, sid1, "turn2", True)
    compact = await client.post(f"/harness/agent/sessions/{sid1}/compact", json={})
    assert compact.status_code == 200, compact.text
    # Второй Gate поверх той же БД после закрытия первого state; текущие Router продолжают жить.
    await app.state.gate.close()
    # Сервер теста остаётся, но к закрытому state больше не обращаемся.
    reopened = create_app(settings)
    async with serve(reopened) as url, httpx.AsyncClient(base_url=url, headers={"Authorization": "Bearer " + creds["device_token"]}) as restored:
        await reopened.state.gate.ready.wait()
        status = await restored.get(f"/harness/agent/sessions/{sid1}/context")
        assert status.status_code == 200, status.text
        assert reopened.state.gate.store._one("SELECT node_id FROM router_bindings WHERE id=?", (sid1,))["node_id"] == first["node_id"]
        close = await restored.delete(f"/harness/agent/sessions/{sid1}")
        assert close.status_code == 200
        resume = await restored.post("/harness/agent/sessions", json={"system": "test", "model": "stub-fast", "tools": [], "resumeSessionId": alias})
        assert resume.status_code == 200 and resume.json()["resumed"], resume.text
        assert reopened.state.gate.store._one("SELECT node_id FROM router_bindings WHERE id=?", (resume.json()["id"],))["node_id"] == first["node_id"]


@pytest.mark.asyncio
async def test_sse_and_control_mirrors(network):
    client, app, routers, settings, creds, other = network
    sid = await create(client)
    response = await client.post(f"/harness/agent/sessions/{sid}/prompt", json={"id": "plain", "text": "hello"})
    assert response.status_code == 200 and "text/event-stream" in response.headers["content-type"], response.text
    assert '"type": "result"' in response.text
    for suffix, body in (("tools", {"tools": []}), ("interrupt", {}), ("steer", {"text": "hint"})):
        reply = await client.post(f"/harness/agent/sessions/{sid}/{suffix}", json=body)
        assert reply.status_code not in (404, 500), reply.text


@pytest.mark.asyncio
async def test_stop_after_route_disabled_and_quota_before_send(network, monkeypatch):
    from datetime import datetime, timezone
    from atlas_gate.gate.errors import GateFreshNodeError
    client, app, routers, settings, creds, other = network
    sid = await create(client)
    state = app.state.gate
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    original = state.nodes.request
    async def unavailable(node, method, path, **kwargs):
        raise GateFreshNodeError("discovery failed before POST", node_id=node,
                                 method=method, path=path, reason='identity_unconfirmed')
    monkeypatch.setattr(state.nodes, "request", unavailable)
    refused = await client.post(f"/harness/agent/sessions/{sid}/prompt?mode=async", json={"id": "refused", "text": "hello"})
    assert refused.status_code == 503
    assert state.store.agent_turns("first", day) == 0
    monkeypatch.setattr(state.nodes, "request", original)
    accepted = await client.post(f"/harness/agent/sessions/{sid}/prompt?mode=async", json={"id": "active", "text": "call:echo"})
    assert accepted.status_code == 202
    await events(client, sid, "active")
    state.orgs["test-org"].route("claude-sub").enabled = False
    stopped = await client.post(f"/harness/agent/sessions/{sid}/interrupt", json={})
    assert stopped.status_code == 200, stopped.text
    terminal = await events(client, sid, "active", True)
    assert next(e for e in terminal if e["type"] == "result")["subtype"] == "interrupted"


@pytest.mark.asyncio
async def test_ambiguous_transport_failure_keeps_quota_until_receipt(network, monkeypatch):
    from datetime import datetime, timezone
    from atlas_gate.gate.errors import GateError
    client, app, *_ = network
    sid = await create(client)
    state = app.state.gate
    async def ambiguous(*args, **kwargs):
        raise GateError(503, 'node_unavailable', 'No proof whether POST reached Router')
    monkeypatch.setattr(state.nodes, 'request', ambiguous)
    response = await client.post(f'/harness/agent/sessions/{sid}/prompt?mode=async',
                                 json={'id': 'ambiguous', 'text': 'hello'})
    assert response.status_code == 503
    assert state.store.agent_turns('first', datetime.now(timezone.utc).strftime('%Y-%m-%d')) == 1
    saved = state.store._one("SELECT state,admission_rejection FROM router_operations WHERE turn_id='ambiguous'")
    assert saved['state'] == 'unknown' and saved['admission_rejection'] is None


@pytest.mark.asyncio
async def test_shared_peer_unknown_blocks_new_admission_but_not_exact_ack(network, monkeypatch):
    client, app, *_ = network
    sid = await create(client)
    state = app.state.gate
    target = state.store._one('SELECT node_id FROM router_bindings WHERE id=?', (sid,))['node_id']
    peer = next(n for n in state.nodes.config if n != target)
    for node in state.nodes.config.values():
        node.account_group = 'shared'
        node.account_turn_capacity = 1
    probe = state.nodes.probe
    async def missing_peer(node):
        if node == peer:
            state.nodes.snapshots.pop(node, None)
            return None
        return await probe(node)
    body = {'id': 'once', 'text': 'hello'}
    url = f'/harness/agent/sessions/{sid}/prompt?mode=async'
    with monkeypatch.context() as outage:
        outage.setattr(state.nodes, 'probe', missing_peer)
        refused = await client.post(url, json=body)
        assert refused.status_code == 503 and refused.json()['error']['code'] == 'node_unavailable'
        assert not state.store._one("SELECT id FROM router_operations WHERE turn_id='once'")
    accepted = await client.post(url, json=body)
    assert accepted.status_code == 202
    await events(client, sid, 'once', True)
    with monkeypatch.context() as outage:
        outage.setattr(state.nodes, 'probe', missing_peer)
        replay = await client.post(url, json=body)
        assert replay.status_code == 202 and replay.content == accepted.content
    assert state.store._one("SELECT COUNT(*) n FROM router_operations WHERE turn_id='once'")['n'] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('joins_account', [False, True])
async def test_bounded_account_scope_isolated_and_rechecked_after_probe(network, monkeypatch, joins_account):
    client, app, *_ = network
    sid = await create(client)
    state = app.state.gate
    target = state.store._one('SELECT node_id FROM router_bindings WHERE id=?', (sid,))['node_id']
    peer = next(n for n in state.nodes.config if n != target)
    state.nodes.config[target].account_turn_capacity = 1
    probe = state.nodes.probe
    async def changing(node):
        assert node == target, 'A different account must not be probed'
        info = await probe(node)
        if joins_account:
            state.nodes.config[peer].account_group = state.nodes.config[target].account_group
            state.nodes.config[peer].account_turn_capacity = 1
            state.nodes.snapshots.pop(peer, None)
        return info
    monkeypatch.setattr(state.nodes, 'probe', changing)
    response = await client.post(f'/harness/agent/sessions/{sid}/prompt?mode=async',
                                 json={'id': 'scope-change', 'text': 'hello'})
    if joins_account:
        assert response.status_code == 503 and response.json()['error']['code'] == 'node_unavailable'
        assert not state.store._one("SELECT id FROM router_operations WHERE turn_id='scope-change'")
    else:
        assert response.status_code == 202
        await events(client, sid, 'scope-change', True)


@pytest.mark.asyncio
async def test_lost_create_and_prompt_ack_reconciles_without_duplicates(network, monkeypatch):
    from atlas_gate.gate.errors import GateError
    from datetime import datetime, timezone
    client, app, routers, settings, creds, other = network
    state = app.state.gate
    original = state.nodes.request
    lost = {"create": False, "prompt": False}
    async def lose_ack(node, method, path, **kwargs):
        response = await original(node, method, path, **kwargs)
        kind = "create" if path == "/v1/sessions" and method == "POST" else "prompt" if path.endswith("/prompt") else None
        if kind and not lost[kind]:
            lost[kind] = True
            raise GateError(503, "command_outcome_unknown", "lost response after acceptance")
        return response
    monkeypatch.setattr(state.nodes, "request", lose_ack)
    payload = {"system": "test", "model": "stub-fast", "tools": []}
    initial = await client.post("/harness/agent/sessions", json=payload, headers={"Idempotency-Key": "create-once"})
    assert initial.status_code == 503
    retry = await client.post("/harness/agent/sessions", json=payload, headers={"Idempotency-Key": "create-once"})
    assert retry.status_code == 200, retry.text
    sid = retry.json()["id"]
    assert sum(len(r.state.registry.list()) for r in routers) == 1
    first = await client.post(f"/harness/agent/sessions/{sid}/prompt?mode=async", json={"id": "once", "text": "one"})
    assert first.status_code == 503
    repeated = await client.post(f"/harness/agent/sessions/{sid}/prompt?mode=async", json={"id": "once", "text": "one"})
    assert repeated.status_code == 202, repeated.text
    await events(client, sid, "once", True)
    assert sum(e.turns for r in routers for e in r.state.registry._entries.values()) == 1
    assert state.store.agent_turns("first", datetime.now(timezone.utc).strftime("%Y-%m-%d")) == 1
    assert state.store._one("SELECT COUNT(*) n FROM usage WHERE kind='agent'")["n"] == 1


@pytest.mark.asyncio
async def test_outbound_connector_enrollment_replay_tools_and_revocation(network, tmp_path, monkeypatch):
    from atlas_router.connector import Connector, private_key, csr_for, save_identity
    from atlas_gate.gate.node_channel import ChannelClient
    from atlas_gate.gate.nodes import Node
    client, app, routers, settings, creds, other = network
    state = app.state.gate
    node = state.nodes.config["a"]
    router_url = node.url
    await state.nodes.clients["a"].aclose()
    state.nodes.config["a"] = Node(node_id="a", transport="connector", orgs=node.orgs, routes=node.routes, account_group=node.account_group)
    state.nodes.clients["a"] = ChannelClient(state.channel, "a")
    state.nodes.config["b"].enabled = False
    admin = {"X-Atlas-Token": "admin"}
    assert (await client.post("/harness/admin/nodes/a/invite")).status_code == 401
    invite = (await client.post("/harness/admin/nodes/a/invite", headers=admin)).json()["invitation"]
    root = tmp_path / "connector"
    key = private_key(root)
    registered = await client.post("/node/enroll", json={"invitation": invite, "csr": csr_for(key, "a")})
    assert registered.status_code == 200, registered.text
    assert (await client.post("/node/enroll/poll", json={"invitation": invite})).json()["state"] == "pending"
    rid = (await client.get("/harness/admin/node-enrollments", headers=admin)).json()["enrollments"][0]["id"]
    approved = await client.post(f"/harness/admin/node-enrollments/{rid}/approve", headers=admin)
    assert approved.status_code == 200, approved.text
    identity = (await client.post("/node/enroll/poll", json={"invitation": invite})).json()
    save_identity(root, key, "a", str(client.base_url), identity)
    connector = Connector(root, router_url, "test-router")
    original_call = connector.call
    lost = False
    async def lose_result_ack(method, path, body=b""):
        nonlocal lost
        result = await original_call(method, path, body)
        if path.endswith("/result") and not lost:
            lost = True
            raise httpx.ReadError("ACK lost after Gate persisted reply")
        return result
    monkeypatch.setattr(connector, "call", lose_result_ack)
    running = asyncio.create_task(connector.run())
    try:
        sid = await create(client)
        assert state.routing.get(sid, type("D", (), {"device_id": creds["device_id"], "org": "test-org"})())["node_id"] == "a"
        started = await client.post(f"/harness/agent/sessions/{sid}/prompt?mode=async", json={"id": "nat", "text": "call:echo"})
        assert started.status_code == 202, started.text
        call = next(e for e in await events(client, sid, "nat") if e["type"] == "tool_call")
        delivered = await client.post(f"/harness/agent/sessions/{sid}/tool_result", json={"callId": call["callId"], "content": "NAT OK"})
        assert delivered.status_code == 200, delivered.text
        assert next(e for e in await events(client, sid, "nat", True) if e["type"] == "result")["text"].endswith("NAT OK")
        assert sum(e.turns for r in routers for e in r.state.registry._entries.values()) == 1
        assert lost
        # Политика не выдаётся вместе с credential: файл Gate остаётся источником прав.
        assert "orgs" not in identity and "routes" not in identity
        # Переключаем только тестовый канал на отдельный mTLS ingress того же Gate state.
        import ssl
        from atlas_gate.main import create_node_app
        from atlas_gate.node_pki import issue_server
        cert, server_key = issue_server(settings.ATLAS_GATE_NODE_PKI_DIR, tmp_path / "tls", ["127.0.0.1"])
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)
        settings.ATLAS_GATE_NODE_TLS_PORT = 8767
        async with serve(create_node_app(app), ssl_certfile=str(cert), ssl_keyfile=str(server_key), ssl_ca_certs=str(Path(settings.ATLAS_GATE_NODE_PKI_DIR) / "ca.pem"), ssl_cert_reqs=ssl.CERT_REQUIRED) as tls_url:
            context = ssl.create_default_context(cafile=str(root / "node-ca.pem"))
            async with httpx.AsyncClient(verify=context, timeout=3) as untrusted:
                with pytest.raises(httpx.HTTPError):
                    await untrusted.get(tls_url + "/node/work")
            connector = Connector(root, router_url, "test-router", ca_file=str(root / "node-ca.pem"), mtls=True, node_gate=tls_url)
            original_call = connector.call
            running = asyncio.create_task(connector.run())
            try:
                s2 = await create(client)
                accepted = await client.post(f"/harness/agent/sessions/{s2}/prompt?mode=async", json={"id": "tls", "text": "TLS works"})
                assert accepted.status_code == 202, accepted.text
                await events(client, s2, "tls", True)
                await client.post("/harness/admin/nodes/a/revoke", headers=admin)
                # run() также видит revoke и закрывает свой HTTP pool: отдельный
                # запрос не должен гоняться с этим close при проверке статуса.
                rejected = Connector(root, router_url, "test-router", ca_file=str(root / "node-ca.pem"), mtls=True, node_gate=tls_url)
                try:
                    with pytest.raises(httpx.HTTPStatusError) as denied:
                        await rejected.call("GET", "/node/work")
                    assert denied.value.response.status_code == 401
                finally:
                    await rejected.gate.aclose()
                    await rejected.router.aclose()
            finally:
                running.cancel()
                await asyncio.gather(running, return_exceptions=True)
        settings.ATLAS_GATE_NODE_TLS_PORT = 0
        await client.post("/harness/admin/nodes/a/revoke", headers=admin)
    finally:
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)


async def test_large_text_reaches_the_bound_router_without_gate_ceiling(network, monkeypatch):
    client, app, routers, *_ = network
    sid = await create(client)
    binding = app.state.gate.store._one('SELECT * FROM router_bindings WHERE id=?', (sid,))
    owner = routers[0 if binding['node_id']=='a' else 1]
    session = owner.state.registry.get(binding['local_id']).session
    captured = []
    async def prompt(turn_id, text, attachments=None):
        captured.append(text)
        yield {'type':'result','id':turn_id,'ok':True,'text':'accepted','turns':1,'durationMs':0,'costUsd':0}
    monkeypatch.setattr(session, 'prompt', prompt)
    text = 'К🙂' * 600000
    response = await client.post('/harness/agent/sessions/'+sid+'/prompt',json={'id':'large','text':text})
    assert response.status_code == 200, response.text[:300]
    assert captured == [text]
