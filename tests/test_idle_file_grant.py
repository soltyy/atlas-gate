"""A physical idle close between operation registration and the first Router POST."""
import json

import httpx
import pytest

from atlas_gate.gate.operations import body_sha256
from atlas_gate.sdk_tools import SdkTools
from .test_discovery import configured  # noqa: F401
from .test_file_predispatch import ACK, BODY, BOOT, HEADERS, NODE, PATH, SID, URL, lookup, upload, upload_case  # noqa: F401


@pytest.fixture
async def idle_source(upload_case, monkeypatch):
    client, gate, peer, command = upload_case
    gate.orgs['first'].sdk_tools = SdkTools(files=True)
    gate.store._exec("UPDATE router_bindings SET sdk_id='private-native',response=? WHERE id=?",
                     (json.dumps({'sdkTools': {'files': True}}), SID))
    peer.sdk_status = 200
    peer.closed = False
    peer.metadata_status = 200
    peer.close_on_post = True
    peer.metadata_reads = 0
    peer.original_ack = ACK
    peer.revoke_status = 200
    peer.deletes = []
    proof = {'version': 1, 'sessionId': 'local', 'sdkSessionId': 'private-native', 'nodeId': NODE, 'bootId': BOOT}
    peer.proof = dict(proof)
    control = peer.handle

    def handle(request):
        if (request.method, request.url.path) == ('GET', '/v1/sessions/local/reconcile'):
            peer.metadata_reads += 1
            return httpx.Response(peer.metadata_status, json={'id': 'local', 'sdkSessionId': 'private-native',
                'nodeId': NODE, 'bootId': peer.boot, 'closed': peer.closed,
                **({'idleFileRecovery': peer.proof} if peer.closed and peer.proof else {})})
        if (request.method, request.url.path) == ('POST', PATH):
            # The source closed after Gate's positive metadata read and durable
            # admission but before Router received the request.
            peer.closed = peer.close_on_post
            assert request.headers['X-Atlas-Idle-File-Command'] == command
            assert request.headers['X-Atlas-Idle-File-Body-SHA256'] == body_sha256(json.loads(BODY))
            peer.uploads.append(request.content)
            ack = dict(peer.original_ack)
            if peer.closed:
                ack['idleFileRecovery'] = proof
            peer.receipt = {'state': 'complete', 'status': 200, 'response': ack}
            return httpx.Response(200, json=ack)
        if (request.method, request.url.path) == ('DELETE', '/v1/sessions/local'):
            peer.deletes.append(request.headers['Idempotency-Key'])
            if peer.revoke_status == 200:
                peer.proof = None
            return httpx.Response(peer.revoke_status, json={'ok': peer.revoke_status == 200})
        return control(request)

    # httpx.MockTransport captures the bound handler when attach() constructs it.
    monkeypatch.setattr(peer, 'handle', handle)
    peer.attach(gate)
    return client, gate, peer


async def test_registered_original_wins_close_race_and_projection_is_recheckable(idle_source):
    client, gate, peer = idle_source
    public = {**ACK, 'idleFileRecovery': {'version': 1, 'sessionId': SID, 'sdkSessionId': 'history'}}
    first = await upload(client)
    assert first.status_code == 200 and first.json() == public
    await gate.routing.sync_bindings()
    peer.metadata_status = 503
    old_ack = await lookup(client)
    assert old_ack.status_code == 200 and old_ack.json() == ACK
    peer.metadata_status = 200
    assert (await lookup(client)).json() == public
    extra_query = await client.post(URL + '/files?extra=1', headers=HEADERS, content=BODY)
    assert extra_query.status_code == 409 and 'private-native' not in extra_query.text
    assert peer.uploads == [BODY]


@pytest.mark.parametrize('bad', ['native', 'node', 'version', 'boot', 'device', 'policy'])
async def test_stale_private_proof_is_never_public(idle_source, bad):
    client, gate, peer = idle_source
    assert (await upload(client)).status_code == 200
    if bad == 'device':
        gate.store.device_revoke(gate.store._one('SELECT device_id FROM router_bindings WHERE id=?', (SID,))['device_id'])
    elif bad == 'policy':
        gate.orgs['first'].sdk_tools = SdkTools(files=False)
    else:
        key, value = {'native': ('sdkSessionId', 'foreign-native'), 'node': ('nodeId', 'foreign'),
                      'version': ('version', True), 'boot': ('bootId', 'next-boot')}[bad]
        peer.proof[key] = value
    response = await lookup(client)
    if bad == 'device':
        assert response.status_code == 401
    else:
        assert response.status_code == 200 and response.json() == ACK
    assert 'private-native' not in response.text and peer.uploads == [BODY]


async def test_unavailable_delete_fences_immediately_and_retries_original_command(idle_source):
    client, gate, peer = idle_source
    assert (await upload(client)).status_code == 200
    await gate.routing.sync_bindings()
    headers = {'Idempotency-Key': 'delete-original'}
    peer.revoke_status = 503
    assert (await client.delete(URL, headers=headers)).status_code == 503
    assert (await lookup(client)).json() == ACK
    assert (await upload(client)).json() == ACK  # historic ACK only
    assert peer.uploads == [BODY]
    peer.revoke_status = 200
    retry = await client.delete(URL, headers=headers)
    assert retry.status_code == 200 and retry.json() == {'ok': True}
    assert len(peer.deletes) == 2 and len(set(peer.deletes)) == 1
    observed = await client.get(URL + '/commands', params={'requestId': 'delete-original'})
    assert observed.status_code == 200 and observed.json() == {'ok': True}
    assert observed.headers['X-Atlas-Command-Id'] == peer.deletes[0]
    assert 'idleFileRecovery' not in (await lookup(client)).json()


@pytest.mark.parametrize('device_revoke', [False, True])
async def test_unused_idle_grant_revoked_even_if_gate_never_cached_it(idle_source, device_revoke):
    from atlas_gate.gate.idle_files import reconcile_revocations

    client, gate, peer = idle_source
    peer.closed = True
    await gate.routing.sync_bindings()
    peer.revoke_status = 503
    if device_revoke:
        result = await client.post('/harness/token/revoke')
        assert result.status_code == 200 and result.json()['agent_sessions_closed'] == 0
    else:
        result = await client.delete(URL, headers={'Idempotency-Key': 'delete-unused-idle'})
        assert result.status_code == 503
    tombstone = gate.store._one('SELECT idle_file_revoke FROM router_bindings WHERE id=?', (SID,))
    assert json.loads(tombstone['idle_file_revoke']).get('settled') is None
    peer.revoke_status = 200
    await reconcile_revocations(gate)
    assert len(set(peer.deletes)) == 1 and peer.proof is None
    assert not peer.uploads
    assert not gate.store._all("SELECT id FROM router_operations WHERE method='POST'")


@pytest.mark.parametrize('bad_file', [None, 'sha256', 'sizeBytes', 'requestId'])
async def test_cached_open_ack_reconciles_after_later_idle_without_another_upload(idle_source, bad_file):
    client, gate, peer = idle_source
    peer.close_on_post = False
    if bad_file == 'sha256':
        peer.original_ack = {**ACK, 'files': [{**ACK['files'][0], 'id': 'a' * 64, 'sha256': 'a' * 64}]}
    elif bad_file == 'sizeBytes':
        peer.original_ack = {**ACK, 'files': [{**ACK['files'][0], 'sizeBytes': 5}]}
    elif bad_file == 'requestId':
        peer.original_ack = {**ACK, 'requestId': 'other-request'}
    sent = await upload(client)
    assert sent.status_code == 200 and sent.json() == peer.original_ack
    assert peer.metadata_reads == 1  # only the original admission check
    peer.closed = True
    public = await lookup(client)
    assert public.status_code == 200
    wanted = dict(peer.original_ack)
    if bad_file is None:
        wanted['idleFileRecovery'] = {'version': 1, 'sessionId': SID, 'sdkSessionId': 'history'}
    assert public.json() == wanted
    row = gate.store._one("SELECT response FROM router_operations WHERE method='POST'")
    assert json.loads(row['response']) == peer.original_ack and peer.uploads == [BODY]
    peer.proof = None
    assert (await lookup(client)).json() == peer.original_ack
