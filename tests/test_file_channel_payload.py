import asyncio
import base64
import json
import os
import stat
import subprocess

import pytest
from atlas_gate.gate.store import Store
from atlas_gate.gate.node_channel import Channel, ChannelClient, IDLE_FILE_WORK
from atlas_gate.gate.errors import GateError


def _check_private_dacl(owner, current, grants):
    # S-1-3-4 is OWNER RIGHTS. The two privileged principals are LocalSystem
    # and BUILTIN\\Administrators. Any other allow rule fails, even inherited.
    # An elevated token can use Administrators as its default object owner.
    assert current and owner == current
    owner_mask = 0
    for grant in grants:
        sid = grant["sid"]
        assert sid in {owner, "S-1-3-4", "S-1-5-18", "S-1-5-32-544"}
        if sid in {owner, "S-1-3-4"}:
            owner_mask |= grant["mask"]
    assert owner_mask & 3 == 3  # ReadData and WriteData


def _check_private_upload(path):
    if os.name != 'nt':
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        return
    # Windows st_mode only describes the read-only attribute. Inspect NTFS
    # authorization on the actual payload, after rename, before leasing it.
    script = r"""
    $ErrorActionPreference = 'Stop'
    $acl = [System.IO.File]::GetAccessControl($env:ATLAS_TEST_PAYLOAD)
    $sid = [System.Security.Principal.SecurityIdentifier]
    $rules = @($acl.GetAccessRules($true, $true, $sid) | ForEach-Object {
        if ($_.AccessControlType -eq 'Allow') {
            @{sid=$_.IdentityReference.Value; mask=[int]$_.FileSystemRights}
        }
    })
    @{owner=$acl.GetOwner($sid).Value; grants=$rules;
      current=[System.Security.Principal.WindowsIdentity]::GetCurrent().Owner.Value} |
        ConvertTo-Json -Compress -Depth 4
    """
    exe = os.path.join(os.environ['SystemRoot'], 'System32', 'WindowsPowerShell', 'v1.0', 'powershell.exe')
    env = {k: v for k, v in os.environ.items() if k.upper() != "PSMODULEPATH"}
    raw = subprocess.check_output([exe, '-NoProfile', '-NonInteractive', '-Command', script],
                                  env=dict(env, ATLAS_TEST_PAYLOAD=str(path)), timeout=30)
    _check_private_dacl(**json.loads(raw))


def test_private_payload_rejects_broad_or_missing_grants():
    private = dict(sid="S-1-3-4", mask=3)
    _check_private_dacl("owner", "owner", [private])
    for grants in ([], [private, dict(sid="S-1-1-0", mask=1)], [dict(sid="owner", mask=1)]):
        with pytest.raises(AssertionError):
            _check_private_dacl("owner", "owner", grants)
    with pytest.raises(AssertionError):
        _check_private_dacl("another", "owner", [private])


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
        _check_private_upload(path)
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
