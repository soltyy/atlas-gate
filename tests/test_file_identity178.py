"""Only Router identity may be retained across catalog requests. No SDK or external network."""
import asyncio

import httpx
import pytest

from .test_discovery import configured
from .test_file_predispatch import BOOT, NODE, PATH, SID, URL, upload_case


async def test_serial_rare_and_concurrent_catalog_gets_share_only_the_router_pin(upload_case, monkeypatch):
    client, gate, _, _ = upload_case
    nodes = gate.nodes
    second = SID+'-second'
    gatesid = gate.store._one('SELECT * FROM router_bindings WHERE id=?', (SID,))
    gate.store._exec("""INSERT INTO router_bindings
        (id,device_id,org,route,node_id,boot_id,local_id,model,roles,status,created,sdk_alias)
        VALUES (?,?,'first','private-route',?,?,'local2','gpt-6.1-sol','[]','ready',1,'history2')""",
        (second, gatesid['device_id'], NODE, BOOT))
    identity_started, release_identity = asyncio.Event(), asyncio.Event()
    calls = []

    async def router(request):
        path = request.url.path
        assert request.method == 'GET'
        calls.append(path)
        if path == '/v1/node/identity':
            identity_started.set()
            await release_identity.wait()
            return httpx.Response(200, json=dict(nodeId=NODE, bootId=BOOT, protocolVersion=1))
        assert request.headers['X-Atlas-Node'] == NODE and request.headers['X-Atlas-Boot'] == BOOT
        assert path in (PATH, '/v1/sessions/local2/files')
        return httpx.Response(200, json={'files': []})

    async with httpx.AsyncClient(base_url='http://127.0.0.1:1', transport=httpx.MockTransport(router)) as upstream:
        monkeypatch.setitem(nodes.clients, NODE, upstream)
        one = URL+'/files'
        two = '/harness/agent/sessions/'+second+'/files'
        pending = [asyncio.create_task(client.get(one if n % 2 == 0 else two)) for n in range(8)]
        await asyncio.wait_for(identity_started.wait(), 2)
        release_identity.set()
        assert all(r.status_code == 200 for r in await asyncio.gather(*pending))
        # Expired/absent SDK state even across an arbitrarily distant next observation.
        nodes.snapshots.pop(NODE, None)
        import atlas_gate.gate.nodes as module
        from types import SimpleNamespace
        import time
        monkeypatch.setattr(module, 'time', SimpleNamespace(monotonic=lambda: time.monotonic()+86400, time=time.time))
        assert (await client.get(one)).status_code == 200
        assert (await client.get(two)).status_code == 200
    assert calls.count('/v1/node/identity') == 1
    assert calls.count(PATH) == 5 and calls.count('/v1/sessions/local2/files') == 5
    assert NODE not in nodes.snapshots


@pytest.mark.parametrize('obstacle', ['restart', 'foreign_native', 'wrong_node', 'other_409', 'network', '503', 'same_boot'])
async def test_exact_boot_refusal_recovers_once_with_original_native_owner(upload_case, monkeypatch, obstacle):
    client, gate, _, _ = upload_case
    gate.store._exec("UPDATE router_bindings SET sdk_id='original-native' WHERE id=?", (SID,))
    history = 'original-native'
    boot = BOOT
    calls = []
    reject = False

    async def router(request):
        path = request.url.path
        calls.append((request.method,path,request.headers.get('X-Atlas-Boot')))
        assert request.method == 'GET'
        if path == '/v1/node/identity':
            return httpx.Response(200,json=dict(nodeId='foreign' if reject and obstacle == 'wrong_node' else NODE,
                                                bootId=boot, protocolVersion=1))
        assert request.headers['X-Atlas-Node'] == NODE
        if path == '/v1/sessions/local/reconcile':
            assert request.headers['X-Atlas-Boot'] == boot
            return httpx.Response(200,json=dict(nodeId=NODE,id='local',bootId=boot,sdkSessionId=history))
        assert path == PATH
        if reject and obstacle == 'network':
            raise httpx.ReadError('synthetic lost GET',request=request)
        if reject and obstacle == '503':
            return httpx.Response(503,json={'detail':'busy'})
        if reject and obstacle == 'other_409':
            return httpx.Response(409,json={'detail':'unrelated'})
        if request.headers['X-Atlas-Boot'] != boot or reject and obstacle == 'same_boot':
            return httpx.Response(409,json={'detail':'session_suspended: Router перезапущен'})
        return httpx.Response(200,json={'files':[]})
    async with httpx.AsyncClient(base_url='http://127.0.0.1:1', transport=httpx.MockTransport(router)) as upstream:
        monkeypatch.setitem(gate.nodes.clients,NODE,upstream)
        assert (await client.get(URL+'/files')).status_code == 200
        calls.clear()
        if obstacle != 'same_boot':
            boot = 'new-boot'
        if obstacle == 'foreign_native':
            history = 'foreign'
        reject = True
        result = await client.get(URL+'/files')
        assert result.status_code == (200 if obstacle == 'restart' else 503 if obstacle in ('network','503','wrong_node') else 409)
        assert [x[1] for x in calls] == {
            'restart':[PATH,'/v1/node/identity','/v1/sessions/local/reconcile',PATH],
            'foreign_native':[PATH,'/v1/node/identity','/v1/sessions/local/reconcile'],
            'wrong_node':[PATH,'/v1/node/identity'], 'same_boot':[PATH,'/v1/node/identity'],
            'network':[PATH],'503':[PATH],'other_409':[PATH]}[obstacle]
        if obstacle in ('network','503','other_409'):
            calls.clear()
            reject = False
            boot = BOOT
            assert (await client.get(URL+'/files')).status_code == 200
            assert [x[1] for x in calls]==['/v1/node/identity',PATH]
    saved = gate.store._one('SELECT boot_id,sdk_id FROM router_bindings WHERE id=?',(SID,))
    assert saved == {'boot_id':'new-boot' if obstacle == 'restart' else BOOT,'sdk_id':'original-native'}


async def test_legacy_router_keeps_only_original_discovery_freshness(upload_case, monkeypatch):
    client, gate, peer, _ = upload_case
    peer.sdk_status = 200
    paths = []

    async def router(request):
        path = request.url.path
        paths.append(path)
        assert request.method == 'GET'
        if path == '/v1/node/identity':
            return httpx.Response(404, json={'detail': 'Not Found'})
        if path == '/v1/node':
            return peer.handle(request)
        assert path == PATH and request.headers['X-Atlas-Boot'] == BOOT
        return httpx.Response(200, json={'files': []})

    async with httpx.AsyncClient(base_url='http://127.0.0.1:1', transport=httpx.MockTransport(router)) as upstream:
        monkeypatch.setitem(gate.nodes.clients, NODE, upstream)
        assert (await client.get(URL+'/files')).status_code == 200
        assert paths == ['/v1/node/identity', '/v1/node', PATH]
        paths.clear()
        source = gate.nodes.snapshots[NODE]
        observed = source['observed']
        assert (await client.get(URL+'/files')).status_code == 200
        assert paths == [PATH] and source['observed'] == observed
        paths.clear()
        source['observed'] = 0
        assert (await client.get(URL+'/files')).status_code == 200
        assert paths == ['/v1/node/identity', '/v1/node', PATH]
