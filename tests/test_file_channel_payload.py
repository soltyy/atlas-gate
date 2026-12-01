import asyncio
import base64
import json
import stat

import pytest
from atlas_gate.gate.store import Store
from atlas_gate.gate.node_channel import Channel, ChannelClient, IDLE_FILE_WORK
from atlas_gate.gate.errors import GateError


async def test_guarded_upload_waits_for_a_connector_that_forwards_its_proof(tmp_path):
    store = Store(str(tmp_path / 'gate.db'))
    channel = Channel(store)
    client = ChannelClient(channel, 'a')
    headers = {'Idempotency-Key': 'a' * 64, 'X-Atlas-Idle-File-Command': 'a' * 64,
               'X-Atlas-Idle-File-Body-SHA256': 'b' * 64, 'X-Atlas-Boot': 'original'}
    task = asyncio.create_task(client.request('POST', '/v1/sessions/s/files', content=b'{}', headers=headers))
    try:
        await asyncio.sleep(0)
        assert await channel.poll('a', wait=0, protocol=3) is None
        assert not client.supports_idle_file_recovery()
        work = await channel.poll('a', wait=0, protocol=IDLE_FILE_WORK)
        assert client.supports_idle_file_recovery()
        assert work['headers'] == headers
        assert base64.b64decode(work['body']) == b'{}'
        with pytest.raises(GateError, match='connector'):
            channel.complete('a', work['id'], 200, b'{}', {'X-Atlas-Transport-Contract': '3'})
        channel.complete('a', work['id'], 200, b'{}', {'X-Atlas-Transport-Contract': '4'})
        assert (await task).status_code == 200
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        store.close()


async def test_large_file_queue_metadata_stays_small_and_payload_survives_replay(tmp_path):
    store=Store(str(tmp_path/'gate.db'))
    channel=Channel(store)
    raw=b'large original request' + b'x'*(33*1024*1024)
    task=asyncio.create_task(channel.request('a','POST','/v1/sessions/s/files',content=raw,
                                           headers={'Idempotency-Key':'upload'}))
    try:
        await asyncio.sleep(0)
        row=store._one('SELECT * FROM node_work')
        assert len(row['request']) < 1024
        pointer=json.loads(row['request'])['body_file']
        path=channel.payloads/(pointer+'.bin')
        assert path.read_bytes()==raw
        assert stat.S_IMODE(path.stat().st_mode)==0o600
        work=await channel.poll('a',wait=0)
        assert base64.b64decode(work['body'])==raw
        with pytest.raises(GateError):channel.complete('b',work['id'],200,b'{}')
        assert path.exists()
        store._exec('UPDATE node_work SET lease=0')
        restored=Channel(store)
        assert await restored.poll('a',wait=0)==work
        restored.complete('a',work['id'],200,b'{}')
        assert (await task).status_code==200
        assert not path.exists()
        restored.complete('a',work['id'],200,b'{}')  # lost ACK: immutable replay
    finally:
        task.cancel();await asyncio.gather(task,return_exceptions=True);store.close()
