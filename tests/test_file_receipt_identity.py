"""Regression coverage for exact file receipt attribution and pre-dispatch refusals."""
import httpx
import pytest

from .test_discovery import configured
from .test_file_predispatch import ACK, BOOT, NODE, FileRouter, lookup, upload, upload_case


async def test_permanent_file_identity_refusal_after_transient_is_final(upload_case):
    client, gate, peer, command = upload_case
    assert (await upload(client)).json()['error']['code'] == 'command_outcome_unknown'
    peer.sdk_status = 200
    file_lane = FileRouter()
    file_lane.boot = 'other-boot'
    origin = 'http://127.0.0.1:2'
    gate.nodes.config[NODE] = gate.nodes.config[NODE].model_copy(update={'file_url': origin})
    gate.nodes.file_clients[NODE] = httpx.AsyncClient(base_url=origin, transport=httpx.MockTransport(file_lane.handle))

    rejected = await upload(client)
    assert rejected.status_code == 503
    assert rejected.json()['error']['deliveryState'] == 'not_sent'
    assert rejected.headers['X-Atlas-Command-State'] == 'complete'
    assert rejected.headers['X-Atlas-Command-Id'] == command
    file_lane.boot = BOOT
    for saved in (await lookup(client), await upload(client)):
        assert saved.status_code == rejected.status_code and saved.content == rejected.content
        assert saved.headers['X-Atlas-Command-State'] == 'complete'
    assert not file_lane.uploads and not peer.uploads


@pytest.mark.parametrize('observer', ['background', 'get', 'post'])
async def test_completed_file_receipt_requires_its_command_id(upload_case, monkeypatch, observer):
    client, gate, peer, command = upload_case
    assert (await upload(client)).json()['error']['code'] == 'command_outcome_unknown'
    peer.sdk_status = 200
    send = gate.nodes.request
    observed = []

    async def missing_id(node, method, path, **kwargs):
        if (node, method, path) == (NODE, 'GET', '/v1/commands/' + command):
            observed.append(path)
            return httpx.Response(200, json={'state': 'complete', 'status': 200,
                                             'response': {'unrelated': True}})
        return await send(node, method, path, **kwargs)

    with monkeypatch.context() as relay:
        relay.setattr(gate.nodes, 'request', missing_id)
        if observer == 'background':
            await gate.operations.reconcile(gate.nodes)
        else:
            response = await (lookup(client) if observer == 'get' else upload(client))
            assert response.headers.get('X-Atlas-Command-State') != 'complete'
            assert response.status_code == 503 and response.json()['error']['code'] == 'command_outcome_unknown'
        assert observed
        state = gate.store._one('SELECT state,status,response FROM router_operations WHERE id=?', (command,))
        assert state == {'state': 'unknown', 'status': None, 'response': None}

    peer.receipt = {'state': 'complete', 'status': 200, 'response': ACK}
    assert (await lookup(client)).json() == ACK
    assert (await upload(client)).json() == ACK
    assert not peer.uploads
