"""Ordinary file retry with an enrolled, unmodified Router connector on loopback."""
import asyncio
import hashlib
import json

import httpx

from atlas_gate.sdk_tools import SdkTools
from .test_file_predispatch import BODY, HEADERS, KEY
from .test_network_gate import network
from .test_steering90 import connector_node


async def test_connector_owner_missing_then_exact_upload_once(network, monkeypatch, tmp_path):
    client, app, routers, _, credentials, other = network
    gate = app.state.gate
    gate.nodes.config['b'].enabled = False
    owner = routers[0]
    original_open = owner.state.backend.open_session

    async def logged_in():
        return {'loggedIn': True}

    async def open_stub(*args, sdk_tools=None, **kwargs):
        return await original_open(*args, **kwargs)

    # The stub never calls a model; only file capability negotiation is enabled.
    monkeypatch.setattr(owner.state.backend, 'name', 'claude')
    monkeypatch.setattr(owner.state.cli, 'auth_status', logged_in)
    monkeypatch.setattr(owner.state.backend, 'open_session', open_stub)
    monkeypatch.setattr(owner.state.files, 'available', lambda: True)
    gate.orgs['test-org'].sdk_tools = SdkTools(files=True)
    task, connector = await connector_node(client, gate, tmp_path, return_connector=True)
    try:
        created = await client.post('/harness/agent/sessions', json={'model': 'stub-fast', 'sdkTools': {'files': True}})
        assert created.status_code == 200, created.text
        sid = created.json()['id']
        binding = gate.store._one('SELECT * FROM router_bindings WHERE id=?', (sid,))
        assert binding['node_id'] == 'a'
        prefix = '/harness/agent/sessions/' + sid
        downstream = '/v1/sessions/' + binding['local_id'] + '/files'
        command = hashlib.sha256((credentials['device_id'] + ':' + KEY).encode()).hexdigest()
        journal_path = '/v1/commands/' + command
        uploads, sent_bytes = [], []
        lost = True
        router_request = connector.router.request

        async def route(method, path, **kwargs):
            if (method, path) == ('POST', downstream):
                hdr = httpx.Headers(kwargs['headers'])
                uploads.append((hdr['Idempotency-Key'], hdr['X-Atlas-Node'], hdr['X-Atlas-Boot'], kwargs['content']))
                if lost:
                    return httpx.Response(502, json={'detail': 'link lost before Router received body'})
                sent_bytes.append(kwargs['content'])
            return await router_request(method, path, **kwargs)

        monkeypatch.setattr(connector.router, 'request', route)
        first = await client.post(prefix + '/files', headers=HEADERS, content=BODY)
        assert first.status_code == 503 and first.json()['error']['code'] == 'command_outcome_unknown'
        assert owner.state.journal.command(command) is None and not sent_bytes
        lost = False
        original_request = gate.nodes.request

        async def unowned_reply(node, method, path, **kwargs):
            if path == journal_path and method == 'GET':
                # Exactly the body sent by Router, but outside its completed work record.
                return httpx.Response(404, json={'detail': 'command_not_found'},
                                      headers={'X-Atlas-Transport-Contract': '2'})
            return await original_request(node, method, path, **kwargs)

        with monkeypatch.context() as proxy:
            proxy.setattr(gate.nodes, 'request', unowned_reply)
            status = await client.get(prefix + '/commands', params={'requestId': KEY})
            assert status.status_code in (202, 503) and status.json().get('receiptState') != 'missing'
            blocked = await client.post(prefix + '/files', headers=HEADERS, content=BODY)
            assert blocked.status_code == 503 and len(uploads) == 1
        foreign = await client.post(prefix + '/files', headers={**HEADERS, 'Authorization': 'Bearer '+other['device_token']},
                                    content=BODY)
        assert foreign.status_code == 404 and not sent_bytes
        status = await client.get(prefix + '/commands', params={'requestId': KEY})
        assert status.status_code == 202 and status.json()['receiptState'] == 'missing'
        rows = gate.store._all("SELECT node_id,response,response_headers FROM node_work WHERE method='GET' "
                               "AND path=? AND state='complete' AND status=404", (journal_path,))
        assert rows and all(row['node_id'] == 'a' and json.loads(row['response']) == {'detail': 'command_not_found'}
                            and 'x-atlas-journal-read' not in json.loads(row['response_headers']) for row in rows)
        accepted = await client.post(prefix + '/files', headers=HEADERS, content=BODY)
        assert accepted.status_code == 200, accepted.text
        assert accepted.json()['requestId'] == KEY and accepted.headers['X-Atlas-Command-Id'] == command
        assert (await client.post(prefix + '/files', headers=HEADERS, content=BODY)).json() == accepted.json()
        assert uploads == [(command, 'a', binding['boot_id'], BODY)] * 2 and sent_bytes == [BODY]
        assert owner.state.journal.command(command)['state'] == 'complete'
        assert [f['sha256'] for f in (await client.get(prefix + '/files')).json()['files']] == [
            hashlib.sha256(b'\x00\x01').hexdigest()]
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
