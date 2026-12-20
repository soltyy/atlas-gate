"""Negotiated image tool results through real Gate/Router HTTP, no provider inference."""
import asyncio
import base64
import json
import httpx
from types import SimpleNamespace

import pytest

from atlas_gate.gate.attachments import node_attachments, route_attachments, validate_tool_result
from atlas_gate.gate.schemas import GateAgentSessionCreate
from atlas_gate.schemas import SessionCreate, ToolResultRequest
from atlas_gate.gate.errors import GateError
from .test_network_gate import network, events


def test_tool_result_images_negotiation_is_strict_and_preserved():
    for schema in (SessionCreate, GateAgentSessionCreate):
        assert schema.model_validate({}).toolResultImages is False
        assert schema.model_validate({'toolResultImages': True}).toolResultImages is True
        for invalid in ('true', 1, None):
            with pytest.raises(ValueError):
                schema.model_validate({'toolResultImages': invalid})
    source = SessionCreate(toolResultImages=True, model='model')
    assert GateAgentSessionCreate.model_validate(source.model_dump()).toolResultImages is True


def test_node_and_signed_route_intersection_do_not_promote_unknown_support():
    caps = dict(schemaVersion=1, text=True, image=True, pdfNative=True,
                documentPages=True, agentDocumentTools=False, maxFiles=8,
                maxRawBytes=15000000, maxTotalBytes=20000000,
                maxTextChars=None, maxPdfPages=500, maxPagePixels=4000000)
    assert node_attachments({'attachments': caps})['toolResultImages'] is None
    state = SimpleNamespace(nodes=SimpleNamespace(
        config={n: SimpleNamespace(enabled=True, orgs=['org'], routes=['route'], node_id=n) for n in ('a', 'b')},
        revoked=lambda _: False, catalog={n: [{'value': 'model'}] for n in ('a', 'b')},
        snapshots={n: {'attachments': dict(caps, toolResultImages=True)} for n in ('a', 'b')}))
    assert route_attachments(state, 'org', 'route', 'model')['toolResultImages'] is True
    state.nodes.snapshots['b']['attachments'].pop('toolResultImages')
    assert route_attachments(state, 'org', 'route', 'model')['toolResultImages'] is None
    state.nodes.snapshots['b']['attachments']['toolResultImages'] = False
    assert route_attachments(state, 'org', 'route', 'model')['toolResultImages'] is False
    mixed = state.nodes.snapshots['b']['attachments']
    for models, expected in ((['model'], True), (['other'], False), ('model', False),
                             (['model', 0], False), (None, False)):
        mixed['toolResultImageModels'] = models
        assert route_attachments(state, 'org', 'route', 'model')['toolResultImages'] is expected


def test_missing_capability_refuses_media_but_preserves_text():
    image = ToolResultRequest(callId='call', attachments=[{'kind': 'image', 'mediaType': 'image/png', 'data': 'YQ=='}])
    for caps in (None, {}, {'toolResultImages': None}, {'toolResultImages': False}):
        with pytest.raises(GateError) as failed:
            validate_tool_result(image, caps)
        assert failed.value.code == 'unsupported_media'
        validate_tool_result(ToolResultRequest(callId='call', content='legacy'), caps)


@pytest.fixture(params=['direct', 'connector'])
async def image_network(network, request):
    if request.param == 'direct':
        yield network
        return
    from atlas_gate.gate.node_channel import ChannelClient
    from atlas_router.connector import Connector
    state = network[1].state.gate
    workers, connections = [], []
    try:
        for node_id, node in state.nodes.config.items():
            connector = object.__new__(Connector)
            connector.identity = {'nodeId': node_id}
            connector.router = httpx.AsyncClient(base_url=node.url, headers={'X-Atlas-Token': 'test-router'},
                                                timeout=httpx.Timeout(65, connect=5))
            connections.append(connector.router)
            await state.nodes.clients[node_id].aclose()
            state.nodes.clients[node_id] = ChannelClient(state.channel, node_id)
            async def pump(n=node_id, c=connector):
                while True:
                    work = await state.channel.poll(n, wait=.1)
                    if work:
                        result = await c.execute(work)
                        state.channel.complete(n, work['id'], result['status'], base64.b64decode(result['body']))
            workers.append(asyncio.create_task(pump()))
        yield network
        for task in workers:
            if task.done():
                task.result()
    finally:
        for task in workers:
            task.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
        for client in connections:
            await client.aclose()


async def test_real_http_images_negotiation_proxy_and_text_compatibility(image_network, monkeypatch):
    from pydantic import BaseModel, Field
    from atlas_router.backends.stub import StubSession
    from atlas_gate.gate.crypto import verify_profile

    client, app, routers, settings, creds, other = image_network
    captured = []
    original = StubSession.tool_result

    async def receive(self, call_id, content, is_error=False, *, attachments=None):
        captured.append({'callId': call_id, 'content': content, 'isError': is_error, 'attachments': attachments})
        return await original(self, call_id, content, is_error)

    monkeypatch.setattr(StubSession, 'tool_result', receive)
    # Scenario backend keeps deterministic inference, reports the same fixed-node
    # media support as Claude; this tests actual HTTP schemas/proxy, not the SDK.
    async def logged_in():
        return {'loggedIn': True}

    for router in routers:
        monkeypatch.setattr(router.state.backend, 'name', 'claude')
        monkeypatch.setattr(router.state.cli, 'auth_status', logged_in)
    await app.state.gate.reload()
    config = (await client.get('/harness/settings')).json()
    profile = verify_profile(config['profile_jws'], creds['profile_signing_key'])
    assert any((m.get('attachments') or {}).get('toolResultImages') is True for m in profile['models'])

    payload = {'system': 'test', 'model': 'stub-fast', 'toolResultImages': True,
               'tools': [{'name': 'echo', 'description': 'echo', 'parameters': {'type': 'object'}}]}
    created = await client.post('/harness/agent/sessions', json=payload)
    assert created.status_code == 200, created.text
    assert created.json()['toolResultImages'] is True
    sid = created.json()['id']
    caps = (await client.get(f'/harness/agent/sessions/{sid}/attachments')).json()['attachments']
    assert caps['toolResultImages'] is True
    prompt = await client.post(f'/harness/agent/sessions/{sid}/prompt?mode=async', json={'id': 'image', 'text': 'call:echo'})
    assert prompt.status_code == 202, prompt.text
    call = next(e for e in await events(client, sid, 'image', False) if e['type'] == 'tool_call')
    image = {'kind': 'image', 'filename': 'page.png', 'mediaType': 'image/png', 'data': 'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4//8/AAX+Av4N70a4AAAAAElFTkSuQmCC', 'sizeBytes': 69}
    valid = {'callId': call['callId'], 'content': 'page identity', 'isError': False, 'attachments': [image]}
    for attachment in (dict(image, kind='pdf'), dict(image, data='bad-base64'), dict(image, mediaType='text/html')):
        refused = await client.post(f'/harness/agent/sessions/{sid}/tool_result', json=dict(valid, attachments=[attachment]))
        assert refused.status_code == 422, refused.text
        assert refused.json()['error']['code'] == 'attachment_invalid'
        assert captured == []
    refused = await client.post(f'/harness/agent/sessions/{sid}/tool_result', json=dict(valid, attachments=[image] * (caps['maxFiles'] + 1)))
    assert refused.status_code == 422 and refused.json()['error']['code'] == 'attachment_limit'
    assert captured == []
    state = app.state.gate
    target = f'/harness/agent/sessions/{sid}/tool_result'
    real_request = state.nodes.request
    forwarded = []
    fault = 'transient'

    async def probe(node, method, path, **kwargs):
        if path.endswith('/tool_result') and method == 'POST':
            forwarded.append(path)
        if path.endswith('/attachments') and fault == 'transient':
            return httpx.Response(503)
        response = await real_request(node, method, path, **kwargs)
        if path.endswith('/attachments') and fault == 'revoke':
            for m in state.bodies['test-org']['models']:
                if m['model'] == 'stub-fast':
                    m['enabled'] = False
        return response

    monkeypatch.setattr(state.nodes, 'request', probe)
    unavailable = await client.post(target, json=valid)
    assert unavailable.status_code == 503 and unavailable.json()['error']['code'] == 'attachment_capabilities_unavailable'
    fault = 'revoke'
    denied = await client.post(target, json=valid)
    assert denied.status_code == 403 and denied.json()['error']['code'] == 'policy_denied'
    assert not forwarded and not captured
    for m in state.bodies['test-org']['models']:
        if m['model'] == 'stub-fast':
            m['enabled'] = True
    fault = None
    accepted = await client.post(target, json=valid)
    assert accepted.status_code == 200, accepted.text
    repeat = await client.post(target, json=valid)
    assert repeat.status_code == 200 and repeat.json() == accepted.json()
    changed = dict(valid, attachments=[dict(image, data='QUJD')])
    conflict = await client.post(target, json=changed)
    assert conflict.status_code == 409, conflict.text
    assert len(forwarded) == 1
    assert captured == [valid]
    await events(client, sid, 'image', True)

    class OldMiddleCreate(BaseModel):
        system: str
        model: str
        tools: list[dict] = Field(default_factory=list)

    old_payload = OldMiddleCreate.model_validate(payload).model_dump()
    assert 'toolResultImages' not in old_payload
    old_created = await client.post('/harness/agent/sessions', json=old_payload)
    assert old_created.status_code == 200, old_created.text
    assert old_created.json()['toolResultImages'] is False
    old_sid = old_created.json()['id']
    assert (await client.get(f'/harness/agent/sessions/{old_sid}/attachments')).json()['attachments']['toolResultImages'] is False
    # Global node support is still true; the bound negotiation controls media.
    assert all(node_attachments(s)['toolResultImages'] for s in app.state.gate.nodes.snapshots.values())
    started = await client.post(f'/harness/agent/sessions/{old_sid}/prompt?mode=async', json={'id': 'old', 'text': 'call:echo'})
    assert started.status_code == 202
    old_call = next(e for e in await events(client, old_sid, 'old', False) if e['type'] == 'tool_call')
    refused = await client.post(f'/harness/agent/sessions/{old_sid}/tool_result', json=dict(valid, callId=old_call['callId']))
    assert refused.status_code == 422 and refused.json()['error']['code'] == 'unsupported_media'
    headers = {'X-Atlas-Tool-Result-Turn':'old', 'Idempotency-Key':f"tool-result:{old_sid}:{old_call['callId']}"}
    refused = await client.post(f'/harness/agent/sessions/{old_sid}/tool_result',
                                json=dict(valid, callId=old_call['callId']), headers=headers)
    assert refused.status_code == 422 and refused.json()['error']['code'] == 'unsupported_media'
    assert len(captured) == 1
    text = {'callId': old_call['callId'], 'content': 'exact legacy text', 'isError': True}
    accepted = await client.post(f'/harness/agent/sessions/{old_sid}/tool_result', content=json.dumps(text).encode(), headers={'Content-Type': 'application/json'})
    assert accepted.status_code == 200, accepted.text
    assert captured[-1] == dict(text, attachments=None)
    await events(client, old_sid, 'old', True)

    # Reopen the persistent Gate store on the direct transport. No callback
    # should reach Router on an identical delivery after a client crash.
    if not workers_on_connector(state):
        from atlas_gate.main import create_app
        from .test_network_gate import serve

        await state.close()
        reopened = create_app(settings)
        async with serve(reopened) as url, httpx.AsyncClient(
                base_url=url, headers={'Authorization': 'Bearer ' + creds['device_token']}) as restored:
            await reopened.state.gate.ready.wait()
            prefix = f'/harness/agent/sessions/{sid}'
            assert (await restored.get(prefix+'/attachments')).json()['attachments']['toolResultImages'] is True
            response = await restored.post(target, json=valid)
            assert response.status_code == 200 and response.json() == accepted.json()
            assert len(captured) == 2  # one image and one legacy text
            other_caps = await restored.get(f'/harness/agent/sessions/{old_sid}/attachments')
            assert other_caps.json()['attachments']['toolResultImages'] is False


def workers_on_connector(state):
    from atlas_gate.gate.node_channel import ChannelClient
    return any(isinstance(c, ChannelClient) for c in state.nodes.clients.values())


@pytest.mark.parametrize('field', ['device_id', 'node_id', 'boot_id', 'local_id', 'model',
                                    'sdk_id', 'sdk_alias', 'roles', 'status'])
async def test_image_owner_must_still_match_after_suspension(monkeypatch, field):
    from atlas_gate.gate import agent
    device = SimpleNamespace(org='org', user_id='owner', device_id='dev')
    before = dict(id='session', org='org', device_id='dev', node_id='node', boot_id='boot',
                  local_id='local', model='vision', sdk_id='native', sdk_alias='alias',
                  roles='[]', status='ready')
    after = {**before, field:'changed'}
    state = SimpleNamespace(routing=SimpleNamespace(get=lambda *args: after))

    async def current(request):
        return device

    monkeypatch.setattr(agent, 'require_device', current)
    with pytest.raises(GateError) as failed:
        await agent._check_image_owner(state, before, device, None)
    assert failed.value.code == 'router_identity_mismatch'


@pytest.mark.parametrize('flag', [None, False, 'true', True])
async def test_cold_router_cannot_promote_an_old_creation(flag):
    from atlas_gate.gate import agent
    caps = dict(schemaVersion=1, text=True, image=True, pdfNative=True, toolResultImages=True,
                documentPages=True, agentDocumentTools=False, maxFiles=8, maxRawBytes=15000000,
                maxTotalBytes=20000000, maxTextChars=None, maxPdfPages=500, maxPagePixels=4000000)

    async def response(*args, **kwargs):
        return httpx.Response(200, json={'capabilities':caps})

    state = SimpleNamespace(nodes=SimpleNamespace(request=response))
    binding = dict(id='sid', node_id='node', boot_id='boot', local_id='local',
                   response=json.dumps({} if flag is None else {'toolResultImages':flag}))
    actual = await agent._bound_attachments(state, binding)
    assert actual['toolResultImages'] is (flag is True)
