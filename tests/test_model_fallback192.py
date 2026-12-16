"""Gate #192: only catalog observations are synthetic in the HTTP tests."""
import asyncio
import copy
import json
from pathlib import Path
import time
from types import SimpleNamespace

import httpx
import pytest
from pydantic import ValidationError

from atlas_gate.gate.crypto import sha256_hex, verify_profile
from atlas_gate.gate.model_fallback import ModelCatalog, authoritative
from atlas_gate.gate.orgs import OrgConfig, PACKAGE_ORGS
from atlas_gate.gate.store import Store
from .test_network_gate import network  # noqa: F401


ORG, ROUTE = 'test-org', 'claude-sub'
OLD, NEW = 'stub-fast', 'stub-slow'
ROOT = '/harness/agent/sessions'


def config():
    doc = json.loads((PACKAGE_ORGS / 'test-org.json').read_bytes())
    doc['models'].append(dict(doc['models'][-1], model=NEW, display_name='Replacement'))
    doc['pricing'].append(dict(doc['pricing'][-1], model=NEW))
    doc['agents'].append(dict(doc['agents'][0], id='sdk', model=OLD, allowed_routes=[ROUTE], default=False))
    return doc


def observation(names=(NEW,), default=NEW, backend='codex'):
    return dict(backend=backend, ready=True, bootId='boot', authentication={'state': 'authenticated'},
                models=[dict(value=n, isDefault=n == default) for n in names],
                modelCatalog=dict(version=1, complete=True, source='sdk', cached=False, observedAt=time.time(),
                                  revision=sha256_hex(json.dumps([names, default])), defaultModel=default,
                                  hiddenModelHashes=[]))


def test_org_config_scope_denials():
    for rule in ({'replacements': {OLD: NEW, NEW: OLD}}, {'replacements': {OLD: OLD}},
                 {'defaultModel': 'scripted-openai'}, {'enabled': 'true'}, {'replacements': {NEW: 'typo'}}):
        doc = config()
        doc['routes'][-1]['modelFallback'] = rule
        with pytest.raises(ValidationError):
            OrgConfig.model_validate(doc)
    doc = config()
    doc['models'][-1]['enabled'] = False
    doc['routes'][-1]['modelFallback'] = {'defaultModel': NEW}
    with pytest.raises(ValidationError):
        OrgConfig.model_validate(doc)


@pytest.fixture
def selection(tmp_path):
    store = Store(str(tmp_path / 'gate.db'))
    try:
        catalog = ModelCatalog(store)
        n = SimpleNamespace(enabled=True, orgs=[ORG], routes=[ROUTE], backend='', account_group='original')
        nodes = SimpleNamespace(config={'n': n}, snapshots={'n': observation((OLD, NEW))}, revoked=lambda nid: False)
        org = OrgConfig.model_validate(config())
        catalog.observe(nodes, org)
        # Reconstruct the cache from disk, including the authorization scope.
        nodes.snapshots['n'] = observation()
        yield ModelCatalog(store), nodes, org
    finally:
        store.close()


@pytest.mark.parametrize('bad', [
    {'source': 'static'}, {'cached': True}, {'complete': False}, {'complete': 1},
    {'observedAt': 1}, {'validUntil': 1}, {'revision': None}, {'defaultModel': 'not-on-list'},
    {'hiddenModelHashes': [sha256_hex(OLD)]}, {'hiddenModelHashes': ['bad']},
])
def test_bad_proof_never_authorizes_replacement(selection, bad):
    catalog, nodes, org = selection
    nodes.snapshots['n']['modelCatalog'].update(bad)
    assert catalog.plan(nodes, org, org.route(ROUTE), OLD) is None


def test_precedence_and_no_cross_account_or_disabled_fallback(selection):
    catalog, nodes, org = selection
    def plan():
        return catalog.plan(nodes, org, org.route(ROUTE), OLD)
    assert plan().public['reason'] == 'sdk_default'
    assert catalog.plan(nodes, org, org.route(ROUTE), 'typo') is None
    n = nodes.config['n']
    for key, value in (('account_group', 'other'), ('orgs', []), ('enabled', False),
                       ('routes', ['other']), ('backend', 'claude')):
        nodes.config['n'] = SimpleNamespace(**{**vars(n), key: value})
        assert plan() is None
    nodes.config['n'] = n
    nodes.config['peer'] = copy.deepcopy(n)
    assert plan() is None
    nodes.snapshots['peer'] = observation((OLD, NEW))
    assert plan() is None
    nodes.snapshots['peer'] = observation()
    assert plan().nodes == {'n'}
    nodes.snapshots['n']['draining'] = True
    assert plan() is None
    nodes.snapshots['n'] = observation(default=None)
    assert plan() is None
    doc = config()
    doc['routes'][-1]['modelFallback'] = {'defaultModel': NEW}
    org = OrgConfig.model_validate(doc)
    assert plan().public['reason'] == 'route_default'
    org.route(ROUTE).modelFallback.replacements = {OLD: NEW}
    assert plan().public['reason'] == 'configured_replacement'
    org.route(ROUTE).modelFallback.enabled = False
    assert plan() is None


def test_claude_valid_cached_observation_no_stale_or_failed_auth(selection):
    catalog, nodes, org = selection
    def plan():
        return catalog.plan(nodes, org, org.route(ROUTE), OLD)
    info = nodes.snapshots['n'] = observation((OLD, NEW), backend='claude')
    catalog.observe(nodes, org)
    info = nodes.snapshots['n'] = observation(backend='claude')
    now = time.time()
    info['modelCatalog'].update(observedAt=now - 100, cached=True, validUntil=now + 500)
    assert authoritative(info) and plan()
    info['authentication']['state'] = 'required'
    assert not plan()
    info['authentication']['state'] = 'authenticated'
    info['modelCatalog']['validUntil'] = now - 1
    assert not plan()


@pytest.fixture
async def sdk_catalog(network, monkeypatch):
    client, app, routers, settings, credentials, _ = network
    state = app.state.gate
    doc = config()
    path = Path(settings.ATLAS_GATE_ORGS_DIR) / 'test-org.json'
    path.parent.mkdir(exist_ok=True)
    data = SimpleNamespace(names=(OLD, NEW), default=NEW, mode='sdk', reads=0)
    # This route has only one eligible account. All commands go through
    # Gate and the real Router journal and session registry on loopback.
    state.nodes.config['b'].orgs = ['another']
    http = state.nodes.clients['a']
    original = http.get

    async def get(url, *args, **kwargs):
        response = await original(url, *args, **kwargs)
        if url != '/v1/node':
            return response
        data.reads += 1
        info = response.json()
        obs = observation(data.names, data.default)
        if data.mode == 'legacy':
            obs.pop('modelCatalog')
        info.pop('modelCatalog', None)
        info.update(obs, bootId=info['bootId'])
        return httpx.Response(200, json=info, request=response.request)

    monkeypatch.setattr(http, 'get', get)

    async def reload():
        path.write_text(json.dumps(doc), encoding='utf-8')
        assert not (await state.reload())['errors']

    async def profile():
        result = await client.get('/harness/settings')
        assert result.status_code == 200
        return verify_profile(result.json()['profile_jws'], credentials['profile_signing_key'])

    await reload()
    yield client, state, doc, data, reload, profile, routers[0]


async def test_catalog_shift_during_create_immutable_signed_receipt_and_prompt(sdk_catalog):
    c, state, doc, data, reload, profile, router = sdk_catalog
    before = await profile()
    assert 'modelReplacements' not in before
    # The model disappears *after* settings and *before* atomic reservation.
    data.names = (NEW,)
    create = dict(model=OLD, routeId=ROUTE, system='retained context', sessionScope={
        'version': 1, 'conversationId': 'same-chat', 'agentId': 'sdk'})
    key = {'Idempotency-Key': 'first'}
    reads = data.reads
    result = await c.post(ROOT, json=create, headers=key)
    assert result.status_code == 200, result.text
    assert data.reads == reads + 1
    change = result.json()['modelReplacement']
    assert change['requestedModel'] == OLD and change['effectiveModel'] == NEW and change['routeId'] == ROUTE
    assert change['reason'] == 'sdk_default'
    signed = await profile()
    assert signed['modelReplacements'] == [change]
    assert signed['agents'][-1]['model'] == NEW
    assert [m['model'] for m in signed['models'] if m['route_id'] == ROUTE] == [NEW]
    assert [p['model'] for p in signed['pricing'] if p['route_id'] == ROUTE] == [NEW]
    sid = result.json()['id']
    binding = state.store._one('SELECT * FROM router_bindings WHERE id=?', (sid,))
    local = binding['local_id']
    assert binding['model'] == NEW and json.loads(binding['model_replacement']) == change
    path = f'{ROOT}/{sid}/prompt?mode=async'
    prompt = {'id': 'first-turn', 'text': 'new instruction'}
    posted = await c.post(path, json=prompt)
    assert posted.status_code == 202, posted.text
    assert (await c.post(path, json=prompt)).content == posted.content
    await terminal(c, sid, prompt['id'])
    assert router.state.journal.db.execute('SELECT COUNT(*) FROM turns').fetchone()[0] == 1
    assert state.store._one('SELECT COUNT(*) n FROM router_usage_receipts')['n'] == 1
    sessions = (await state.nodes.clients['a'].get('/v1/sessions')).json()
    assert any(row['id'] == local and row['model'] == NEW for row in sessions['sessions'])
    doc['routes'][-1]['modelFallback'] = {'enabled': False}
    await reload()
    assert (await c.post(ROOT, json=create, headers=key)).content == result.content
    wrong = await c.post(ROOT, json=dict(create, model=NEW), headers=key)
    assert wrong.status_code == 409 and wrong.json()['error']['code'] == 'idempotency_conflict'
    stale = await c.post(ROOT, json=dict(create, modelReplacementRevision=change['revision']))
    assert stale.status_code == 409 and stale.json()['error']['code'] == 'model_replacement_changed'
    assert (await c.post(ROOT, json=create)).status_code == 422
    assert state.store._one('SELECT COUNT(*) n FROM router_bindings')['n'] == 1
    data.names = (OLD, NEW)
    restored = await c.post(ROOT, json=create)
    assert restored.status_code == 200 and 'modelReplacement' not in restored.json()


async def terminal(c, sid, turn):
    for _ in range(50):
        res = await c.get(f'{ROOT}/{sid}/turns/{turn}/events', params={'after': 0, 'wait': 1})
        assert res.status_code == 200, res.text
        if any(e['type'] == 'result' for e in res.json()['events']):
            return
        await asyncio.sleep(.05)
    pytest.fail('terminal event missing')


async def test_live_session_tool_result_then_durable_prompt_fence(sdk_catalog):
    from .test_network_gate import events
    c, state, doc, data, reload, profile, router = sdk_catalog
    create = dict(model=OLD, tools=[{'name': 'echo', 'description': 'echo', 'parameters': {'type': 'object'}}],
                  sessionScope=dict(version=1, agentId='sdk', conversationId='old-conversation'))
    initial = await c.post(ROOT, json=create, headers={'Idempotency-Key': 'old'})
    sid = initial.json()['id']
    path = f'{ROOT}/{sid}/prompt?mode=async'
    first = {'id': 'live', 'text': 'call:echo'}
    original = await c.post(path, json=first)
    assert original.status_code == 202
    ev = await events(c, sid, 'live')
    call = next(e for e in ev if e['type'] == 'tool_call')
    alias = next(e['sessionId'] for e in ev if e['type'] == 'session')
    data.names = (NEW,)
    await reload()
    assert (await c.post(path, json=first)).content == original.content
    assert (await c.post(ROOT, json=create, headers={'Idempotency-Key': 'old'})).content == initial.content
    prompt = {'id': 'later', 'text': 'next'}
    blocked = await c.post(path, json=prompt)
    assert blocked.status_code == 409 and blocked.json()['error']['code'] == 'session_recovery_pending'
    assert (await c.post(ROOT, json=create)).status_code == 409
    callback = dict(callId=call['callId'], content='approved')
    ack = await c.post(f'{ROOT}/{sid}/tool_result', json=callback, headers={'Idempotency-Key': 'cb'})
    assert ack.status_code == 200, ack.text
    result = await events(c, sid, 'live', True)
    assert next(e for e in result if e['type'] == 'result')['text'].endswith('approved')
    repeat = await c.post(f'{ROOT}/{sid}/tool_result', json=callback, headers={'Idempotency-Key': 'cb'})
    assert repeat.status_code == 200 and repeat.content == ack.content
    assert state.store._one('SELECT COUNT(*) n FROM router_usage_receipts')['n'] == 1
    signed = (await profile())['modelReplacements'][0]
    rejected = await c.post(path, json=prompt)
    assert rejected.status_code == 422, rejected.text
    error = rejected.json()['error']
    assert error['code'] == 'model_transition_required' and error['outcome'] == 'not_sent'
    assert error['modelReplacement'] == signed and error['recovery']['sealed'] is True
    resumed = await c.post(ROOT, json=dict(create, resumeSessionId=alias))
    assert resumed.status_code == 422 and resumed.json()['error']['code'] == 'model_transition_required'
    assert state.store._one('SELECT COUNT(*) n FROM router_bindings')['n'] == 1
    assert state.store._one('SELECT model FROM router_bindings WHERE id=?', (sid,))['model'] == OLD
    new = await c.post(ROOT, json=dict(create, modelReplacementRevision=signed['revision']))
    assert new.status_code == 200 and new.json()['modelReplacement'] == signed
    assert not new.json()['resumed']
    data.names = (OLD, NEW)
    await reload()
    late = await c.post(path, json=prompt)
    assert late.status_code == 409 and late.json()['error']['code'] == 'command_not_sent'
    assert router.state.journal.db.execute('SELECT COUNT(*) FROM turns').fetchone()[0] == 1


async def test_legacy_observation_upgrade_and_new_concurrent_creates(sdk_catalog):
    c, state, doc, data, reload, profile, router = sdk_catalog
    data.mode = 'legacy'
    data.names = (OLD, NEW)
    state.store._exec('DELETE FROM router_model_history')
    state.model_catalog = ModelCatalog(state.store)
    await reload()
    assert not state.model_catalog.known
    sid = (await c.post(ROOT, json={'model': OLD})).json()['id']
    assert not state.model_catalog.known
    assert (await c.post(f'{ROOT}/{sid}/prompt?mode=async', json={'id': 'prior', 'text': 'hello'})).status_code == 202
    await terminal(c, sid, 'prior')
    await reload()
    assert state.model_catalog.known == {(ORG, ROUTE, OLD, 'a', 'codex', 'a')}
    state.model_catalog = ModelCatalog(state.store)
    data.mode = 'sdk'
    data.names = (NEW,)
    await reload()
    change = (await profile())['modelReplacements'][0]
    assert change['requestedModel'] == OLD
    send = dict(json={'model': OLD}, headers={'Idempotency-Key': 'concurrent'})
    replies = await asyncio.gather(*[c.post(ROOT, **send) for _ in range(4)])
    assert all(r.status_code in (200, 409) for r in replies)
    ok = next(r for r in replies if r.status_code == 200)
    assert all(r.content == ok.content for r in replies if r.status_code == 200)
    assert ok.json()['modelReplacement'] == change
    assert state.store._one('SELECT COUNT(*) n FROM router_bindings')['n'] == 2
    assert router.state.journal.db.execute('SELECT COUNT(*) FROM turns').fetchone()[0] == 1
    child = dict(name='child', description='test', prompt='test', model=OLD)
    assert (await c.post(ROOT, json=dict(model=OLD, agents=[child]))).status_code == 403
    assert (await c.post(ROOT, json=dict(model=OLD), headers={'X-Harness-Data-Class': 'personal'})).status_code == 403
