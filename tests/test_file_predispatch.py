"""Gate HTTP and durable SQLite, synthetic Router, no SDK or external requests."""
import asyncio
import hashlib
import json
import socket
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI, Request

from atlas_gate.gate.nodes import Node
from atlas_gate.main import create_app
from .test_discovery import configured, enroll
from .test_network_gate import serve
from .test_probe_isolation144 import info


SID = 'file-session'
NODE = 'file-router'
BOOT = 'boot-' + NODE
PATH = '/v1/sessions/local/files'
URL = '/harness/agent/sessions/' + SID
KEY = 'original-upload'
HEADERS = {'Idempotency-Key': KEY, 'Content-Type': 'application/json'}
BODY = b'{"id":"original-upload","attachments":[{"kind":"file","filename":"x.bin","mediaType":"application/octet-stream","data":"AAE="}]}'
ACK = {'requestId': KEY, 'files': [{'id': hashlib.sha256(b'\x00\x01').hexdigest(),
       'sha256': hashlib.sha256(b'\x00\x01').hexdigest(), 'sizeBytes': 2}]}
LEGACY_503 = {'error': {'code': 'node_unavailable', 'message': 'идентичность Router не подтверждена',
                        'deliveryState': 'not_sent'}}


class FileRouter:
    def __init__(self, node_id=NODE):
        self.node_id = node_id
        self.sdk_status = 503
        self.boot = BOOT
        self.receipt = None
        self.prove_missing = True
        self.on_receipt = None
        self.drop_reply = False
        self.uploads = []
        self.lookups = []

    def attach(self, gate):
        node = Node(node_id=self.node_id, url='http://127.0.0.1:1', token_env='SYNTHETIC',
                    orgs=['first'], routes=['private-route'], account_group=self.node_id)
        gate.nodes.config[self.node_id] = node
        gate.nodes.clients[self.node_id] = httpx.AsyncClient(base_url=node.url, transport=httpx.MockTransport(self.handle))

    def handle(self, request):
        path = request.url.path
        if request.method == 'GET' and path == '/v1/node':
            return httpx.Response(self.sdk_status, json=dict(info(self.node_id), bootId=self.boot))
        if request.method == 'GET' and path == '/v1/node/identity':
            return httpx.Response(200, json={'nodeId': self.node_id, 'bootId': self.boot, 'protocolVersion': 1})
        if request.method == 'GET' and path == '/v1/sessions/local/reconcile':
            return httpx.Response(200, json={'id': 'local', 'nodeId': self.node_id, 'bootId': self.boot, 'closed': False})
        if request.method == 'GET' and path.startswith('/v1/commands/'):
            key = path.split('/')[-1]
            self.lookups.append(key)
            proof = {'X-Atlas-Journal-Read': '1', 'X-Atlas-Node': self.node_id, 'X-Atlas-Boot': self.boot}
            if self.on_receipt is not None:
                self.on_receipt()
            if self.receipt is None:
                return httpx.Response(404, json={'detail': 'command_not_found'},
                                      headers=proof if self.prove_missing else {})
            return httpx.Response(200, json={'requestId': key, **self.receipt}, headers=proof)
        assert (request.method, path) == ('POST', PATH)
        self.uploads.append((request.headers['Idempotency-Key'], request.headers['X-Atlas-Node'],
                             request.headers['X-Atlas-Boot'], request.content))
        self.receipt = {'state': 'complete', 'status': 200, 'response': ACK}
        if self.drop_reply:
            raise httpx.ReadError('reply lost after ingestion', request=request)
        return httpx.Response(200, json=ACK)


@pytest.fixture
async def upload_case(configured):
    client, gate, _ = configured
    credentials = await enroll(client)
    client.headers['Authorization'] = 'Bearer ' + credentials['device_token']
    peer = FileRouter()
    peer.attach(gate)
    gate.store._exec('''INSERT INTO router_bindings
        (id,device_id,org,route,node_id,boot_id,local_id,model,roles,status,created,sdk_alias)
        VALUES (?,?,'first','private-route',?,?,'local','gpt-6.1-sol','[]','ready',1,'history')''',
        (SID, credentials['device_id'], NODE, BOOT))
    command = hashlib.sha256((credentials['device_id'] + ':' + KEY).encode()).hexdigest()
    return client, gate, peer, command


async def upload(client, body=BODY):
    return await client.post(URL + '/files', headers=HEADERS, content=body)


async def lookup(client):
    return await client.get(URL + '/commands', params={'requestId': KEY})


async def test_exact_key_recovers_preflight_refusal_after_gate_restart(upload_case):
    client, gate, peer, command = upload_case
    first = await upload(client)
    assert first.status_code == 503 and first.json()['error']['code'] == 'command_outcome_unknown'
    assert first.headers.get('X-Atlas-Command-State') != 'complete'
    prior = await lookup(client)
    assert prior.status_code == 202 and prior.json()['commandId'] == command
    assert prior.json()['state'] == 'pending' and not peer.uploads
    peer.sdk_status = 200
    await gate.close()
    app = create_app(gate.settings)
    async with serve(app) as origin, httpx.AsyncClient(base_url=origin, headers=client.headers) as restored:
        new_gate = app.state.gate
        await new_gate.ready.wait()
        peer.attach(new_gate)
        other = await enroll(restored)
        foreign = await restored.post(URL + '/files', content=BODY, headers={
            **HEADERS, 'Authorization': 'Bearer ' + other['device_token']})
        assert foreign.status_code == 404
        conflict = await upload(restored, BODY.replace(b'x.bin', b'y.bin'))
        assert conflict.status_code == 409 and conflict.json()['error']['code'] == 'idempotency_conflict'
        observed = await lookup(restored)
        assert observed.status_code == 202 and observed.json()['receiptState'] == 'missing'
        assert not peer.uploads
        replies = await asyncio.gather(upload(restored), upload(restored))
        assert all(r.status_code == 200 and r.json() == ACK for r in replies)
        cached = await lookup(restored)
        assert cached.status_code == 200 and cached.json() == ACK
        assert cached.headers['X-Atlas-Command-Id'] == command and cached.headers['X-Atlas-Command-State'] == 'complete'
        assert peer.lookups and set(peer.lookups) == {command}
        assert peer.uploads == [(command, NODE, BOOT, BODY)]
        assert new_gate.store._all('SELECT id,session_id,node_id,boot_id,state FROM router_operations') == [
            {'id': command, 'session_id': SID, 'node_id': NODE, 'boot_id': BOOT, 'state': 'complete'}]


@pytest.mark.parametrize('obstacle', ['other_boot', 'unattributed_404', 'tombstone', 'binding_closed_during_lookup',
                                     'another_node_same_boot'])
async def test_retry_requires_own_missing_receipt_and_live_binding(upload_case, obstacle):
    client, gate, peer, _ = upload_case
    assert (await upload(client)).status_code == 503
    peer.sdk_status = 200
    other = None
    if obstacle == 'other_boot':
        peer.boot = 'different-boot'
    elif obstacle == 'unattributed_404':
        peer.prove_missing = False
    elif obstacle == 'tombstone':
        peer.receipt = {'state': 'expired', 'status': None, 'response': None}
    elif obstacle == 'another_node_same_boot':
        other = FileRouter('neighbour')
        other.sdk_status = 200
        other.attach(gate)
        gate.store._exec("UPDATE router_bindings SET node_id=? WHERE id=?", (other.node_id, SID))
    else:
        peer.on_receipt = lambda: gate.store._exec("UPDATE router_bindings SET status='closed' WHERE id=?", (SID,))
    retry = await upload(client)
    assert retry.status_code >= 400 and not peer.uploads
    assert other is None or not other.uploads
    assert retry.headers.get('X-Atlas-Command-State') != 'complete'


@pytest.mark.parametrize('source', ['legacy_complete', 'nonretryable_preflight'])
async def test_no_retry_from_unproven_or_permanent_refusal(upload_case, source):
    client, gate, peer, command = upload_case
    if source == 'nonretryable_preflight':
        peer.sdk_status = 401
        first = await upload(client)
        assert first.status_code == 503
    else:
        # A pre-fix Gate cached this untyped reply. The same bytes can also come
        # from a relay; only a new local pre-dispatch observation authorizes recovery.
        binding = gate.store._one('SELECT * FROM router_bindings WHERE id=?', (SID,))
        owner = SimpleNamespace(device_id=binding['device_id'], org=binding['org'])
        row, fresh = gate.operations.begin(owner, binding, 'POST', PATH, json.loads(BODY), KEY)
        assert fresh and row['id'] == command
        gate.operations.complete(command, httpx.Response(503, json=LEGACY_503))
    peer.sdk_status = 200
    saved = await lookup(client)
    assert saved.status_code == 503 and saved.headers['X-Atlas-Command-State'] == 'complete'
    retry = await upload(client)
    assert retry.content == saved.content and retry.status_code == 503 and not peer.uploads


@pytest.mark.parametrize('recovery', ['healthy', 'wrong_file_boot', 'revoked'])
async def test_file_lane_connection_refused_then_same_endpoint_returns(upload_case, monkeypatch, recovery):
    client, gate, peer, command = upload_case
    peer.sdk_status = 200
    file_app = FastAPI()
    identities, posts = [], []

    @file_app.get('/v1/node/identity')
    async def file_identity():
        identities.append(True)
        return {'nodeId': NODE, 'bootId': 'other' if recovery == 'wrong_file_boot' else BOOT,
                'protocolVersion': 1}

    @file_app.post(PATH)
    async def upload_on_file_lane(request: Request):
        posts.append((request.headers['Idempotency-Key'], request.headers['X-Atlas-Node'],
                      request.headers['X-Atlas-Boot'], await request.body()))
        return ACK

    # Bound but not listening: real TCP refusal before the first byte of
    # POST /files. After that failure the identical origin starts listening.
    with socket.socket() as reserved:
        reserved.bind(('127.0.0.1', 0))
        port = reserved.getsockname()[1]
        url = f'http://127.0.0.1:{port}'
        gate.nodes.config[NODE] = gate.nodes.config[NODE].model_copy(update={'file_url': url})
        gate.nodes.file_clients[NODE] = httpx.AsyncClient(base_url=url, trust_env=False)
        first = await upload(client)
        assert first.status_code == 503 and first.json()['error']['code'] == 'command_outcome_unknown'
        assert first.headers.get('X-Atlas-Command-State') != 'complete'
    assert not peer.uploads and not posts
    async with serve(file_app, port=port):
        if recovery == 'revoked':
            monkeypatch.setattr(gate.nodes, 'revoked', lambda node: node == NODE)
        result = await upload(client)
        if recovery == 'healthy':
            assert identities and posts == [(command, NODE, BOOT, BODY)]
            assert result.status_code == 200 and result.json() == ACK
            assert (await lookup(client)).content == result.content
        else:
            assert result.status_code >= 400 and not posts
            assert bool(identities) == (recovery == 'wrong_file_boot')
        assert not peer.uploads


@pytest.mark.parametrize('preflight_first', [False, True], ids=['original-ack-lost', 'retried-ack-lost'])
async def test_ambiguous_upload_rejects_relay_404_then_recovers_original_ack(upload_case, monkeypatch, preflight_first):
    client, gate, peer, command = upload_case
    if preflight_first:
        assert (await upload(client)).status_code == 503 and not peer.uploads
    peer.sdk_status, peer.drop_reply = 200, True
    retry = await upload(client)
    assert retry.status_code == 503 and retry.json()['error']['code'] == 'command_outcome_unknown'
    assert peer.uploads == [(command, NODE, BOOT, BODY)]
    # A connector can return an HTTP envelope without the end Router's
    # attribution headers. Inject at the transport boundary so the direct
    # channel's independent validation cannot hide the recovery bug.
    send = gate.nodes.request
    async def broken_relay(node, method, path, **kwargs):
        if (node, method, path) == (NODE, 'GET', '/v1/commands/' + command):
            return httpx.Response(404, json={'detail': 'command_not_found'})
        return await send(node, method, path, **kwargs)

    with monkeypatch.context() as relay:
        relay.setattr(gate.nodes, 'request', broken_relay)
        observation = await lookup(client)
        assert observation.status_code in (202, 503)
        assert observation.json().get('receiptState') != 'missing'
        ambiguous = await upload(client)
        assert ambiguous.status_code == 503 and ambiguous.json()['error']['code'] == 'command_outcome_unknown'
        assert len(peer.uploads) == 1
    saved = await lookup(client)
    assert saved.status_code == 200 and saved.json() == ACK
    assert (await upload(client)).json() == ACK and len(peer.uploads) == 1


async def test_old_ambiguous_upload_can_deliver_after_attributed_missing(upload_case, monkeypatch):
    client, gate, peer, command = upload_case
    peer.sdk_status = 200
    # A connection dies before the Router receives the first payload. Gate only
    # knows that delivery is ambiguous until it can consult that Router.
    send = gate.nodes.clients[NODE].request
    async def lost_before_router(method, path, **kwargs):
        if (method, path) == ('POST', PATH):
            raise httpx.ReadError('no acknowledgement')
        return await send(method, path, **kwargs)

    with monkeypatch.context() as broken:
        broken.setattr(gate.nodes.clients[NODE], 'request', lost_before_router)
        first = await upload(client)
        assert first.status_code == 503 and first.json()['error']['code'] == 'command_outcome_unknown'
    assert not peer.uploads
    saved = await lookup(client)
    assert saved.status_code == 202 and saved.json()['receiptState'] == 'missing'
    assert (await upload(client)).json() == ACK
    assert (await upload(client)).json() == ACK
    assert peer.uploads == [(command, NODE, BOOT, BODY)]
