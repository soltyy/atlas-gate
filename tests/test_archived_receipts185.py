"""Просмотр старых квитанций Gate с настоящей проверкой ответов журнала Router."""
import asyncio
import json
from collections import Counter
from types import SimpleNamespace

import httpx
import pytest

from .test_discovery import configured
from .test_file_predispatch import ACK, BODY, BOOT, KEY, NODE, SID, lookup, upload_case


@pytest.fixture
async def journal(upload_case):
    client, gate, peer, _ = upload_case
    # Drive each pass ourselves, including the interleaving with the public GET.
    gate.recovery_task.cancel()
    await asyncio.gather(gate.recovery_task, return_exceptions=True)
    peer.sdk_status = 200
    peer.boot = 'second-boot'
    assert (await gate.nodes.probe(NODE))['bootId'] == peer.boot
    yield client, gate, peer
    assert not peer.uploads


def begin(gate, kind='files', *, prepared=False, legacy=False):
    binding = gate.store._one('SELECT * FROM router_bindings WHERE id=?', (SID,))
    owner = SimpleNamespace(device_id=binding['device_id'], org=binding['org'])
    body = {'prompt': {'id': 'turn', 'text': 'test'}, 'files': json.loads(BODY),
            'tool_result': {'callId': 'call', 'result': 'done'}}[kind]
    op, fresh = gate.operations.begin(owner, binding, 'POST', '/v1/sessions/local/' + kind,
                                      body, KEY if kind == 'files' else kind,
                                      turn_id='turn' if kind == 'prompt' else None)
    assert fresh
    if not prepared:
        gate.operations.unknown(op['id'])
    if legacy:
        gate.store._exec('UPDATE router_operations SET boot_id=NULL WHERE id=?', (op['id'],))
    return op['id']


def records(gate):
    return (gate.store._all('SELECT * FROM router_operations ORDER BY id'),
            gate.store._all('SELECT * FROM router_bindings ORDER BY id'))


async def test_recheck_once_per_verified_boot_or_binding_change(journal):
    _, gate, peer = journal
    commands = [begin(gate, kind) for kind in ('prompt', 'files', 'tool_result')]
    # A ready session can advance to the new boot while the commands retain their own pins.
    history = [(peer.boot, BOOT, 'ready'), ('third-boot', BOOT, 'ready'),
               ('third-boot', 'third-boot', 'ready'), ('third-boot', 'third-boot', 'closed')]
    for count, (boot, pin, status) in enumerate(history, start=1):
        peer.boot = boot
        gate.store._exec('UPDATE router_bindings SET status=?,boot_id=? WHERE id=?', (status, pin, SID))
        before = records(gate)
        for _ in range(2):
            # Refreshing discovery on the same boot must not restart polling.
            assert (await gate.nodes.probe(NODE))['bootId'] == peer.boot
            await gate.operations.reconcile(gate.nodes)
            assert Counter(peer.lookups) == Counter({command: count for command in commands})
            assert records(gate) == before


async def test_legacy_requires_closed_binding_pinned_to_old_boot(journal):
    _, gate, peer = journal
    command = begin(gate, 'tool_result', legacy=True)
    upload = begin(gate, 'files', legacy=True)
    for status, pin, count in [('ready', BOOT, 2), ('closed', peer.boot, 2), ('closed', BOOT, 1)]:
        gate.store._exec('UPDATE router_bindings SET status=?,boot_id=? WHERE id=?', (status, pin, SID))
        peer.lookups.clear()
        before = records(gate)
        await gate.operations.reconcile(gate.nodes)
        await gate.operations.reconcile(gate.nodes)
        assert Counter(peer.lookups) == Counter({command: count, upload: 2})
        assert records(gate) == before


async def test_binding_of_another_owner_node_or_local_session_cannot_defer_reads(journal):
    _, gate, peer = journal
    command = begin(gate)
    owner = gate.store._one('SELECT device_id FROM router_bindings WHERE id=?', (SID,))['device_id']
    for fields in [('other', NODE, 'local'), (owner, 'other', 'local'), (owner, NODE, 'other')]:
        gate.store._exec('UPDATE router_bindings SET device_id=?,node_id=?,local_id=? WHERE id=?', (*fields, SID))
        before = records(gate)
        peer.lookups.clear()
        await gate.operations.reconcile(gate.nodes)
        await gate.operations.reconcile(gate.nodes)
        assert peer.lookups == [command, command]
        assert records(gate) == before


@pytest.mark.parametrize('condition', ['live', 'prepared', 'unattributed', 'unavailable'])
async def test_unproven_or_live_missing_keeps_polling(journal, monkeypatch, condition):
    _, gate, peer = journal
    command = begin(gate, prepared=condition == 'prepared')
    if condition == 'live':
        peer.boot = BOOT
        assert (await gate.nodes.probe(NODE))['bootId'] == BOOT
    elif condition == 'unattributed':
        peer.prove_missing = False
    elif condition == 'unavailable':
        send = gate.nodes.clients[NODE].request
        async def unavailable(method, path, **kwargs):
            response = await send(method, path, **kwargs)
            if path == '/v1/commands/' + command:
                return httpx.Response(503, headers=response.headers, content=response.content)
            return response
        monkeypatch.setattr(gate.nodes.clients[NODE], 'request', unavailable)
    before = records(gate)
    await gate.operations.reconcile(gate.nodes)
    await gate.operations.reconcile(gate.nodes)
    assert peer.lookups == [command, command]
    assert records(gate) == before


async def test_explicit_get_observes_late_ack_after_background_deferral(journal):
    client, gate, peer = journal
    command = begin(gate)
    await gate.operations.reconcile(gate.nodes)
    await gate.operations.reconcile(gate.nodes)
    assert peer.lookups == [command]
    peer.receipt = {'state': 'complete', 'status': 200, 'response': ACK}
    for _ in range(2):
        reply = await lookup(client)
        assert reply.status_code == 200 and reply.json() == ACK
        assert reply.headers['X-Atlas-Command-Id'] == command
    assert peer.lookups == [command, command]


async def test_pending_explicit_read_wins_over_inflight_missing(journal, monkeypatch):
    client, gate, peer = journal
    command = begin(gate)
    send = gate.nodes.clients[NODE].request
    missing, release = asyncio.Event(), asyncio.Event()

    async def delayed(method, path, **kwargs):
        response = await send(method, path, **kwargs)
        if path == '/v1/commands/' + command and response.status_code == 404:
            missing.set()
            await release.wait()
        return response

    monkeypatch.setattr(gate.nodes.clients[NODE], 'request', delayed)
    background = asyncio.create_task(gate.operations.reconcile(gate.nodes))
    try:
        await asyncio.wait_for(missing.wait(), 2)
        peer.receipt = {'state': 'pending'}
        reply = await lookup(client)
        assert reply.status_code == 202 and reply.json()['receiptState'] == 'pending'
    finally:
        release.set()
        await background
    peer.receipt = {'state': 'complete', 'status': 200, 'response': ACK}
    await gate.operations.reconcile(gate.nodes)
    assert peer.lookups == [command] * 3
    assert (await lookup(client)).json() == ACK
    assert peer.lookups == [command] * 3
