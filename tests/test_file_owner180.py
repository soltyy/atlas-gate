"""GET catalog during SDK resume. Real Gate HTTP/SQLite and a synthetic Router."""
import asyncio
import json

import httpx
import pytest

from atlas_gate.sdk_tools import SdkTools
from .test_discovery import configured
from .test_file_predispatch import ACK, BODY, BOOT, NODE, PATH, SID, URL, upload, upload_case
from .test_probe_isolation144 import info


@pytest.mark.parametrize('first', ['sync', 'catalog'])
async def test_resumed_catalog_and_sync_share_one_history(upload_case, monkeypatch, first):
    client, gate, peer, _ = upload_case
    native = 'native-history'
    gate.store._exec('UPDATE router_bindings SET sdk_id=? WHERE id=?', (native, SID))
    catalog_started, sync_started = asyncio.Event(), asyncio.Event()
    release_catalog, release_sync = asyncio.Event(), asyncio.Event()
    writes, reads = [], []
    model = 'gpt-6.1-sol'
    resumed = '/v1/sessions/successor'

    async def router(request):
        path = request.url.path
        if request.method == 'POST':
            writes.append(path)
        if path == '/v1/node':
            return httpx.Response(200, json=dict(info(NODE), models=[{'value': model}],
                sdkTools={'files': {'supported': True}}))
        if path == '/v1/sessions':
            body = json.loads(request.content)
            assert body['resumeSessionId'] == native
            return httpx.Response(200, json=dict(id='successor', resumed=True, sdkTools=body['sdkTools']))
        if path.endswith('/reconcile'):
            local = path.split('/')[-2]
            if local == 'successor':
                reads.append(path)
                sync_started.set()
                await release_sync.wait()
            return httpx.Response(200, json=dict(id=local, bootId=BOOT, nodeId=NODE,
                sdkSessionId=native, closed=local == 'local', sessionRecovery={'busy': False}))
        if path == resumed + '/files':
            assert request.method == 'GET' and request.headers['X-Atlas-Boot'] == BOOT
            reads.append(path)
            catalog_started.set()
            await release_catalog.wait()
            assert json.loads(peer.uploads[0][-1]) == json.loads(BODY)
            return httpx.Response(200, json={'files': peer.receipt['response']['files']})
        if path == resumed + '/prompt':
            assert json.loads(request.content)['text'] == ACK['files'][0]['sha256']
            return httpx.Response(202, json={'turnId': 'once'})
        if path == resumed + '/turns/once/events':
            events = [{'seq': 1, 'type': 'session', 'sessionId': native},
                      {'seq': 2, 'type': 'result', 'id': 'once', 'ok': True, 'usage': {'output_tokens': 1}}]
            return httpx.Response(200, json={'events': events, 'done': True, 'nextAfter': 2, 'state': 'done'})
        return peer.handle(request)

    async with httpx.AsyncClient(base_url='http://127.0.0.1:1', transport=httpx.MockTransport(router)) as upstream:
        monkeypatch.setitem(gate.nodes.clients, NODE, upstream)
        assert (await upload(client)).status_code == 200
        gate.store._exec("UPDATE router_bindings SET status='closed' WHERE id=?", (SID,))
        opened = await client.post('/harness/agent/sessions', json={
            'model': model, 'tools': [], 'resumeSessionId': 'history', 'allowHistoryFallback': False})
        assert opened.status_code == 200 and opened.json()['resumed'] is True, opened.text
        sid = opened.json()['id']
        url = '/harness/agent/sessions/' + sid
        binding = gate.store._one('SELECT * FROM router_bindings WHERE id=?', (sid,))
        assert binding['sdk_id'] is None and binding['resume_sdk_id'] == native

        catalog = asyncio.create_task(client.get(url + '/files'))
        sync = asyncio.create_task(gate.routing.sync_bindings(binding['device_id']))
        try:
            await asyncio.wait_for(asyncio.gather(sync_started.wait(), catalog_started.wait()), 5)
            if first == 'sync':
                release_sync.set()
                await sync
            else:
                release_catalog.set()
                await catalog
        finally:
            release_catalog.set()
            release_sync.set()
            result, _ = await asyncio.gather(catalog, sync)
        assert result.status_code == 200 and result.json()['files'] == ACK['files'], result.text
        assert gate.store._one('SELECT sdk_id FROM router_bindings WHERE id=?', (sid,))['sdk_id'] == native
        assert reads.count(resumed + '/files') == 1
        assert reads.count(resumed + '/reconcile') == (2 if first == 'sync' else 1)

        prompt = {'id': 'once', 'text': result.json()['files'][0]['sha256']}
        for _ in range(2):
            assert (await client.post(url + '/prompt?mode=async', json=prompt)).status_code == 202
            page = (await client.get(url + '/turns/once/events')).json()
            assert page['events'][0]['sessionId'] == binding['sdk_alias']
            assert page['done'] and page['events'][-1]['ok']
        assert writes == [PATH, '/v1/sessions', resumed + '/prompt']
        assert gate.store._one("SELECT count(*) n FROM usage WHERE session_id=?", (sid,))['n'] == 1
        assert gate.store._one("SELECT count(*) n FROM router_usage_receipts WHERE session_id=?", (sid,))['n'] == 1


async def test_legacy_catalog_without_a_file_grant_remains_observable(upload_case, monkeypatch):
    client, gate, peer, _ = upload_case
    gate.orgs['first'].sdk_tools = SdkTools(files=False)

    def router(request):
        if request.url.path == PATH:
            return httpx.Response(200, json={'files': []})
        return peer.handle(request)

    async with httpx.AsyncClient(base_url='http://127.0.0.1:1', transport=httpx.MockTransport(router)) as upstream:
        monkeypatch.setitem(gate.nodes.clients, NODE, upstream)
        assert (await client.get(URL + '/files')).status_code == 200


@pytest.mark.parametrize('change,status', [
    ('sdk_id', 409), ('node_id', 409), ('boot_id', 409), ('local_id', 409), ('sdk_alias', 409),
    ('id', 404), ('device_id', 404), ('org', 404), ('status', 404),
    ('device_revoked', 401), ('files_revoked', 403), ('foreign_native', 409),
    ('wrong_boot', 409), ('wrong_node', 409), ('wrong_local', 409), ('closed', 409),
    ('missing_native', 409), ('changed_pin', 409), ('existing_native', 409), ('malformed', 409),
])
async def test_catalog_rejects_changed_or_unproven_owner(upload_case, monkeypatch, change, status):
    client, gate, peer, _ = upload_case
    calls = []
    if change == 'existing_native':
        gate.store._exec("UPDATE router_bindings SET sdk_id='previous' WHERE id=?", (SID,))
    if change == 'changed_pin':
        gate.store._exec("UPDATE router_bindings SET resume_sdk_id='previous', response=? WHERE id=?",
                         (json.dumps({'resumed': True}), SID))
    if change == 'files_revoked':
        gate.store._exec('UPDATE router_bindings SET response=? WHERE id=?',
                         (json.dumps({'sdkTools': {'files': True}}), SID))

    def router(request):
        assert request.method == 'GET'
        path = request.url.path
        calls.append(path)
        if path == PATH:
            gate.store._exec("UPDATE router_bindings SET sdk_id='native' WHERE id=?", (SID,))
            return httpx.Response(200, json={'files': ACK['files']})
        if path.endswith('/reconcile'):
            assert request.headers['X-Atlas-Node'] == NODE and request.headers['X-Atlas-Boot'] == BOOT
            evidence = dict(id='local', nodeId=NODE, bootId=BOOT, sdkSessionId='native', closed=False)
            wrong = {'wrong_boot': 'bootId', 'wrong_node': 'nodeId', 'wrong_local': 'id',
                     'foreign_native': 'sdkSessionId'}
            if change in wrong:
                evidence[wrong[change]] = 'changed'
            elif change == 'closed':
                evidence['closed'] = True
            elif change == 'missing_native':
                evidence.pop('sdkSessionId')
            elif change == 'malformed':
                return httpx.Response(200, content=b'not JSON')
            elif change == 'device_revoked':
                gate.store.device_revoke(gate.store._one('SELECT device_id FROM router_bindings WHERE id=?', (SID,))['device_id'])
            elif change == 'files_revoked':
                gate.orgs['first'].sdk_tools = SdkTools(files=False)
            elif change != 'changed_pin':
                # Simulate a second transition during the final pinned observation.
                gate.store._exec(f'UPDATE router_bindings SET {change}=? WHERE id=?',
                                 ('closed' if change == 'status' else 'changed', SID))
            return httpx.Response(200, json=evidence)
        return peer.handle(request)

    async with httpx.AsyncClient(base_url='http://127.0.0.1:1', transport=httpx.MockTransport(router)) as upstream:
        monkeypatch.setitem(gate.nodes.clients, NODE, upstream)
        result = await client.get(URL + '/files')
        assert result.status_code == status, result.text
        assert 'files' not in result.json()
        assert calls.count(PATH) == 1
        assert calls.count('/v1/sessions/local/reconcile') == int(change != 'existing_native')
