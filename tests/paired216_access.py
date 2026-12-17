"""Run with the paired Router's interpreter and --router DIR --sdk codex|claude.
Only loopback peers. Real adapter, CLI and auth. The provider and host are scripted.
"""
import argparse
import hashlib
import asyncio
from collections import Counter
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch


async def enroll(client, org, user):
    start = await client.post('/harness/enroll/start', json={
        'device_name': 'isolated-access216', 'platform': 'test', 'app_version': '1.0'})
    start.raise_for_status()
    approved = await client.post('/harness/enroll/approve', headers={'X-Atlas-Token': 'admin'},
        json={'user_code': start.json()['user_code'], 'org': org,
              'user': {'id': user, 'email': user + '@test.invalid', 'name': user}})
    approved.raise_for_status()
    poll = await client.post('/harness/enroll/poll', json={'device_code': start.json()['device_code']})
    poll.raise_for_status()
    return poll.json()


def auth(creds):
    return {'Authorization': 'Bearer ' + creds['device_token']}


async def run(router, sdk, *, stop_at_revoke=False):
    tests = router / 'tools' / 'interactive164'
    sys.path[:0] = [str(tests), str(tests.parent / 'child_steer162'), str(Path(__file__).resolve().parents[1]),
                    str(router / 'tests'), str(router)]
    os.environ.update(ATLAS_LIVE='0', ATLAS_TEST_CLAUDE_LOOPBACK='1')
    from tests import child_steer_network
    from atlas_router.child_reports import ChildReports
    if sdk == 'codex':
        import codex216 as scenario
    else:
        import claude216 as scenario

    import fault216
    from client164 import RootClient
    reader_lock = asyncio.Lock()
    read_page = RootClient.read_events

    async def read_as_authorized(*args, **kwargs):
        async with reader_lock:
            return await read_page(*args, **kwargs)

    cut = fault216.lose_report_page
    recovered = asyncio.Event()
    async def lost_page(*args):
        try:
            return await cut(*args)
        finally:
            recovered.set()

    original = child_steer_network.gate_for_router
    totals, failures, checkpoints = Counter(), [], []
    identities = {}
    sessions = '/harness/agent/sessions'

    @asynccontextmanager
    async def paired(router_app, root, **kwargs):
        async with original(router_app, root, **kwargs) as (http, gate):
            assert http.base_url.host == '127.0.0.1'
            state = gate.state.gate
            org = state.orgs['test-org']
            route = kwargs.get('route', 'codex-sub')
            # Isolated authority and second tenant. No model or node grant to the latter.
            state.orgs['other-org'] = org.model_copy(deep=True, update={'id': 'other-org'})
            who = await enroll(http, 'test-org', 'owner')
            http.headers.update(auth(who))
            others = [await enroll(http, o, u) for o, u in (
                ('test-org', 'owner'), ('test-org', 'other'), ('other-org', 'owner'))]
            principal = org.agents[0]
            principal.allowed_routes = [route]
            principal.tools_allowlist = ['*']
            post = http.post
            capture = {}

            async def through(url, **options):
                if url == sessions:
                    payload = options['json']
                    payload['sessionScope'] = dict(version=1, agentId=principal.id, conversationId='access')
                    capture['create'] = dict(payload)
                    old = await post(sessions, json=dict(payload, childReports=False))
                    assert old.status_code == 200, old.status_code
                    prev = sessions + '/' + old.json()['id']
                    assert 'childReportV1' not in old.json()['steering']
                    assert 'childReportV1' not in (await http.get(prev + '/sdk-tools?steering=1')).json()['steering']
                    totals['legacy'] += 1
                    await http.delete(prev)
                if stop_at_revoke and '/tasks/' in url and url.endswith('/stop'):
                    # B's callback is pending while the parent waits. The
                    # owner can still stop B, but cannot obtain protected data.
                    async with reader_lock:
                        with patch.object(org, 'agents', []):
                            flow = capture['prefix'] + '/turns/' + capture['turn'] + '/events'
                            totals['pending_events'] = (await http.get(flow)).status_code
                            totals['pending_files'] = (await http.get(capture['prefix'] + '/files')).status_code
                            stopped = await post(url, **options)
                            assert stopped.status_code == 200
                            totals['stop_while_revoked'] += 1
                            return stopped
                res = await post(url, **options)
                if url == sessions:
                    capture['prefix'] = sessions + '/' + res.json()['id']
                elif '/prompt' in url:
                    capture['turn'] = options['json']['id']
                return res

            async def access(phase):
                async with reader_lock:
                    await inspect_acl(phase)

            async def inspect_acl(phase):
                prefix = capture['prefix']
                url = prefix + '/turns/' + capture['turn'] + '/events'
                metadata = prefix + '/sdk-tools?steering=1'
                checkpoints.append(phase)
                from copy import deepcopy
                baseline = deepcopy(state.bodies['test-org'])
                assert baseline['models'], phase
                for mode in ('model', 'role', 'route', 'class', 'tools', 'removed'):
                    headers = {}
                    if mode == 'model':
                        cm = patch.dict(state.bodies['test-org'], {'models': []})
                    elif mode == 'role':
                        cm = patch.object(principal, 'allowed_routes', ['scripted-openai'])
                    elif mode == 'tools':
                        cm = patch.object(principal, 'tools_allowlist', [])
                    elif mode == 'removed':
                        cm = patch.object(org, 'agents', [])
                    elif mode == 'route':
                        cm = patch.object(org.route(route), 'enabled', False)
                    else:
                        cm = patch.dict(headers, {'X-Harness-Data-Class': 'client-confidential'})
                    with cm:
                        response = await http.get(metadata if phase == 'P0' else url, headers=headers)
                        if response.status_code == 200:
                            if phase == 'P0':
                                leaked = response.json().get('steering', {}).get('childReportV1')
                            else:
                                records = [e for e in response.json()['events'] if e['type'] == 'subagent_report']
                                assert records and records[0]['state'] == 'accepted', (phase, mode)
                                leaked = any({'content','replySha256','bodySha256'} & set(e) for e in records)
                            if leaked:
                                failures.append([phase, mode, 'unredacted'])
                            else:
                                totals[mode + '_redacted'] += 1
                        else:
                            assert response.status_code == 403, (phase, mode, response.status_code)
                            totals[mode + '_403'] += 1
                    # A scheduled catalog refresh can observe our deliberately disabled fixture route.
                    state.bodies['test-org'] = deepcopy(baseline)


            submit, reply = ChildReports.submit, ChildReports.reply

            async def observe_submit(channel, **data):
                await access('P0')
                flush = channel.buffer.flush_writes
                author = asyncio.current_task()
                observed = False

                async def barrier():
                    nonlocal observed
                    await flush()
                    if not observed and asyncio.current_task() is author:
                        observed = True
                        await access('P1')
                with patch.object(channel.buffer, 'flush_writes', barrier):
                    return await submit(channel, **data)

            async def observe_reply(channel, **data):
                await recovered.wait()
                await access('P2')
                flush = channel.buffer.flush_writes
                author = asyncio.current_task()
                observed = False

                async def barrier():
                    nonlocal observed
                    await flush()
                    if not observed and asyncio.current_task() is author:
                        observed = True
                        await access('P3')
                with patch.object(channel.buffer, 'flush_writes', barrier):
                    return await reply(channel, **data)

            with patch.object(RootClient, 'read_events', read_as_authorized), patch.object(http, 'post', through), patch.object(ChildReports, 'submit', observe_submit), \
                    patch.object(ChildReports, 'reply', observe_reply):
                yield http, gate
            await access('replay')
            prefix = capture['prefix']
            base = prefix + '/turns/' + capture['turn']
            page = base + '/events'
            events = (await http.get(page)).json()['events']
            accepted, = [e for e in events if e['type']=='subagent_report' and e['state']=='accepted']
            assert accepted.get('content')
            fields = ('content','reportId','taskId','executionId')
            identities.update({name: hashlib.sha256(accepted[name].encode()).hexdigest()[:16]
                                for name in ('reportId','taskId','executionId','callId','parentCallId')})
            current = state.store._one('SELECT * FROM router_bindings WHERE id=?', (prefix.split('/')[-1],))
            assert current['sdk_id'] and current['sdk_alias']
            with patch.object(org, 'agents', []):
                new_body = dict(capture['create'], resumeSessionId=current['sdk_alias'], childReports=False)
                new_body.pop('sessionScope')
                replay = await post(sessions, json=new_body)
                assert replay.status_code == 403, ('resume',replay.status_code,replay.json().get('error',{}).get('code'))
                totals['resume_403'] += 1
                late = await post(prefix + '/prompt?mode=async', json={'id':'late','text':'late'})
                assert late.status_code == 403, ('prompt', late.status_code,late.json().get('error',{}).get('code'))
                totals['prompt_403'] += 1
            limited = await http.get(prefix+'/files',headers={'X-Harness-Data-Class':'client-confidential'})
            assert limited.status_code==403
            totals['files_403'] += 1
            for other in others:
                headers = auth(other)
                for url in (page, base + '/receipt', prefix + '/sdk-tools?steering=1', prefix + '/files'):
                    response = await http.get(url, headers=headers)
                    assert response.status_code == 404 and not any(accepted[k] in response.text for k in fields)
                    totals['foreign_404'] += 1
                for url, body in (
                    (prefix + '/tool_result', {'callId': accepted['callId'], 'content':'wrong','isError':False}),
                    (prefix + '/prompt', {'id':'wrong', 'text':'wrong'}),
                    (prefix + '/tasks/' + accepted['taskId'] + '/stop', {})):
                    response = await post(url, headers=headers, json=body)
                    assert response.status_code == 404 and not any(accepted[k] in response.text for k in fields)
                    totals['foreign_404'] += 1
            state.store._exec('UPDATE tokens SET expires_at=0 WHERE device_id=?',(who['device_id'],))
            stale = await http.get(page)
            assert stale.status_code == 401 and stale.json()['error']['code'] == 'token_expired'
            totals['expired_401'] += 1
            for index, person in enumerate([others[1], who]):
                rotated = await post('/harness/token/refresh', json={'refresh_token': person['refresh_token']})
                rotated.raise_for_status()
                headers = auth(rotated.json())
                response = await http.get(page, headers=headers)
                if not index:
                    assert response.status_code == 404
                    totals['rotated_other_404'] += 1
                else:
                    assert response.status_code == 200 and response.json()['events'] == events
                    http.headers.update(headers)
                    totals['rotated_same_replay'] += 1
            assert len(state.store._all('SELECT id FROM router_operations WHERE turn_id=?',(capture['turn'],))) == 1
            result = await http.delete(prefix)
            assert result.status_code in (200,204), result.status_code
            closed = await http.get(page)
            assert closed.status_code == 200
            assert all('content' not in e for e in closed.json()['events'] if e['type']=='subagent_report')
            assert (await http.get(prefix + '/sdk-tools?steering=1')).status_code == 404
            totals['closed_redacted'] += 1

    with tempfile.TemporaryDirectory(prefix='paired-216-access-') as tmp, \
            patch.object(child_steer_network, 'gate_for_router', paired), patch.object(fault216, 'lose_report_page', lost_page):
        result = await scenario.run(Path(tmp), True, stop=stop_at_revoke)
    print(json.dumps(dict(sdk=sdk, hashes=identities, totals=totals, failures=failures, checkpoints=checkpoints,
                          callbackStates=[v['state'] for v in result['receipts']], tcpCut=result['tcpCutRecovered'])))
    if stop_at_revoke:
        assert totals['stop_while_revoked'] == 1
        assert totals['pending_events'] == totals['pending_files'] == 403
        assert result['receipts'][-1]['state'] == 'cancelled'
        assert not any(e['state'] == 'replied' for e in result['receipts'])
        assert not failures
    else:
        assert checkpoints == ['P0','P1','P2','P3','replay'] and not failures, failures


async def inspect_duplicate(router, sdk):
    """What bytes, if any, can be validated at the SDK -> Router boundary?"""
    tests = router / 'tools' / 'interactive164'
    sys.path[:0] = [str(tests), str(tests.parent / 'child_steer162'), str(Path(__file__).resolve().parents[1]),
                    str(router / 'tests'), str(router)]
    os.environ.update(ATLAS_LIVE='0', ATLAS_TEST_CLAUDE_LOOPBACK='1')
    observations = Counter()

    class SyntheticJson:
        def __getattr__(self, attr):
            return getattr(json, attr)

        def dumps(self, obj, *args, **kwargs):
            result = json.dumps(obj, *args, **kwargs)
            if isinstance(obj, dict) and set(obj) == {'content','wait_for_reply'}:
                observations['injected'] += 1
                return '{"content":"duplicate-shadow",' + result[1:]
            return result

    if sdk == 'claude':
        import claude_child_steer_loopback as provider
        from atlas_router.backends.claude import ClaudeSession, StreamEvent, AssistantMessage
        original = ClaudeSession._on_message

        async def message(sender, item):
            if isinstance(item, StreamEvent):
                if item.parent_tool_use_id:
                    observations['child_stream'] += 1
                if 'duplicate-shadow' in str(item.event):
                    observations['raw_duplicate_seen'] += 1
            if isinstance(item, AssistantMessage):
                for block in item.content or []:
                    if getattr(block, 'name', '') == 'mcp__aya__agent_report':
                        observations['args_as_' + type(block.input).__name__] += 1
            return await original(sender, item)

        observe = patch.object(ClaudeSession, '_on_message', message)
    else:
        import codex216 as provider
        from atlas_router.backends.codex import CodexSession
        original = CodexSession._request

        async def message(sender, method, params):
            if params.get('tool') == 'agent_report':
                observations['args_as_' + type(params.get('arguments')).__name__] += 1
                if 'duplicate-shadow' in str(params['arguments']):
                    observations['raw_duplicate_seen'] += 1
            return await original(sender, method, params)

        observe = patch.object(CodexSession, '_request', message)
    try:
        with patch.object(provider, 'json', SyntheticJson()), observe:
            await run(router, sdk)
    finally:
        print(json.dumps(dict(sdk=sdk, sdkBoundary=observations)))
    assert observations['injected'] == 1


if __name__ == '__main__':
    cli = argparse.ArgumentParser()
    cli.add_argument('--router', type=Path, required=True)
    cli.add_argument('--sdk', choices=['codex','claude'], required=True)
    mode = cli.add_mutually_exclusive_group()
    mode.add_argument('--observe-duplicate', action='store_true')
    mode.add_argument('--stop-at-revoke', action='store_true')
    args = cli.parse_args()
    if args.observe_duplicate:
        asyncio.run(inspect_duplicate(args.router.resolve(), args.sdk))
    else:
        asyncio.run(run(args.router.resolve(), args.sdk, stop_at_revoke=args.stop_at_revoke))
