"""Сетевой агентный Gate: публичные IDs, владение, async producer и polling/SSE."""
from __future__ import annotations
import asyncio
import hashlib
import json
import logging
import time
import uuid
from datetime import datetime, timezone
from urllib.parse import quote
import jwt
from fastapi import Depends, Request
from fastapi.responses import Response, JSONResponse
from sse_starlette.sse import EventSourceResponse
from ..schemas import CompactRequest, DocumentUploadRequest, PromptRequest, SessionCreated, SessionList, SteerRequest, ToolResultRequest, ToolsUpdate
from .api import check_data_class, gate, org_of, ready_gate, require_device, router
from .errors import FileReadRestarted, GateError, GateFreshNodeError, STATUS_CODES
from .schemas import GateAgentSessionCreate, PromptAdmissionResolve
from ..sdk_tools import SdkTools, permitted
from .state import Device
from .attachments import node_attachments, validate_prompt, validate_tool_result
from .reasoning import model_policy, validate_new_prompt
from .operations import body_sha256, legacy_tools_not_sent, tool_result_not_sent
from .receipts import file_upload_path
from . import idle_files, turn_stop
from .token_usage import accountable_terminal
from .turn_feed import TurnFeed, feed_key, stream_pages
from .child_reports import check_grant, public_report

log = logging.getLogger("atlas_gate")


async def _refresh_binding(state, binding):
    # A bounded shared account also needs current peer load. Other accounts
    # never participate, and all network work stays outside the reservation lock.
    if hasattr(state.nodes, 'probe'):
        nodes = state.nodes
        def account_scope():
            node = nodes.config.get(binding['node_id'])
            if node is None:
                return None
            peers = sorted(n.node_id for n in nodes.config.values()
                           if node.account_turn_capacity and n.enabled
                           and n.node_id != node.node_id and n.account_group == node.account_group)
            return node.account_group, node.account_turn_capacity, (node.node_id, *peers)
        scope = account_scope()
        members = scope[2] if scope is not None else ()
        observations = await asyncio.gather(*(nodes.probe(n) for n in members))
        def validate_account():
            # Called by begin only AFTER its existing-operation lookup. Missing
            # peer metadata cannot become zero load or block an old exact ACK.
            if (scope is None or state.nodes is not nodes or account_scope() != scope or len(members) > 1 and any(
                    info is None or member not in nodes.snapshots
                    for member, info in zip(members, observations))):
                raise GateError(503, 'node_unavailable',
                                'Не подтверждена нагрузка общего аккаунта Router')
        return validate_account
    else:
        await state.nodes.refresh()
        return lambda: None


def _response(response):
    raw = response.content
    headers = {"Retry-After": response.headers["Retry-After"]} if "Retry-After" in response.headers else {}
    if response.status_code >= 400:
        try:
            doc = response.json()
        except ValueError:
            doc = {}
        if not isinstance(doc, dict) or "error" not in doc:
            detail = doc.get("detail", "Router отказал") if isinstance(doc, dict) else doc
            if isinstance(detail, dict) and isinstance(detail.get('error'), dict):
                return Response(content=json.dumps({'error':detail['error']}, ensure_ascii=False).encode(),
                                status_code=response.status_code, media_type='application/json', headers=headers)
            code = STATUS_CODES.get(response.status_code, "agent_error")
            if str(detail).startswith("session_suspended"):
                code = "session_suspended"
            elif str(detail) == "router_identity_mismatch":
                code = "router_identity_mismatch"
            elif detail in turn_stop.REJECTIONS:
                code = detail
            elif str(detail).startswith('resume_unavailable'):
                code = 'sdk_session_recovery_unavailable'
            elif isinstance(detail, str) and detail.startswith('adaptive_file'):
                code = detail
            public = {"error": {"code": code, "message": str(detail)}}
            if (response.status_code == 409 and isinstance(doc, dict)
                    and doc.get('status') in ('answered', 'unknown_call', 'turn_not_waiting')
                    and isinstance(doc.get('callId'), str) and 0 < len(doc['callId']) <= 200):
                # EDT legacy reads top-level fields; Harness reads error.status.
                # These are callback outcomes, not an exact-body recovery ACK.
                outcome = {'status': doc['status'], 'callId': doc['callId']}
                public.update(outcome)
                public['error'].update(outcome)
            raw = json.dumps(public, ensure_ascii=False).encode()
    return Response(content=raw, status_code=response.status_code, media_type="application/json", headers=headers)


def _selection(state, device, model=None, route_id=None):
    org = org_of(state, device)
    allowed = {r.id for r in org.routes if r.kind == "router-agent" and r.enabled and (route_id is None or r.id == route_id)}
    models = (state.bodies.get(device.org) or {}).get("models", [])
    selected = next((m for m in models if m.get("route_id") in allowed and m.get("enabled", True) and (not model or m["model"] == model)), None)
    if selected is None:
        raise GateError(403, "policy_denied", "маршрут/модель не разрешены профилем")
    return str(selected["route_id"]), str(selected["model"])


def _configured(state, device, route, model):
    org = org_of(state, device)
    if not any(m.route_id == route and m.model == model and org.route(route).enabled
               for m in org.models_of('router-agent')):
        raise GateError(403, 'policy_denied', 'маршрут/модель не разрешены организацией')


def _transition(change, phase):
    # This is not a receipt for any earlier command and never authorizes
    # repeating one. A new transport needs its own context & attachment proof.
    raise GateError(422, 'model_transition_required',
                    'Нужна новая сессия модели с сохранением контекста беседы',
                    phase=phase, outcome='not_sent', retryable=False, modelReplacement=change.public)


def _published_plan(state, device, route, model):
    if not any(item['routeId'] == route and item['requestedModel'] == model
               for item in state.bodies[device.org].get('modelReplacements', [])):
        return None
    org = org_of(state, device)
    change = state.model_catalog.plan(state.nodes, org, org.route(route), model)
    if change and change.public in state.bodies[device.org].get('modelReplacements', []):
        return change
    return None


class _CreateSelection:
    """Keep immutable request identity separate from selection at reservation."""
    def __init__(self, state, device, request, body):
        self.state, self.device, self.request, self.body = state, device, request, body

    def _authorize(self, route, model):
        state, device, body = self.state, self.device, self.body
        org = org_of(state, device)
        _configured(state, device, route, model)
        check_data_class(state, device, self.request, route)
        if body.sdkTools is not None and not permitted(body.sdkTools, org.sdk_tools):
            raise GateError(403, 'policy_denied', 'SDK tools не разрешены организацией')
        if body.sessionScope:
            agent = next((a for a in org.agents if a.id == body.sessionScope.agentId), None)
            if agent and agent.allowed_routes and route not in agent.allowed_routes:
                raise GateError(403, 'policy_denied', 'маршрут не разрешён агенту')
        for role in body.agents:
            if role.model and role.model != 'inherit':
                _configured(state, device, route, role.model)
        return org

    def report_grant(self):
        # The SDK subagent name is not an organisation role. Only sessionScope
        # can bind an agent managed by Gate. Preserve that distinction on removal.
        agent = None
        if self.body.sessionScope:
            org = org_of(self.state, self.device)
            agent = next((a for a in org.agents if a.id == self.body.sessionScope.agentId), None)
        tools = set()
        if agent:
            allowed = set(agent.tools_allowlist)
            declared = {name for role in self.body.agents for name in (role.tools or [])}
            tools = declared if '*' in allowed else declared & allowed
        return json.dumps(dict(user=self.device.user_id, agent=agent.id if agent else None,
                               tools=sorted(tools)), sort_keys=True)

    def requested(self, old):
        state, device, body = self.state, self.device, self.body
        if old:
            if old['org'] != device.org or old['device_id'] != device.device_id:
                raise GateError(404, 'not_found', 'сессия не найдена')
            if _protected_history(old):
                check_grant(old, device, org_of(state, device))
            route = old['route']
            model = json.loads(old['model_replacement'] or '{}').get('requestedModel', old['model'])
            self._authorize(route, old['model'])
        elif body.model:
            routes = {m.route_id for m in org_of(state, device).models_of('router-agent')
                      if m.model == body.model and (not body.routeId or body.routeId == m.route_id)
                      and org_of(state, device).route(m.route_id).enabled}
            if not routes:
                raise GateError(403, 'policy_denied', 'маршрут/модель не разрешены профилем')
            if len(routes) > 1:
                if body.resumeSessionId:
                    resume = state.routing.resolve_resume(device, None, body.model, body.resumeSessionId)
                    routes &= {resume.get('route')}
                if len(routes) != 1:
                    raise GateError(422, 'model_route_required', 'Уточните маршрут модели',
                                    outcome='not_sent', phase='session_create')
            route, model = next(iter(routes)), body.model
        else:
            if body.modelReplacementRevision:
                raise GateError(422, 'invalid_request', 'Для подтверждения замены необходима исходная модель')
            route, model = _selection(state, device, route_id=body.routeId)
        self._authorize(route, model)
        return route, model

    def resolve(self, route, model, resume):
        state, device, body = self.state, self.device, self.body
        org = self._authorize(route, model)
        # A caller cannot restore the old history under an unscoped or legacy
        # CREATE to bypass a grant that has since been withdrawn.
        if resume and _protected_history(resume):
            check_grant(resume, device, org)
        state.publish_models_if_changed()
        plan = _published_plan(state, device, route, model)
        if body.modelReplacementRevision and (not plan or plan.public['revision'] != body.modelReplacementRevision):
            raise GateError(409, 'model_replacement_changed', 'Выбор модели изменился, обновите профиль',
                            outcome='not_sent', phase='session_create')
        target = plan.public['effectiveModel'] if plan else model
        if plan and body.sessionScope:
            scope = json.dumps(body.sessionScope.model_dump(), sort_keys=True)
            if state.store._one('''SELECT 1 FROM router_bindings b JOIN router_operations o ON o.session_id=b.id
                    WHERE b.org=? AND b.device_id=? AND b.creation_scope=?
                    AND (o.state IN ('prepared','unknown') OR (o.turn_id IS NOT NULL AND o.finished=0)) LIMIT 1''',
                    (device.org, device.device_id, scope)):
                raise GateError(409, 'session_recovery_pending', 'Сначала требуется завершить прежний ход')
        if plan and resume:
            if state.store._one('''SELECT 1 FROM router_operations WHERE session_id=? AND
                    (state IN ('prepared','unknown') OR (turn_id IS NOT NULL AND finished=0)) LIMIT 1''',
                    (resume.get('id'),)):
                raise GateError(409, 'session_recovery_pending', 'Сначала требуется завершить прежний ход')
            if (resume['model'] != model or resume['route'] != route
                    or resume['node_id'] not in plan.nodes or not resume.get('id')):
                raise GateError(403, 'policy_denied', 'resume требует прежнего маршрута и модели')
            _transition(plan, 'session_create')
        if not plan and not any(m['route_id'] == route and m['model'] == model and m.get('enabled', True)
                                for m in state.bodies[device.org]['models']):
            raise GateError(422, 'model_unavailable', 'Модель недоступна, безопасная замена не подтверждена',
                            phase='session_create', outcome='not_sent')
        _selection(state, device, target, route)
        for role in body.agents:
            if role.model and role.model != 'inherit':
                _selection(state, device, role.model, route)
        return target, plan, org.sdk_tools, model_policy(org, route, target)


def _protected_history(binding):
    # A legacy successor may still resume history containing private reports.
    # This never grants the successor permission to create new reports.
    return bool(binding.get('child_reports') or binding.get('report_grant'))


def _policy(state, device, binding, request, require_model=True, require_sdk=True):
    if require_model:
        if _protected_history(binding):
            check_grant(binding, device, org_of(state, device))
        _selection(state, device, binding["model"], binding["route"])
        for role in json.loads(binding["roles"]):
            if role.get("model") not in (None, "", "inherit"):
                _selection(state, device, role["model"], binding["route"])
    accepted = json.loads(binding.get('response') or '{}').get('sdkTools') or {}
    if require_sdk and not permitted(SdkTools.model_validate(accepted), org_of(state, device).sdk_tools):
        raise GateError(403, 'policy_denied', 'SDK tools больше не разрешены организацией')
    check_data_class(state, device, request, binding["route"])
    node = state.nodes.config.get(binding["node_id"])
    if node is None or not node.enabled or device.org not in node.orgs or binding["route"] not in node.routes:
        raise GateError(403, "policy_denied", "узел больше не разрешён организации")


def _path(binding, suffix=""):
    return "/v1/sessions/" + quote(binding["local_id"], safe="") + suffix


async def _report_access(state, binding, device, request, *, derived=False, project=True):
    # An ordinary answer/tool/receipt can quote private child data. A read may
    # outlive its grant, including between two yields from the same SSE page.
    active = await require_device(request)
    if (active.device_id, active.org, active.user_id) != (device.device_id, device.org, device.user_id):
        raise GateError(403, 'policy_denied', 'Владелец отчёта изменился')
    current = state.routing.get(binding['id'], active, include_closed=True)
    if (any(current[k] != binding[k] for k in ('node_id', 'local_id', 'sdk_alias', 'route', 'model', 'resume_sdk_id'))
            or binding['sdk_id'] is not None and current['sdk_id'] != binding['sdk_id']):
        raise GateError(409, 'router_identity_mismatch', 'Привязка отчёта изменилась во время чтения')
    if derived:
        if any(current.get(k) != binding.get(k) for k in ('child_reports', 'report_grant', 'creation_scope')):
            raise GateError(409, 'router_identity_mismatch', 'Изменился владелец отчётов')
        check_grant(current, active, org_of(state, active))
    _policy(state, active, current, request, require_model=False, require_sdk=derived)
    node_id = current['node_id']
    if state.nodes.revoked(node_id):
        raise GateError(403, 'policy_denied', 'Узел отчёта отозван')
    from .steering import bound_capability
    observed = state.nodes.snapshots.get(node_id) or {}
    if derived and (binding['boot_id'] != current['boot_id']
                    or observed.get('bootId') not in (None, current['boot_id'])):
        raise GateError(409, 'router_identity_mismatch', 'Поколение источника изменилось во время чтения')
    if not project and (binding['sdk_id'] is not None or current['sdk_id'] is None):
        return False  # Ordinary historical evidence does not require an active model.
    offer = json.loads(current.get('response') or '{}').get('steering')
    if (current['status'] != 'ready' or current['boot_id'] != binding['boot_id']
            or observed.get('bootId') != current['boot_id']
            or not bound_capability(offer, current).get('childReportV1')
            or not bound_capability(observed.get('steering'), current).get('childReportV1')):
        return False
    if binding['sdk_id'] is None and current['sdk_id'] is not None:
        # A concurrent reader filled the ID but this page did not carry its own
        # session event. Confirm the exact transport once, then recheck access.
        proof = await state.nodes.request(node_id, 'GET', _path(binding, '/reconcile'),
                                          expected_boot=binding['boot_id'])
        try:
            saved = proof.json() if proof.status_code == 200 else None
        except ValueError:
            saved = None
        if (not isinstance(saved, dict) or saved.get('nodeId') != node_id
                or saved.get('id') != binding['local_id'] or saved.get('bootId') != binding['boot_id']
                or saved.get('closed', False) is not False or saved.get('sdkSessionId') != current['sdk_id']):
            raise GateError(409, 'router_identity_mismatch', 'История SDK отчёта не подтверждена')
        from .input_recovery import validate
        validate(saved.get('inputRecovery'), binding['local_id'], current['sdk_id'])
        state.routing.confirm_native(current, current['sdk_id'])
        # Pin the verified first fill for this stream, not a new identity
        # observation or an extra Router round trip per subsequent event.
        binding['sdk_id'] = current['sdk_id']
        return await _report_access(state, binding, active, request, derived=derived, project=project)
    try:
        _policy(state, active, current, request)
    except GateError as denied:
        if denied.status == 403:
            return False  # Historical status only. No capability or report text.
        raise
    return True


async def _events(state, binding, turn, device, after=0, wait=0):
    requested, old_boot = binding, binding['boot_id']
    binding = await state.routing.recover_boot(binding)
    context_order = time.time_ns()
    response = await state.nodes.request(binding["node_id"], "GET", _path(binding, f"/turns/{quote(turn, safe='')}/events"), params={"after": after, "wait": wait}, expected_boot=binding["boot_id"])
    if response.status_code == 410:
        receipt = await state.nodes.request(binding["node_id"], "GET", _path(binding, f"/turns/{quote(turn, safe='')}/receipt"), expected_boot=binding["boot_id"])
        if receipt.status_code == 200:
            terminal = receipt.json()
            if accountable_terminal(terminal):
                state.routing.usage(binding, turn, terminal, device)
            if terminal.get("type") == "result":
                op = state.store._one('SELECT created FROM router_operations WHERE session_id=? AND turn_id=?',(binding['id'],turn))
                if state.context_windows.observe(binding,terminal.get('context'),context_order,(op or {}).get('created',0)):
                    await state.publish_contexts()
            state.store._exec("UPDATE router_operations SET finished=1,accounted=1 WHERE session_id=? AND turn_id=?", (binding["id"], turn))
    if response.status_code >= 400:
        return response, None
    doc = await _apply_event_page(state, binding, turn, device, response.json(), context_order)
    if _protected_history(requested) and binding['boot_id'] != old_boot:
        # Only the proof from our own recover_boot + successful bound read can
        # advance this observer. Never accept a racing database change as proof.
        if (requested['boot_id'] not in (old_boot, binding['boot_id'])
                or requested['sdk_id'] not in (None, binding['sdk_id'])):
            raise GateError(409, 'router_identity_mismatch', 'Изменился владелец страницы событий')
        requested.update(boot_id=binding['boot_id'], sdk_id=binding['sdk_id'])
    return response, doc


async def _apply_event_page(state, binding, turn, device, doc, context_order):
    for event in doc.get('events', []):
        if event.get('id') == turn:
            state.operations.absorbed(binding, event)
    doc["events"] = [state.routing.translate(binding, ev) for ev in doc.get("events", [])]
    from .reasoning import confirm
    for event in doc['events']:
        if isinstance(event.get('configuredReasoning'), dict):
            try:
                confirm(json.loads(binding.get('reasoning_snapshot') or '{}'), event)
            except ValueError as failed:
                raise GateError(502, 'reasoning_confirmation_missing', str(failed)) from failed
    for ev in doc["events"]:
        state.nodes.observe_event(binding["node_id"], ev)
        if accountable_terminal(ev):
            state.routing.usage(binding, turn, ev, device)
    if doc.get("done"):
        state.store._exec("UPDATE router_operations SET finished=1,accounted=1 WHERE session_id=? AND turn_id=?", (binding["id"], turn))
    for event in doc.get('events',[]):
        if event.get('type') == 'result':
            op = state.store._one('SELECT created FROM router_operations WHERE session_id=? AND turn_id=?',(binding['id'],turn))
            if state.context_windows.observe(binding,event.get('context'),context_order,(op or {}).get('created',0)):
                await state.publish_contexts()
    return doc


async def _follow_event_page(state, binding, turn, device, after, wait=1000, *, retry_window=None, on_failure=None):
    """Retry the same journal read. JSON polling bounds recovery within one request."""
    delay = 0.25
    loop = asyncio.get_running_loop()
    deadline = None
    failure = None
    while True:
        try:
            async with asyncio.timeout_at(deadline):
                response, doc = await _events(state, binding, turn, device, after, wait)
        except TimeoutError:
            if failure is None:
                raise
            break
        except GateError as failed:
            if failed.code != "node_unavailable" or (
                    isinstance(failed, GateFreshNodeError) and not failed.retryable):
                raise
            failure = failed
            reason = failed.extra.get('reason', failed.code)
            correlation_id = failed.extra.get('correlationId', '-')
        else:
            if response.status_code not in (502, 503, 504):
                return response, doc
            if retry_window is not None and "Retry-After" in response.headers:
                return response, doc
            failure = (response, doc)
            reason = f"HTTP {response.status_code}"
            correlation_id = '-'
        if on_failure is not None:
            on_failure()
        if delay == 0.25:
            log.warning("Чтение событий Router прервано: node=%s session=%s turn=%s after=%s reason=%s correlationId=%s",
                        binding["node_id"], binding.get("id"), turn, after, reason, correlation_id)
        if retry_window is not None:
            if deadline is None:
                deadline = loop.time() + retry_window
            if loop.time() + delay >= deadline:
                break
            # After a failed long poll, fetch the saved page immediately when the link returns.
            wait = 0
        await asyncio.sleep(delay)
        delay = min(delay * 2, 5)
    if isinstance(failure, GateError):
        raise failure
    return failure


def _start_watch(state, binding, turn, device):
    key = feed_key(binding, turn, device)
    if key in state.turn_feeds:
        return
    feed = state.turn_feeds[key] = TurnFeed(state.nodes, binding["boot_id"])
    task = asyncio.create_task(_watch(state, binding, turn, device))
    state.watchers.add(task)

    def finished(done):
        state.watchers.discard(done)
        state.turn_feeds.pop(key, None)
        feed.suspend()
        if (observer := getattr(state, "observer", None)) is not None:
            observer.watcher_ended(binding["node_id"], binding["id"], turn)

    task.add_done_callback(finished)


def _feed_owner_available(state, feed, binding):
    node_id = binding["node_id"]
    nodes = state.nodes
    snapshot = nodes.snapshots.get(node_id) or {}
    return (nodes is feed.source and snapshot.get("bootId") == feed.boot_id == binding["boot_id"]
            and nodes.config.get(node_id) is not None and nodes.config[node_id].enabled
            and not (hasattr(nodes, "revoked") and nodes.revoked(node_id)))


async def _read_event_page(state, binding, turn, device, after, wait=1000, *,
                           retry_window=None, verify_frontier=False):
    feed = state.turn_feeds.get(feed_key(binding, turn, device))
    if feed is not None and _feed_owner_available(state, feed, binding):
        started = asyncio.get_running_loop().time()
        # A JSON snapshot must include a steer/tool result already committed
        # at Router, even if its shared subscription has not caught up yet.
        # A forward long-poll can await the next publication from that reader.
        snapshot = verify_frontier and (
            wait == 0 or feed.latest is not None and after < feed.latest["nextAfter"])
        doc = None if snapshot else await feed.read(after, wait)
        if not _feed_owner_available(state, feed, binding):
            raise GateError(503, "node_unavailable", "Источник журнала сменился во время чтения")
        if doc is not None and (not verify_frontier or doc["events"] or doc["done"]):
            return None, doc
        # A caller's wait interval covers both the live subscription and any
        # journal catch-up. Transport recovery keeps its existing retry policy.
        elapsed_ms = int((asyncio.get_running_loop().time() - started) * 1000)
        remaining = 0 if snapshot else max(0, wait - elapsed_ms)

        async def read():
            return await _follow_event_page(state, binding, turn, device, after, remaining,
                                            retry_window=retry_window)

        result = await feed.read_journal((after, remaining, retry_window), read)
        if not _feed_owner_available(state, feed, binding):
            raise GateError(503, "node_unavailable", "Источник журнала сменился во время чтения")
        return result
    # Historical reads, slow consumers outside the shared tail and recovery
    # after a process restart all use the same original Router journal cursor.
    return await _follow_event_page(state, binding, turn, device, after, wait, retry_window=retry_window)


async def _watch(state, binding, turn, device):
    feed = state.turn_feeds[feed_key(binding, turn, device)]
    after = 0
    nodes = state.nodes
    try:
        if hasattr(nodes, "supports_event_stream") and nodes.supports_event_stream(binding["node_id"]):
            try:
                binding = await state.routing.recover_boot(binding)
                if binding["boot_id"] != feed.boot_id:
                    return  # reconciler will start the reader on the verified binding
                path = _path(binding, f"/turns/{quote(turn, safe='')}/events")
                async with nodes.event_stream(binding["node_id"], path, after=after,
                                              expected_boot=binding["boot_id"]) as response:
                    if (response.status_code == 200 and
                            response.headers.get("content-type", "").split(";")[0] == "text/event-stream"):
                        async for page, size in stream_pages(response, turn, after):
                            if not _feed_owner_available(state, feed, binding):
                                break
                            page = await _apply_event_page(state, binding, turn, device, page, time.time_ns())
                            feed.publish(page, size)
                            after = page["nextAfter"]
                            if page["done"]:
                                return
            except GateError as failed:
                if failed.code not in ("node_unavailable", "node_protocol_error"):
                    raise
                # Resume a read, never the prompt or a tool command. The paged
                # request rechecks identity and handles expired journals/receipts.
                log.info("Подписка Router перешла на чтение журнала: node=%s turn=%s code=%s",
                         binding["node_id"], turn, failed.code)
        while True:
            response, doc = await _follow_event_page(state, binding, turn, device, after,
                                                     on_failure=feed.suspend)
            if doc is None:
                return
            if not _feed_owner_available(state, feed, binding):
                return
            feed.publish(doc, len(response.content))
            after = doc.get("nextAfter", after)
            if doc.get("done"):
                return
            await asyncio.sleep(0.01)
    except GateError as failed:
        log.warning("usage watcher %s остановлен: %s", turn, failed.code)


@router.get("/harness/agent/sessions", response_model=SessionList, response_model_exclude_unset=True)
async def agent_sessions(request: Request, device: Device = Depends(require_device)):
    state, result, cache = gate(request), [], {}
    bindings = state.routing.list(device)
    # Only the current process can serve a live list. If the local observation
    # is absent, pin the newest known binding and let request() probe as usual.
    # An unconfirmed generation stays suspended, never retry all prior boots.
    generations = {}
    for binding in bindings:
        if binding["boot_id"]:
            generations.setdefault(binding["node_id"], {})[binding["boot_id"]] = None

    async def read_node(node, boots):
        boot = (state.nodes.snapshots.get(node) or {}).get("bootId") or next(reversed(boots))
        if boot not in boots:
            return
        # Router checks both target headers before returning a list. A row
        # from a different boot must never establish the initial SDK alias.
        index = cache[node, boot] = {}
        try:
            response = await state.nodes.request(node, "GET", "/v1/sessions", expected_boot=boot)
            if (response.status_code != 200 or response.headers.get("X-Atlas-Node", node) != node
                    or response.headers.get("X-Atlas-Boot", boot) != boot):
                return
            doc = response.json()
        except (GateError, ValueError):
            return
        if isinstance(doc, dict) and isinstance(doc.get("sessions"), list):
            for row in doc["sessions"]:
                if isinstance(row, dict) and isinstance(local := row.get("id"), str):
                    index[local] = row if local not in index else None

    async with asyncio.TaskGroup() as group:
        for node, boots in generations.items():
            group.create_task(read_node(node, boots))
    active = await require_device(request)
    if (active.device_id, active.org, active.user_id) != (device.device_id, device.org, device.user_id):
        raise GateError(403, 'policy_denied', 'Владелец сессии изменился')
    # Revalidate once per page, including previously filled aliases. Reads
    # from different nodes can finish at different times during a rollover.
    latest = {row['id']: row for row in state.routing.list(active)}
    for binding in bindings:
        current = latest.get(binding['id'])
        if current is None:
            continue
        if _protected_history(current):
            try:
                check_grant(current, active, org_of(state, active))
            except GateError:
                result.append(dict(id=current['id'], model=current['model'],
                                   state='session_suspended', sdkSessionId=None))
                continue
        observed = state.nodes.snapshots.get(binding['node_id']) or {}
        if ((binding['node_id'], binding['boot_id']) in cache
                and observed.get('bootId') not in (None, binding['boot_id'])
                or any(current.get(key) != binding.get(key) for key in
                       ('node_id', 'boot_id', 'local_id', 'sdk_alias', 'resume_sdk_id',
                        'route', 'model', 'report_grant', 'child_reports', 'creation_scope'))
                or binding['sdk_id'] is not None and current['sdk_id'] != binding['sdk_id']):
            result.append(dict(id=current['id'], model=current['model'],
                               state='session_suspended', sdkSessionId=None))
            continue
        info = cache.get((binding["node_id"], binding["boot_id"]), {}).get(binding["local_id"])
        if info is not None and info.get("sdkSessionId"):
            try:
                state.routing.confirm_native(binding, info["sdkSessionId"])
            except GateError:
                info = None  # Do not publish a stale alias or hide unrelated sessions.
        if info is not None:
            result.append(dict(info, id=binding["id"], sdkSessionId=binding["sdk_alias"] if info.get("sdkSessionId") else None))
        else:
            result.append({"id": binding["id"], "model": binding["model"], "state": "session_suspended", "sdkSessionId": binding["sdk_alias"] if binding["sdk_id"] else None})
    return {"sessions": result}


@router.post("/harness/agent/sessions", response_model=SessionCreated,
             description="Create ACK confirms resume only when resumed is explicitly true. "
                         "sdkSessionId is returned by session listing/events, not by creation.")
async def agent_session_create(body: GateAgentSessionCreate, request: Request, device: Device = Depends(require_device)):
    state = await ready_gate(request)
    status, raw = await state.routing.create(
        device, None, None, body.model_dump(exclude_none=True), state.settings.ATLAS_GATE_AGENT_SESSIONS_PER_DEVICE,
        request.headers.get("idempotency-key"), selection=_CreateSelection(state, device, request, body))
    if body.childReports and status == 200:
        binding = state.routing.get(json.loads(raw)['id'], device, include_closed=True)
        if not await _report_access(state, binding, device, request):
            # Keep the immutable ACK. An old receipt no longer proves a live report channel.
            raise GateError(409, 'router_identity_mismatch', 'Исходная сессия отчётов больше не подтверждена')
    import httpx
    response = _response(httpx.Response(status, content=raw))
    response.headers.update(state.routing.creation_headers(
        device, request.headers.get("idempotency-key"), status, raw))
    # Keep the exact persisted success/rejection bytes and headers on replay.
    # Response intentionally bypasses response_model serialization/default injection.
    return response


@router.post("/harness/agent/sessions/{sid}/prompt")
async def agent_prompt(sid: str, body: PromptRequest, request: Request, device: Device = Depends(require_device)):
    state = gate(request)
    binding = state.routing.get(sid, device)
    # An already admitted prompt retains its exact receipt after a model
    # withdrawal. Revoked grants still deny access before any Router I/O.
    _configured(state, device, binding['route'], binding['model'])
    _policy(state, device, binding, request, require_model=False)
    binding = await state.routing.recover_boot(binding)
    mode = request.query_params.get("mode", "sse")
    if mode not in ("", "sse", "async"):
        raise GateError(422, "invalid_request", "неизвестный mode")
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    validate_account = await _refresh_binding(state, binding)
    validate_prompt(body, node_attachments(state.nodes.snapshots.get(binding['node_id'])))
    def validate_admission():
        validate_account()
        _configured(state, device, binding['route'], binding['model'])
        if change and _protected_history(binding):
            check_grant(binding, device, org_of(state, device))
        _policy(state, device, binding, request, require_model=not change)
        if body.adaptiveFiles and not _adaptive_offer(binding):
            raise GateError(409, 'adaptive_files_not_negotiated', 'Ход не согласовал адаптивные файлы')
        if body.adaptiveFiles and body.adaptiveFiles.bootId != binding['boot_id']:
            raise GateError(409, 'adaptive_files_reconfirmation_required', 'Привязка Router изменилась')
        if body.adaptiveFiles and not state.routing.adaptive_transport(binding['node_id']):
            raise GateError(409, 'adaptive_files_not_negotiated', 'Connector не подтвердил адаптивные файлы')
        validate_new_prompt(state, binding, device)
        def integer(name):
            value = request.headers.get(name)
            try:
                return None if value is None else int(value)
            except ValueError as error:
                raise GateError(422, 'recovery_fence_invalid', 'неверный recovery fence') from error
        state.recovery.check_admission(device, binding,
            conversation_id=request.headers.get('x-atlas-conversation-id'),
            branch_id=request.headers.get('x-atlas-branch-id'),
            inventory_id=request.headers.get('x-atlas-recovery-inventory'),
            generation=integer('x-atlas-recovery-generation'),
            control_epoch=integer('x-atlas-control-epoch'), db=state.store._db)
        if change:
            if state.store._db.execute('''SELECT 1 FROM router_operations WHERE session_id=? AND
                    (state IN ('prepared','unknown') OR (turn_id IS NOT NULL AND finished=0)) LIMIT 1''',
                    (sid,)).fetchone():
                raise GateError(409, 'session_recovery_pending', 'Сначала требуется завершить прежний ход')
            if binding['node_id'] not in change.nodes:
                raise GateError(403, 'policy_denied', 'Замена требует подтверждения прежнего аккаунта')
            _transition(change, 'prompt')
    digest = body_sha256(await request.json())
    key = request.headers.get("idempotency-key")
    # Read revocation outside Operations.begin's non-reentrant Store lock.
    # No await between plan sampling and the atomic reservation.
    state.publish_models_if_changed()
    change = _published_plan(state, device, binding['route'], binding['model'])
    try:
        operation, fresh = state.operations.begin(device, binding, "POST", _path(binding, "/prompt"), body.model_dump(),
            key, body.id, day, org_of(state, device).quota.agent_turns_per_day, state.nodes,
            validate_new=validate_admission, body_digest=digest)
    except GateError as error:
        if error.code == 'model_transition_required':
            # Late packets must remain fenced even after the original model
            # comes back. resolve_prompt atomically rechecks admission.
            proof = state.operations.resolve_prompt(device, binding, key or f'prompt:{sid}:{body.id}', body.id, digest)
            if proof.get('outcome') != 'not_sent' or proof.get('sealed') is not True:
                raise GateError(409, 'command_outcome_unknown', 'Сначала требуется сверить исходный ход') from error
            error.extra['recovery'] = proof
        raise
    response = await _deliver_operation(state, binding, operation, fresh,
                                       body.model_dump_json().encode(), {"mode": "async"})
    if response.status_code >= 400:
        return _operation_response(response, operation)
    if not operation.get("accounted"):
        _start_watch(state, binding, body.id, device)
    if mode == "async":
        return _operation_response(response, operation)

    async def stream():
        after = 0
        try:
            while True:
                _, doc = await _read_event_page(state, binding, body.id, device, after)
                if doc is None:
                    yield {"data": json.dumps({"type": "error", "id": body.id, "kind": "session_suspended", "message": "события Router недоступны"})}
                    return
                for ev in doc["events"]:
                    if ev.get('type') == 'subagent_report':
                        disclose = await _report_access(state, binding, device, request)
                        out = public_report(binding, body.id, ev, disclose=disclose)
                    else:
                        if _protected_history(binding):
                            await _report_access(state, binding, device, request, derived=True, project=False)
                        out = {k: v for k, v in ev.items() if k != 'seq'}
                    yield {"data": json.dumps(out, ensure_ascii=False)}
                after = doc["nextAfter"]
                if doc["done"]:
                    return
        except GateError as failed:
            yield {"data": json.dumps({"type": "error", "id": body.id, "kind": failed.code, "message": failed.message})}
    return EventSourceResponse(stream())


async def _bound_attachments(state, binding):
    response = await state.nodes.request(binding['node_id'], 'GET', _path(binding, '/attachments'), expected_boot=binding['boot_id'])
    if response.status_code == 200:
        try:
            caps = node_attachments({'attachments': response.json().get('capabilities')})
        except (ValueError, AttributeError):
            caps = None
        if caps is not None:
            # Even a new Router must not upgrade a legacy CREATE on restore.
            accepted = json.loads(binding.get('response') or '{}')
            if accepted.get('toolResultImages') is not True:
                caps['toolResultImages'] = False
            return caps
    if response.status_code in (408, 429) or response.status_code >= 500:
        raise GateError(503, 'attachment_capabilities_unavailable', 'Не удалось подтвердить возможности сессии')
    # Older Router has no negotiated endpoint. Keep its other known flags, never
    # promote node-wide support into a per-session tool-result acknowledgement.
    caps = node_attachments(state.nodes.snapshots.get(binding['node_id']))
    return dict(caps, toolResultImages=False) if caps is not None else None


def _attributed_command_missing(response, op):
    if response.status_code != 404 or response.json() != {'detail': 'command_not_found'}:
        return False
    identity = tuple(response.headers.get(k) for k in ('X-Atlas-Journal-Read', 'X-Atlas-Node', 'X-Atlas-Boot'))
    if identity == ('1', op['node_id'], op['boot_id']):
        return True
    # Older connectors do not relay journal attribution. Channel.request has
    # matched the authenticated work completion to this node + GET + command.
    # The fresh probe and boot-guarded POST still target the original instance.
    return (identity == (None, None, None) and
            response.extensions.get('atlas_connector_journal') == (op['node_id'], '/v1/commands/' + op['id']))


async def _control_receipt(state, op):
    current = state.store._one("SELECT * FROM router_operations WHERE id=?", (op["id"],))
    pending_steer = current.get('steer') and json.loads(current['steer'])['state'] in ('accepted', 'unknown')
    if tool_result_not_sent(current) or legacy_tools_not_sent(current):
        # Project an old local refusal as pending while looking for Router's receipt.
        current["state"] = "unknown"
    if current["state"] != "complete" or pending_steer:
        current["receiptState"] = "unavailable"
        try:
            response = await state.nodes.request(op["node_id"], "GET", "/v1/commands/" + op["id"])
            if response.status_code == 200:
                saved = response.json()
                current['receiptState'] = saved.get('state', 'unknown') if isinstance(saved, dict) else 'malformed'
                confirmed = state.operations.consume_receipt(current, saved)
                if confirmed is not None:
                    current = state.store._one('SELECT * FROM router_operations WHERE id=?', (op['id'],))
                elif current['receiptState'] == 'complete':
                    current['receiptState'] = 'malformed'
            elif response.status_code == 404 and (not (file_upload_path(current['method'], current['path']) or turn_stop.owner(op))
                                                   or _attributed_command_missing(response, current)):
                current['receiptState'] = 'missing'
        except (GateError, ValueError, KeyError, TypeError):
            pass
    return {**current, **(state.store._one('SELECT steer FROM router_operations WHERE id=?', (op['id'],)) or {})}


def _pending_control(op, *, idle_file=None):
    body = {"commandId": op["id"], "state": "pending",
                         "sessionId": op["session_id"],
                         "receiptState": op.get('receiptState', 'unconfirmed')}
    if op.get('steer'):
        from .steering import public
        body['steer'] = public(json.loads(op['steer']), op['session_id'])
    if idle_file:
        body['idleFileRecovery'] = idle_file
    return JSONResponse(body, status_code=202,
                        headers={"Retry-After": "1"})


async def _execute_control(state, binding, op, raw):
    try:
        response = await state.nodes.request(binding["node_id"], "POST", op["path"],
                    content=raw, expected_boot=binding["boot_id"], request_id=op["id"])
    except asyncio.CancelledError:
        state.operations.unknown(op["id"])
        raise
    except Exception:
        state.operations.unknown(op["id"])
    else:
        if response.status_code >= 500:
            # A connector can lose its own HTTP reply while Router's durable
            # command is still running. Its receipt is authoritative.
            state.operations.unknown(op["id"])
            await _control_receipt(state, op)
        else:
            state.operations.complete(op["id"], response)


async def _compact_control(request, device, binding, raw, request_id):
    state = gate(request)
    validate_account = await _refresh_binding(state, binding)
    op, fresh = state.operations.begin(device, binding, "POST", _path(binding, "/compact"),
                                      json.loads(raw) if raw else {}, request_id, nodes=state.nodes,
                                      validate_new=validate_account)
    if fresh:
        task = asyncio.create_task(_execute_control(state, binding, op, raw))
        state.watchers.add(task)
        task.add_done_callback(state.watchers.discard)
    if "respond-async" in request.headers.get("prefer", "").lower():
        return _pending_control(op)
    # Legacy callers still receive the final response. A lost internal HTTP response
    # starts receipt observation, never another inference or a failover.
    while True:
        current = await _control_receipt(state, op)
        if current["state"] == "complete":
            import httpx
            return _response(httpx.Response(current["status"], content=current["response"].encode()))
        if current["state"] == "unknown" and current.get("receiptState") in ("unavailable", "unknown"):
            raise GateError(503, "command_outcome_unknown", "итог сжатия пока неизвестен; сессия сохранена", command_id=op["id"])
        if await request.is_disconnected():
            return _pending_control(op)  # The tracked command remains alive.
        await asyncio.sleep(0.2)


@router.get("/harness/agent/sessions/{sid}/commands/{command_id}")
async def control_receipt(sid: str, command_id: str, request: Request,
                          device: Device = Depends(require_device)):
    return await _read_command_receipt(sid, command_id, request, device)


async def _read_command_receipt(sid, command_id, request, device, *, request_key=None):
    state = gate(request)
    binding = state.store._one("SELECT * FROM router_bindings WHERE id=? AND device_id=? AND org=?", (sid, device.device_id, device.org))
    if binding is None:
        raise GateError(404, "not_found", "сессия не найдена")
    _policy(state, device, binding, request, require_model=False, require_sdk=False)
    if state.nodes.revoked(binding['node_id']):
        raise GateError(503, 'node_unavailable', 'Router отозван')
    op = state.store._one("SELECT * FROM router_operations WHERE id=? AND device_id=? AND session_id=?",
                         (command_id, device.device_id, sid))
    if op is None:
        sealed = state.store._one('SELECT response FROM router_admission_fences WHERE id=? AND device_id=? AND org=? AND session_id=?',
                                 (command_id, device.device_id, device.org, sid))
        if sealed:
            return _admission_negative(json.loads(sealed['response']))
        if request_key and not state.store._one(
                'SELECT id FROM router_operations WHERE id=? UNION SELECT id FROM router_admission_fences WHERE id=?',
                (command_id, command_id)):
            from .errors import error_response
            return error_response(404, 'not_found', 'команда не найдена',
                                  headers={'X-Atlas-Command-Lookup': 'absent', 'Cache-Control': 'private, no-store'})
        raise GateError(404, "not_found", "команда не найдена")
    from .steering import CONTRACT_HEADER, TARGET_HEADER
    if request.headers.get(CONTRACT_HEADER) is not None or request.headers.get(TARGET_HEADER) is not None:
        expected = json.loads(op.get('steer') or '{}').get('_targetBoot')
        if (request.headers.get(CONTRACT_HEADER) != '1' or not expected or
                request.headers.get(TARGET_HEADER) != expected):
            raise GateError(409, 'steer_contract_mismatch', 'Сверка требует исходные заголовки intent', state='unknown')
    if op["status"] == 404 and op["path"].endswith("/prompt"):
        sealed = state.store._one("SELECT response FROM router_admission_fences WHERE id=? AND device_id=? "
                                  "AND org=? AND session_id=? AND turn_id=? AND body_sha256=?",
                                  (command_id, device.device_id, device.org, sid, op["turn_id"], op["body_sha256"]))
        if sealed:
            return _admission_negative(json.loads(sealed["response"]))
    if request_key and (state.operations.closed_prompt_candidate(op, binding)
                        or state.operations.rejection_candidate(op, binding)):
        proof, current = await _resolve_closed_prompt(
            state, device, binding, request_key, op["turn_id"], op["body_sha256"], request)
        if proof["outcome"] == "not_sent":
            return _admission_negative(proof)
    else:
        current = await _control_receipt(state, op)
    if binding['status'] == 'closed' and op['path'].endswith('/prompt') and current.get("receiptState") == "missing":
        current["receiptState"] = "unavailable"  # A closed binding cannot accept a transport retry.
    if current["state"] != "complete":
        if current.get('steer'):
            return _pending_control(current)  # Keep durable input evidence even if HTTP receipt is unavailable.
        if current.get("receiptState") in ('unknown', 'expired', 'malformed'):
            raise GateError(503, "command_outcome_unknown", "результат команды не подтверждён; требуется сверка",
                            command_id=op["id"], receiptState=current['receiptState'])
        idle = None
        if current.get('idle_file_scope') and current.get('receiptState') == 'missing':
            idle = await idle_files.grant(state, binding, current)
        return _pending_control(current, idle_file=idle)
    import httpx
    return await _public_operation(state, binding, current,
                                   httpx.Response(current["status"], content=current["response"].encode()),
                                   lookup=request_key is not None)


@router.get('/harness/agent/sessions/{sid}/commands')
async def receipt_by_key(sid: str, request: Request, requestId: str,
                         device: Device = Depends(require_device)):
    """Lost ACK: клиент знает исходный Idempotency-Key, но ещё не знает commandId."""
    state = gate(request)
    return await _read_command_receipt(sid, state.operations.key(device, requestId), request, device,
                                       request_key=requestId)


def _admission_negative(proof):
    return JSONResponse({'error': {'code': 'command_not_sent', 'message': 'Исходный intent закрыт до допуска'},
                         'recovery': proof}, status_code=409, headers={
        'X-Atlas-Command-State': 'complete', 'X-Atlas-Command-Id': proof['commandId'],
        'X-Atlas-Command-Outcome': 'not_sent', 'X-Atlas-Recovery-Version': '1',
        'Cache-Control': 'private, no-store'})


async def _closed_prompt_absent(state, binding, op):
    """An absent command is required for the existing admission fence."""
    return await _closed_prompt_proof(state, binding, op, rejection=None)


def _pre_admission_rejection(info, binding, op, response):
    """Only decode the source's admission decision. No inference from the SDK failure reason."""
    if not isinstance(response, dict):
        return False
    if "closed_prompt_rejection_v1" in info.get("capabilities", []):
        proof = response.get("promptAdmission")
        return (isinstance(proof, dict) and type(proof.get("version")) is int
                and proof == {"version": 1, "code": "dead_transport_before_admission",
                              "outcome": "not_sent", "sessionId": binding["local_id"], "turnId": op["turn_id"]})
    # Only these audited legacy builds used this envelope exclusively before
    # begin_turn. Do not downgrade malformed or unadvertised structured proofs.
    prefix = f"сессия {binding['local_id']} не найдена: умерла — "
    detail = response.get("detail")
    return (info.get("routerVersion") in ("0.8.58", "0.8.59") and set(response) == {"detail"}
            and isinstance(detail, str) and detail.startswith(prefix) and bool(detail[len(prefix):].strip()))


async def _closed_prompt_proof(state, binding, op, *, rejection):
    """Match the command and closed journal on the same Router generation."""
    node, boot = op["node_id"], op["boot_id"]
    try:
        info = await state.nodes.probe(node)
        if (not info or info.get("bootId") != boot
                or not ("closed_prompt_absence_v1" in info.get("capabilities", [])
                        or info.get("routerVersion") == "0.8.24")
                or not {"durable_commands", "durable_events"}.issubset(info.get("capabilities", []))):
            return False
        response = await state.nodes.request(node, "GET", _path(binding, "/reconcile"), expected_boot=boot)
        if response.status_code != 200:
            return False
        source = response.json()
        lifecycle = source.get("sessionRecovery", {})
        if (source.get("id") != binding["local_id"] or source.get("nodeId") != node
                or source.get("bootId") != boot or source.get("sdkSessionId") != binding["sdk_id"]
                or source.get("closed") is not True or source.get("recoverable") is not False
                or lifecycle.get("version") != 1 or lifecycle.get("busy") is not False
                or lifecycle.get("replacementRequired") is not True
                or "pendingTurnId" not in lifecycle or lifecycle["pendingTurnId"] is not None):
            return False
        turn = _path(binding, "/turns/" + quote(op["turn_id"], safe=""))
        command = await state.nodes.request(node, "GET", "/v1/commands/" + op["id"], expected_boot=boot)
        if rejection is None:
            if command.status_code != 404 or command.json() != {"detail": "command_not_found"}:
                return False
        else:
            from .receipts import completed_response
            if (not _pre_admission_rejection(info, binding, op, rejection) or info.get("nodeId") != node
                    or "closed_prompt_absence_v1" not in info.get("capabilities", [])
                    or command.status_code != 200 or type(lifecycle.get("version")) is not int):
                return False
            receipt = completed_response(command.json(), op["id"], require_id=True)
            if (receipt is None or receipt.status_code != 404 or receipt.json() != rejection
                    or not _pre_admission_rejection(info, binding, op, receipt.json())):
                return False
        checks = (
            (turn + "/receipt", None, "receipt_not_found"),
            (turn + "/events", {"after": 0, "wait": 0}, f"сессия {binding['local_id']} не найдена"),
        )
        for path, params, missing in checks:
            evidence = await state.nodes.request(node, "GET", path, params=params, expected_boot=boot)
            if evidence.status_code != 404 or evidence.json() != {"detail": missing}:
                return False
        latest = await state.nodes.probe(node)
        return bool(latest and latest.get("bootId") == boot and not state.nodes.revoked(node)
                    and (rejection is None or (latest.get("nodeId") == node
                                               and latest.get("routerVersion") == info.get("routerVersion")
                                               and _pre_admission_rejection(latest, binding, op, rejection)
                                               and {"closed_prompt_absence_v1", "durable_commands", "durable_events"}
                                               .issubset(latest.get("capabilities", [])))))
    except (GateError, ValueError, TypeError, AttributeError):
        return False


async def _resolve_closed_prompt(state, device, binding, key, turn_id, digest, request):
    rid = state.operations.key(device, key)
    async with state.operations.delivery_lock(rid):
        proof = state.operations.resolve_prompt(device, binding, key, turn_id, digest)
        op = state.store._one("SELECT * FROM router_operations WHERE id=?", (rid,))
        if proof["outcome"] == "not_sent" or not op:
            return proof, op
        current = op
        if state.operations.closed_prompt_candidate(op, binding):
            current = await _control_receipt(state, op)
        if current.get("receiptState") == "missing" and await _closed_prompt_absent(state, binding, current):
            proof = state.operations.resolve_prompt(device, binding, key, turn_id, digest, closed_journal=True)
        elif state.operations.rejection_candidate(current, binding):
            try:
                rejection = json.loads(current["response"])
            except (TypeError, ValueError):
                return proof, current
            if isinstance(rejection, dict) and await _closed_prompt_proof(state, binding, current, rejection=rejection):
                live = state.recovery.authorize(device, request, binding["id"], disclose=True)
                if live == binding:
                    proof = state.operations.resolve_prompt(device, binding, key, turn_id, digest, rejected=current)
        return proof, current


@router.post('/harness/agent/sessions/{sid}/commands/reconcile')
async def reconcile_prompt_admission(sid: str, body: PromptAdmissionResolve, request: Request,
                                     device: Device = Depends(require_device)):
    state = gate(request)
    binding = state.store._one('SELECT * FROM router_bindings WHERE id=? AND device_id=? AND org=?',
                              (sid, device.device_id, device.org))
    if binding is None:
        raise GateError(404, 'not_found', 'Сессия не найдена')
    _policy(state, device, binding, request, require_model=False, require_sdk=False)
    if state.nodes.revoked(binding['node_id']):
        raise GateError(503, 'node_unavailable', 'Router отозван')
    if binding['status'] in ('ready', 'closed'):
        proof, current = await _resolve_closed_prompt(
            state, device, binding, body.requestId, body.turnId, body.bodySha256, request)
        if proof['outcome'] != 'not_sent' and current and current['state'] == 'complete' and current['status'] == 202:
            try:
                ack = json.loads(current['response'])
            except (TypeError, ValueError):
                ack = None
            if isinstance(ack, dict) and ack.get('turnId') == body.turnId:
                import httpx
                return _operation_response(httpx.Response(202, content=current['response'].encode()), current)
    else:
        proof = state.operations.resolve_prompt(device, binding, body.requestId, body.turnId, body.bodySha256)
    if proof['outcome'] == 'not_sent':
        return _admission_negative(proof)
    return JSONResponse({'recovery': proof}, status_code=202, headers={'Retry-After': '1'})


def _operation_response(response, op):
    result = _response(response)
    if op.get('steer'):
        from .steering import public
        steer = public(json.loads(op['steer']), op['session_id'])
        # A later native observation can resolve a lost RPC reply. Keep the
        # original 503 in the journal, but expose a single coherent outcome.
        if 'target' in steer and steer['state'] == 'absorbed':
            result = JSONResponse({'ok': True, 'uuid': steer['uuid'], 'turn': steer['turnId'],
                                   'clientMessageId': steer['clientMessageId'], 'state': 'absorbed',
                                   'steer': steer})
        else:
            try:
                doc = json.loads(result.body)
                if isinstance(doc, dict):
                    doc['steer'] = steer
                    if 'target' in steer and 'state' in doc:
                        # The immutable ACK can still say accepted after a
                        # reboot made the current delivery state unknown.
                        doc.update(state=steer['state'], uuid=steer['uuid'], turn=steer['turnId'],
                                   clientMessageId=steer['clientMessageId'])
                        if steer['state'] != 'accepted':
                            doc.pop('ok', None)
                    result = JSONResponse(doc, status_code=result.status_code,
                                          headers={k: v for k, v in result.headers.items() if k != 'content-length'})
            except (ValueError, TypeError):
                pass
    result.headers['X-Atlas-Command-State'] = 'complete'
    result.headers['X-Atlas-Command-Id'] = op['id']
    return result


def _tool_result_pending(op):
    return GateError(503, "command_outcome_unknown",
                     "доставка команды ещё не подтверждена; требуется сверка той же операции",
                     command_id=op["id"])


async def _public_operation(state, binding, op, response, *, lookup=False):
    stop_owner = turn_stop.owner(op)
    if stop_owner and response.status_code == 200:
        import httpx
        reply = response.json()
        if not turn_stop.settled(reply, stop_owner):
            raise _tool_result_pending(op)
        response = httpx.Response(200, json=dict(reply, sessionId=op['session_id']))
    if file_upload_path(op['method'], op['path']):
        try:
            doc = response.json()
        except ValueError:
            doc = None
        if isinstance(doc, dict) and ('idleFileRecovery' in doc or lookup and op.get('idle_file_scope')):
            import httpx
            doc = await idle_files.project_ack(state, binding, op, doc, response.status_code, lookup=lookup)
            response = httpx.Response(response.status_code, json=doc)
    return _operation_response(response, op)


async def _check_image_owner(state, binding, device, request):
    await _check_result_owner(state, binding, device, request, require_model=True)


async def _check_result_owner(state, binding, device, request, *, require_model):
    """Recheck local authority after waiting for capabilities, delivery lock or socket."""
    current_device = await require_device(request)
    if (device.org, device.device_id, device.user_id) != (
            current_device.org, current_device.device_id, current_device.user_id):
        raise GateError(403, 'policy_denied', 'Владелец результата изменился')
    current = state.routing.get(binding['id'], current_device)
    if (any(current.get(k) != binding.get(k) for k in (
            'org', 'device_id', 'node_id', 'boot_id', 'local_id', 'route', 'model',
            'sdk_alias', 'resume_sdk_id', 'roles', 'report_grant', 'creation_scope'))
            or binding.get('sdk_id') is not None and current.get('sdk_id') != binding['sdk_id']
            or current['status'] != 'ready'):
        raise GateError(409, 'router_identity_mismatch', 'Привязка результата изменилась')
    _policy(state, current_device, current, request, require_model=require_model)


async def _deliver_operation(state, binding, op, fresh, raw, params, *, tool_result_turn=None, file_upload=False,
                             image_owner=None, bound_result=None):
    """Сверка ACK и повтор только с доказательством прежнего boot + durable dedup (#50/#60)."""
    import httpx

    async with state.operations.delivery_lock(op["id"]):
        op = state.store._one("SELECT * FROM router_operations WHERE id=?", (op["id"],))
        if legacy_tools_not_sent(op):
            # begin() has matched the owner, session, key and request fingerprint.
            # Enter normal receipt recovery before issuing any Router mutation.
            state.store._exec("UPDATE router_operations SET state='unknown',status=NULL,response=NULL "
                              "WHERE id=? AND state='complete' AND status=503 AND response=?",
                              (op["id"], op["response"]))
            op = state.store._one("SELECT * FROM router_operations WHERE id=?", (op["id"],))
        not_sent = tool_result_not_sent(op)
        fresh = fresh and op["state"] == "prepared"
        file_preflight = file_upload and op['file_preflight'] is not None
        record_file_refusal = False
        dispatched = False

        def uncertain():
            state.operations.unknown(op["id"])
            if dispatched and op["state"] == "unknown" and getattr(state, "observer", None):
                # New evidence after an authorized dispatch, even if the state
                # was already unknown. Receipt-only reads do not reset a budget.
                state.observer.redispatched(op["node_id"], op["id"])

        stop_owner = turn_stop.owner(op)
        if op["state"] == "complete" and not not_sent:
            if op.get('steer'):
                op = await _control_receipt(state, op)
            return httpx.Response(op["status"], content=op["response"].encode())
        try:
            if not fresh:
                receipt = await state.nodes.request(binding["node_id"], "GET", "/v1/commands/" + op["id"])
                if receipt.status_code == 200:
                    response = state.operations.consume_receipt(op, receipt.json(), require_id=file_upload)
                    if response is not None:
                        return response
                    raise _tool_result_pending(op)
                if receipt.status_code != 404:
                    raise _tool_result_pending(op)
                if (file_upload or stop_owner) and not _attributed_command_missing(receipt, op):
                    raise _tool_result_pending(op)
                if (op.get('steer') or op['path'].endswith('/interrupt')
                        or (not_sent and tool_result_turn is None)):
                    # Absence is not proof of non-admission, even on the same boot.
                    # A legacy interrupt targets the current session turn at handler
                    # entry, so a previously missing command can stop a successor.
                    # Observe its original receipt; never re-dispatch an unknown Stop.
                    raise _tool_result_pending(op)
                # 404 разрешает повтор только при прежнем boot и durable дедупликации.
                # Для старой записи без boot свидетельств недостаточно: ничего не посылаем.
                info = await state.nodes.probe(binding["node_id"])
                if (not info or not op["boot_id"] or info["bootId"] != op["boot_id"]
                        or binding["boot_id"] != op["boot_id"]
                        or "durable_commands" not in info.get("capabilities", [])):
                    raise _tool_result_pending(op)
                if op['path'].endswith('/prompt'):
                    state.publish_models_if_changed()
                    allowed = {m['model'] for m in state.bodies.get(binding['org'], {}).get('models', [])
                               if m['route_id'] == binding['route'] and m.get('enabled', True)}
                    roles = {a['model'] for a in json.loads(binding['roles'])
                             if a.get('model') not in ('', None, 'inherit')}
                    if binding['model'] not in allowed or not roles.issubset(allowed):
                        raise _tool_result_pending(op)
                if stop_owner and not turn_stop.supported(state.nodes, binding):
                    raise _tool_result_pending(op)
                if tool_result_turn is not None:
                    proof = await _tool_recovery_state(state, binding, op, tool_result_turn, json.loads(raw)["callId"])
                    if not (proof and proof.get("waiting") is True and proof.get("retryAllowed") is True
                            and proof.get("commandState") == "missing"):
                        raise _tool_result_pending(op)
            extra = {"tool_result_turn": tool_result_turn} if tool_result_turn is not None else {}
            if stop_owner and not state.store._one(
                    "SELECT 1 FROM router_bindings b JOIN devices d ON d.device_id=b.device_id AND d.org=b.org"
                    " WHERE b.id=? AND b.status='ready' AND b.device_id=? AND b.node_id=? AND b.boot_id=?"
                    " AND b.local_id=? AND d.revoked_at IS NULL",
                    (op['session_id'], op['device_id'], op['node_id'], op['boot_id'], stop_owner['sessionId'])):
                # The receipt lookup may have yielded while the binding was closed or the owner revoked.
                raise _tool_result_pending(op)
            if op['path'].endswith('/prompt') or (not fresh and op['path'].endswith('/tools')):
                source = state.store._one('SELECT status FROM router_bindings WHERE id=?', (op['session_id'],))
                if not source or source['status'] != 'ready':
                    raise _tool_result_pending(op)
            if file_upload and not fresh:
                mode = None
                if op.get('idle_file_scope'):
                    mode = await idle_files.authority(state, binding, op)
                    if not mode:
                        raise _tool_result_pending(op)
                if not state.operations.file_dispatch_guard(op, binding, idle=mode == 'idle'):
                    raise _tool_result_pending(op)
                op['file_preflight'] = None
            if file_upload and op.get('idle_file_scope'):
                if not idle_files.authorized(state.store, binding, op):
                    raise _tool_result_pending(op)
                extra['idle_file_digest'] = op['body_sha256']
            # A preflight failure on a retry of an already ambiguous dispatch says
            # nothing about the first attempt. Only an unbroken local refusal can be renewed.
            record_file_refusal = file_upload and (fresh or file_preflight)
            if image_owner is not None:
                await _check_image_owner(state, binding, *image_owner)
            if fresh and bound_result is not None:
                extra['bound_result'] = bound_result
            dispatched = True
            response = await state.nodes.request(
                binding["node_id"], op['method'], op["path"], content=raw, params=params,
                expected_boot=op["boot_id"] or binding["boot_id"], request_id=op["id"], **extra)
        except asyncio.CancelledError:
            uncertain()
            raise
        except GateError as failed:
            if stop_owner:
                uncertain()
                raise _tool_result_pending(op) from failed
            if record_file_refusal and isinstance(failed, GateFreshNodeError):
                refused = httpx.Response(503, json={'error': {'code': failed.code,
                    'message': failed.message, 'deliveryState': 'not_sent'}})
                if state.operations.file_dispatch_guard(op, binding, refusal=failed, response=refused) and not failed.retryable:
                    return refused
                raise _tool_result_pending(op) from failed
            if fresh and isinstance(failed, GateFreshNodeError):
                # Nodes проверил identity/доступность ДО отправки. Это известный
                # отказ доставки, в отличие от потерянного ответа принятой команды.
                detail = {'code': failed.code, 'message': failed.message, 'deliveryState': 'not_sent'}
                tools = op['method'] == 'POST' and op['path'].endswith('/tools')
                if tools:
                    detail['retryable'] = failed.retryable
                response = httpx.Response(503, json={'error': detail})
                if op.get('steer'):
                    state.operations.observe_steer(op['id'], {**json.loads(op['steer']), 'state': 'not_applied'})
                state.operations.complete(op['id'], response, pre_dispatch=(binding, failed))
                if (tools and failed.retryable) or (op['method'] == 'POST' and op['path'].endswith('/tool_result')):
                    raise _tool_result_pending(op) from failed
                return response
            uncertain()
            log.warning("command pending: command=%s node=%s code=%s cause=%s",
                        op["id"], binding["node_id"], failed.code,
                        type(failed.__cause__).__name__ if failed.__cause__ else "none")
            if failed.status >= 500 or failed.code == "command_outcome_unknown":
                raise _tool_result_pending(op) from failed
            raise
        except (ValueError, KeyError, TypeError, AttributeError) as failed:
            uncertain()
            raise _tool_result_pending(op) from failed
        try:
            if stop_owner and not turn_stop.definitive(response.status_code, response.json(), stop_owner):
                raise ValueError('unconfirmed scoped Stop receipt')
            state.operations.complete(op["id"], response)
        except (ValueError, KeyError, TypeError, AttributeError) as failed:
            uncertain()
            raise _tool_result_pending(op) from failed
        return response


async def _catalog_binding(state, request, device, binding):
    active = await require_device(request)
    if (active.device_id, active.org, active.user_id) != (device.device_id, device.org, device.user_id):
        raise GateError(409, 'router_identity_mismatch', 'Владелец каталога изменился во время чтения')
    current = state.routing.get(binding['id'], active)
    if any(current[k] != binding[k] for k in ('node_id', 'local_id', 'boot_id', 'sdk_alias', 'resume_sdk_id', 'route')):
        raise GateError(409, 'router_identity_mismatch', 'Привязка каталога изменилась во время чтения')
    _policy(state, active, current, request, require_model=False, require_sdk=False)
    accepted = json.loads(binding.get('response') or '{}').get('sdkTools') or {}
    if accepted.get('files') and not org_of(state, active).sdk_tools.files:
        raise GateError(403, 'policy_denied', 'Файлы SDK больше не разрешены организацией')
    return current


async def _delegate(request, device, sid, method, suffix, *, tool_result=None, prior_file_owner=None):
    state = gate(request)
    media_read = method == 'GET' and (suffix == '/media' or suffix.startswith('/media/'))
    binding = state.routing.get(sid, device, include_closed=media_read)
    # Revocation blocks further work, not observing/stopping/deleting owned work.
    control = method in ('GET', 'DELETE') or suffix == '/interrupt' or suffix.endswith('/stop')
    has_images = bool(tool_result and tool_result.attachments)
    _policy(state, device, binding, request, require_model=has_images or suffix in ("/steer", "/tools", "/compact"),
            require_sdk=not control)
    protected_data = (_protected_history(binding) and method != 'DELETE'
                      and suffix.lstrip('/').split('/', 1)[0] in ('files', 'media', 'documents'))
    if protected_data:
        check_grant(binding, device, org_of(state, device))
    read_options = {}
    if method == 'GET' and suffix == '/files' and hasattr(state.nodes, 'file_read_owner'):
        owner = await state.nodes.file_read_owner(binding['node_id'], binding['local_id'])
        if prior_file_owner is not None:
            if (owner is None or owner.origin is not prior_file_owner.origin or owner.boot == prior_file_owner.boot
                    or owner.node_id != prior_file_owner.node_id or owner.local_id != prior_file_owner.local_id):
                raise GateError(409, 'router_identity_mismatch', 'Новый запуск исходного Router не подтверждён')
        if owner is not None:
            read_options['file_read'] = owner
    bound_result = None
    if (method == 'POST' and suffix == '/tool_result' and tool_result is not None
            and not has_images and not request.query_params and hasattr(state.nodes, 'bind_result')):
        # A bound callback cannot move to another process. Its authenticated
        # POST verifies the exact boot before admission on the Router itself.
        nodes = state.nodes

        async def authorize():
            await _check_result_owner(state, binding, device, request, require_model=False)
            if state.nodes is not nodes:
                raise GateError(409, 'router_identity_mismatch', 'Канал результата изменился')
        bound_result = nodes.bind_result(binding, tool_result.callId, authorize)
    if bound_result is None and (not media_read or binding['status'] == 'closed'):
        binding = await state.routing.recover_boot(binding, **read_options)
    if has_images:
        validate_tool_result(tool_result, await _bound_attachments(state, binding))
        await _check_image_owner(state, binding, device, request)
    raw = await request.body()
    request_id = request.headers.get("idempotency-key")
    if not request_id and suffix == "/tool_result":
        request_id = "tool-result:" + sid + ":" + str(json.loads(raw).get("callId", ""))
    if method == "POST" and suffix == "/compact":
        return await _compact_control(request, device, binding, raw, request_id)
    if method == "DELETE":
        await _check_close(state, sid)
    op = None
    if method != "GET":
        op, fresh = state.operations.begin(device, binding, method, _path(binding, suffix), json.loads(raw) if raw else {}, request_id, nodes=state.nodes)
        if bound_result is not None and not fresh:
            # A matching prior key always takes the ordinary reconciliation
            # path, including any superseding boot and the durable receipt.
            binding = await state.routing.recover_boot(binding)
            bound_result = None
        response = await _deliver_operation(state, binding, op, fresh, raw, request.query_params,
                                            image_owner=(device, request) if has_images else None,
                                            bound_result=bound_result,
                                            file_upload=method == 'POST' and suffix == '/files' and bool(request_id))
        return await _public_operation(state, binding, op, response)
    context_order = time.time_ns()
    response = await state.nodes.request(binding["node_id"], method, _path(binding, suffix),
                                         content=raw, params=request.query_params,
                                         expected_boot=None if media_read and binding['status'] != 'closed' else binding["boot_id"],
                                         **read_options)
    if protected_data and suffix != '/files' and response.status_code < 300:
        await _report_access(state, binding, device, request, derived=True, project=False)
    if method == "GET" and suffix == "/context" and response.status_code == 200:
        context = response.json()
        if state.context_windows.observe(binding, context, context_order, enrich=True):
            await state.publish_contexts()
            return JSONResponse(context)
    if method == 'GET' and suffix in ('/files', '/sdk-tools') and response.status_code == 200:
        from .input_recovery import validate, public
        doc = response.json()
        if suffix == '/sdk-tools':
            doc['turnScopedStop'] = {'version': 1, 'supported': turn_stop.supported(state.nodes, binding)}
        if suffix == '/sdk-tools' and 'questionAnswers' in doc:
            from .question_answers import capability as question_capability, negotiate as negotiate_questions
            doc['questionAnswers'] = (question_capability(doc['questionAnswers'], binding)
                if request.query_params.get('questionAnswers') == '1'
                else await negotiate_questions(state.nodes, binding))
        if suffix == '/sdk-tools' and 'steering' in doc:
            from .steering import bound_capability, capability, negotiate
            if (request.query_params.get('steering') != '1'
                    and capability(doc['steering']).get('supported') is not False):
                doc['steering'] = await negotiate(state.nodes, binding)
            else:
                doc['steering'] = bound_capability(doc['steering'], binding)
        proof = doc.get('inputRecovery')
        sdk_id = binding.get('sdk_id')
        # Background sync can publish the first native ID while /files is in flight.
        # Confirm it on the same pinned transport even without an inputRecovery proof.
        observed_id = None
        if read_options and sdk_id is None and proof is None:
            observed_id = state.routing.get(sid, device)['sdk_id']
        if observed_id is not None or (proof is not None and not sdk_id):
            saved = await state.nodes.request(binding['node_id'], 'GET', _path(binding, '/reconcile'),
                                              expected_boot=binding['boot_id'], **read_options)
            if saved.status_code != 200:
                raise GateError(409, 'input_recovery_unavailable', 'Привязка файловой сессии не подтверждена')
            try:
                metadata = saved.json()
            except ValueError:
                metadata = None
            if (not isinstance(metadata, dict) or metadata.get('id') != binding['local_id']
                    or metadata.get('nodeId') != binding['node_id'] or metadata.get('bootId') != binding['boot_id']
                    or not isinstance(metadata.get('sdkSessionId'), str) or not metadata['sdkSessionId']
                    or (read_options and metadata.get('closed', False) is not False)):
                raise GateError(409, 'input_recovery_mismatch', 'Идентичность файловой сессии не подтверждена')
            sdk_id = metadata['sdkSessionId']
            validate(metadata.get('inputRecovery'), binding['local_id'], sdk_id)
            if (read_options and binding['resume_sdk_id'] and sdk_id != binding['resume_sdk_id']
                    and json.loads(binding['response'] or '{}').get('resumed') is True):
                raise GateError(409, 'router_identity_mismatch', 'Возобновлённая история каталога не совпадает')
        if read_options:
            current = await _catalog_binding(state, request, device, binding)
            if (current['sdk_id'] not in (binding['sdk_id'], sdk_id)
                    or observed_id is not None and (sdk_id != observed_id or current['sdk_id'] != observed_id)):
                raise GateError(409, 'router_identity_mismatch', 'Привязка каталога изменилась во время чтения')
        if protected_data:
            await _report_access(state, binding, device, request, derived=True, project=False)
        validate(proof, binding['local_id'], sdk_id)
        if proof is not None:
            doc['inputRecovery'] = public(proof, binding)
        if (suffix == '/sdk-tools' and doc.get('steering', {}).get('childReportV1') is True
                and not await _report_access(state, binding, device, request)):
            doc['steering'].pop('childReportV1')
        return JSONResponse(doc)
    return _response(response)


@router.post("/harness/agent/sessions/{sid}/tool_result")
async def agent_tool_result(sid: str, body: ToolResultRequest, request: Request, device: Device = Depends(require_device)):
    turn_id = request.headers.get("x-atlas-tool-result-turn")
    if turn_id is not None:
        state = gate(request)
        binding = state.routing.get(sid, device)
        _policy(state, device, binding, request, require_model=bool(body.attachments))
        key = f"tool-result:{sid}:{body.callId}"
        if request.headers.get("idempotency-key") != key or request.query_params:
            raise GateError(409, "tool_result_recovery_mismatch", "Требуется исходный ключ результата")
        raw = await request.body()
        digest = body_sha256(json.loads(raw))
        op = _original_tool_operation(state, device, binding, turn_id, body.callId, digest)
        if body.attachments:
            validate_tool_result(body, await _bound_attachments(state, binding))
            await _check_image_owner(state, binding, device, request)
        if op is None:
            candidate = _unregistered_tool_operation(state, device, binding, turn_id, body.callId)
            _check_tool_admission(state, device, binding, candidate, body.callId, digest,
                                  request.headers.get("x-atlas-tool-result-admission", ""))
            try:
                proof = await _tool_recovery_state(state, binding, candidate, turn_id, body.callId)
            except (GateError, ValueError):
                proof = None
            if not _waiting_tool_retry(proof):
                raise _tool_result_pending(candidate)
            # The original POST can arrive while Router evidence is read. begin()
            # binds both arrivals to the same key and exact body before forwarding.
            op, _ = state.operations.begin(
                device, binding, "POST", _path(binding, "/tool_result"), json.loads(raw), key,
                turn_id=turn_id, nodes=state.nodes, body_digest=digest)
        try:
            proof = await _tool_recovery_state(state, binding, op, turn_id, body.callId)
        except (GateError, ValueError):
            proof = None
        if proof is None:
            raise _tool_result_pending(op)
        return _operation_response(await _deliver_operation(
            state, binding, op, False, raw, None, tool_result_turn=turn_id,
            image_owner=(device, request) if body.attachments else None), op)
    return await _delegate(request, device, sid, "POST", "/tool_result", tool_result=body)


def _original_tool_operation(state, device, binding, turn_id, call_id, digest):
    key = f"tool-result:{binding['id']}:{call_id}"
    op = state.store._one(
        "SELECT * FROM router_operations WHERE id=? AND device_id=? AND session_id=? AND method='POST' AND path=?",
        (state.operations.key(device, key), device.device_id, binding["id"], _path(binding, "/tool_result")))
    if op and (op["body_sha256"] != digest or not turn_id or op["turn_id"] not in (None, turn_id)):
        raise GateError(409, "tool_result_recovery_mismatch", "Ход или хеш исходного результата не совпадает")
    return op


def _unregistered_tool_operation(state, device, binding, turn_id, call_id):
    # Evidence lookup must not register a command or manufacture an ACK.
    return {"id": state.operations.key(device, f"tool-result:{binding['id']}:{call_id}"),
            "node_id": binding["node_id"], "boot_id": binding["boot_id"], "turn_id": turn_id}


def _tool_admission_identity(device, binding, op, call_id, digest):
    return {"purpose": "tool_result_initial_admission", "deviceId": device.device_id,
            "org": device.org, "sessionId": binding["id"], "turnId": op["turn_id"],
            "callId": call_id, "commandId": op["id"], "bodySha256": digest,
            "nodeId": op["node_id"], "bootId": op["boot_id"]}


def _check_tool_admission(state, device, binding, op, call_id, digest, token):
    try:
        claims = jwt.decode(token, state.key.public, algorithms=["EdDSA"],
                            audience="atlas-gate:tool-result-admission",
                            options={"require": ["iat", "exp", "aud"]})
    except jwt.InvalidTokenError as failed:
        raise GateError(409, "tool_result_admission_mismatch",
                        "Требуется действующее разрешение доставки исходного результата") from failed
    expected = _tool_admission_identity(device, binding, op, call_id, digest)
    if any(claims.get(key) != value for key, value in expected.items()):
        raise GateError(409, "tool_result_admission_mismatch", "Разрешение принадлежит другому результату")


def _waiting_tool_retry(proof):
    return bool(proof and proof.get("waiting") is True and proof.get("retryAllowed") is True
                and proof.get("commandState") == "missing")


async def _tool_recovery_state(state, binding, op, turn_id, call_id):
    if op["node_id"] != binding["node_id"] or not op["boot_id"] or op["boot_id"] != binding["boot_id"]:
        return None
    info = state.nodes.snapshots.get(binding["node_id"])
    if not info or time.monotonic() - info.get("observed", 0) > 5:
        info = await state.nodes.probe(binding["node_id"])
    if (not info or info.get("bootId") != op["boot_id"]
            or not {"tool_result_recovery_v1", "durable_commands"}.issubset(info.get("capabilities", []))):
        return None
    response = await state.nodes.request(
        binding["node_id"], "GET", _path(binding, f"/turns/{quote(turn_id, safe='')}/tool-result-recovery"),
        params={"callId": call_id, "commandId": op["id"]}, expected_boot=op["boot_id"])
    if response.status_code != 200:
        return None
    proof = response.json()
    if isinstance(proof, dict) and proof.get("callKnown") is True and all(proof.get(key) == value for key, value in {
        "version": 1, "nodeId": binding["node_id"], "bootId": op["boot_id"],
        "sessionId": binding["local_id"], "turnId": turn_id, "callId": call_id, "commandId": op["id"],
    }.items()):
        return proof
    return None


@router.get("/harness/agent/sessions/{sid}/turns/{turn_id}/tool-result-recovery")
async def tool_result_recovery(sid: str, turn_id: str, callId: str, bodySha256: str,
                               request: Request, device: Device = Depends(require_device)):
    state = gate(request)
    binding = state.routing.get(sid, device)
    _policy(state, device, binding, request, require_model=False)
    op = _original_tool_operation(state, device, binding, turn_id, callId, bodySha256)
    registered = op is not None
    if not registered:
        if request.query_params.get("initialAdmission") != "1":
            raise GateError(404, "not_found", "Исходная доставка не найдена")
        op = _unregistered_tool_operation(state, device, binding, turn_id, callId)
        if len(bodySha256) != 64 or any(c not in "0123456789abcdef" for c in bodySha256):
            raise GateError(422, "invalid_request", "Требуется SHA-256 исходного результата")
    async with state.operations.delivery_lock(op["id"]):
        current = await _control_receipt(state, op) if registered else None
        try:
            proof = await _tool_recovery_state(state, binding, op, turn_id, callId)
        except (GateError, ValueError):
            proof = None
    outcome, retry = "unknown", False
    if proof and current is not None and current["state"] == "complete":
        try:
            receipt = json.loads(current["response"])
        except (ValueError, TypeError):
            receipt = None
        if isinstance(receipt, dict) and receipt.get("callId") == callId:
            if current["status"] == 200 and receipt.get("status") == "accepted":
                outcome = "accepted"
            elif current["status"] == 409 and receipt.get("status") == "turn_not_waiting":
                outcome = "closed"
    elif current is None or current.get("receiptState") == "missing":
        retry = _waiting_tool_retry(proof)
    document = {"version": 1, "sessionId": sid, "turnId": turn_id, "callId": callId,
                         "requestId": f"tool-result:{sid}:{callId}", "commandId": op["id"],
                         "bodySha256": bodySha256, "outcome": outcome, "retryAllowed": retry,
                         "operationRegistered": registered}
    if not registered and retry:
        now = int(time.time())
        document["admissionProof"] = state.key.sign({
            **_tool_admission_identity(device, binding, op, callId, bodySha256),
            "aud": "atlas-gate:tool-result-admission", "iat": now, "exp": now + 300})
    return JSONResponse(document,
                        headers={"Cache-Control": "private, no-store"})


@router.post("/harness/agent/sessions/{sid}/turns/{turn_id}/stop")
async def agent_turn_stop(sid: str, turn_id: str, request: Request, device: Device = Depends(require_device)):
    state = gate(request)
    binding = state.routing.get(sid, device)
    _policy(state, device, binding, request, require_model=False, require_sdk=False)
    key = request.headers.get('idempotency-key')
    if not key or not key.strip() or len(key) > 200:
        raise GateError(400, 'invalid_request', 'Требуется исходный Idempotency-Key Stop')
    if (turn_id in ('.', '..') or len(turn_id) > 200 or any(c in turn_id for c in ('/', '\\', '%'))
            or request.query_params):
        raise GateError(400, 'invalid_request', 'Некорректный адрес Stop')
    try:
        body = await request.json()
    except ValueError:
        body = None
    if body != {}:
        raise GateError(400, 'invalid_request', 'Адресный Stop принимает пустой объект')

    if state.nodes.revoked(binding['node_id']):
        raise GateError(503, 'node_unavailable', 'Router отозван')

    def validate_owner():
        if not turn_stop.supported(state.nodes, binding):
            raise GateError(409, 'turn_stop_unsupported', 'Router не подтвердил адресный Stop для этой сессии')
        # A recovered public binding may now have a different Router boot. A
        # Stop is admitted only on the physical owner that admitted this turn.
        if not state.store._db.execute(
                "SELECT 1 FROM router_operations p JOIN router_bindings b ON b.id=p.session_id AND b.device_id=p.device_id"
                " AND b.node_id=p.node_id AND b.boot_id=p.boot_id WHERE b.status='ready' AND b.id=? AND b.org=?"
                " AND p.device_id=? AND p.node_id=? AND p.boot_id=? AND p.path=? AND p.turn_id=?"
                " AND p.method='POST' AND p.state='complete' AND p.status BETWEEN 200 AND 299",
                (sid, device.org, device.device_id, binding['node_id'], binding['boot_id'],
                 _path(binding, '/prompt'), turn_id)).fetchone():
            raise GateError(409, 'turn_stop_owner_unconfirmed', 'Не подтверждён исходный владелец хода')
    op, fresh = state.operations.begin(device, binding, 'POST', _path(binding, f"/turns/{quote(turn_id, safe='')}/stop"),
                                       {}, key, validate_new=validate_owner)
    response = await _deliver_operation(state, binding, op, fresh, b'{}', None)
    return await _public_operation(state, binding, op, response)


@router.post("/harness/agent/sessions/{sid}/interrupt")
async def agent_interrupt(sid: str, request: Request, device: Device = Depends(require_device)):
    return await _delegate(request, device, sid, "POST", "/interrupt")


@router.post("/harness/agent/sessions/{sid}/steer")
async def agent_steer(sid: str, body: SteerRequest, request: Request, device: Device = Depends(require_device)):
    from .steering import capability, validate, verify_target, CONTRACT_HEADER, TARGET_HEADER
    contract, target_boot = request.headers.get(CONTRACT_HEADER), request.headers.get(TARGET_HEADER)
    if body.expectedTurnId is None and contract is None and target_boot is None:
        return await _delegate(request, device, sid, "POST", "/steer")
    if contract != '1' or body.expectedTurnId is None or not target_boot or len(target_boot) > 200:
        raise GateError(422, 'steer_contract_required', 'Точный steer требует contract1, target boot и paired IDs',
                        state='unknown')  # A malformed retry cannot negate an already admitted key.
    state = gate(request)
    binding = state.routing.get(sid, device)
    _policy(state, device, binding, request)
    key = request.headers.get('idempotency-key')
    state.operations.key(device, key)  # strong v1 requires the original stable key
    raw = await request.body()
    original = json.loads(raw)
    # Steering identity is over immutable outbox HTTP bytes, including omission
    # of defaults and Unicode encoding; prompt recovery keeps its own old rule.
    digest = hashlib.sha256(raw).hexdigest()
    metadata = {'version': 1, 'sessionId': binding['local_id'], 'turnId': body.expectedTurnId,
                'clientMessageId': body.clientMessageId, 'uuid': None, 'state': 'unknown',
                'bodySha256': digest, '_targetBoot': target_boot, '_contract': 1, '_org': device.org}
    if body.target is not None:
        metadata['target'] = body.target.model_dump()
    op, fresh = state.operations.begin(device, binding, 'POST', _path(binding, '/steer'), original, key,
                                      body_digest=digest, steer=metadata)
    if not fresh and op['state'] == 'prepared':
        # The original handler owns preflight/dispatch. A concurrent retry
        # must not turn a missing Router receipt into unknown before it sends.
        return _pending_control(op)
    if fresh:
        # Persist preflight negatives under the original key too: a later
        # capability/profile change must not admit the same rejected intent.
        try:
            negotiated = await verify_target(state.nodes, binding, target_boot, body)
            if negotiated.status_code != 200:
                error = json.loads(_response(negotiated).body).get('error') or {}
                error = error if isinstance(error, dict) else {}
                raise GateError(negotiated.status_code, error.get('code', 'steering_unavailable'),
                                error.get('message', 'Router не подтвердил активный runtime'))
            try:
                caps = capability(negotiated.json().get('steering'))
            except (ValueError, AttributeError, TypeError):
                caps = capability(None)
            validate(body, caps)
            if caps['targetBootId'] != target_boot or caps['targetNodeId'] != binding['node_id']:
                raise GateError(409, 'steer_target_boot_mismatch', 'Сессия подтвердила другой runtime')
            # Metadata reads can yield to revocation, session closure or a binding change.
            if body.target is not None:
                active = await require_device(request)
                current = state.routing.get(sid, active)
                if ((active.device_id, active.org, active.user_id) != (device.device_id, device.org, device.user_id)
                        or any(current[k] != binding[k] for k in ('node_id', 'local_id', 'boot_id', 'route'))):
                    raise GateError(409, 'router_identity_mismatch', 'Владелец адресного steer изменился')
                _policy(state, active, current, request)
            validate_prompt(PromptRequest(id=body.clientMessageId, text=body.text, attachments=body.attachments),
                            None)  # Legacy prompt/upload ceilings are not strong SDK input limits.
        except asyncio.CancelledError:
            # The target verification is read-only. No dispatch has begun.
            import httpx
            state.operations.complete(op['id'], httpx.Response(409, json={
                'error': {'code': 'steer_preflight_cancelled', 'message': 'Проверка адресата прервана',
                          'state': 'not_applied', 'deliveryState': 'not_sent'},
                'steer': {**metadata, 'state': 'not_applied'}}))
            raise
        except GateError as failed:
            import httpx
            response = httpx.Response(failed.status, json={
                'error': {'code': failed.code, 'message': failed.message, **failed.extra,
                          'state': 'not_applied', 'deliveryState': 'not_sent'},
                'steer': {**metadata, 'state': 'not_applied'}})
            state.operations.complete(op['id'], response)
            return _operation_response(response, state.store._one('SELECT * FROM router_operations WHERE id=?', (op['id'],)))
    response = await _deliver_operation(state, binding, op, fresh, raw, request.query_params)
    current = state.store._one('SELECT * FROM router_operations WHERE id=?', (op['id'],))
    return _operation_response(response, current)


@router.post("/harness/agent/sessions/{sid}/tools")
async def agent_tools(sid: str, body: ToolsUpdate, request: Request, device: Device = Depends(require_device)):
    return await _delegate(request, device, sid, "POST", "/tools")


@router.post("/harness/agent/sessions/{sid}/compact")
async def agent_compact(sid: str, request: Request, body: CompactRequest | None = None, device: Device = Depends(require_device)):
    return await _delegate(request, device, sid, "POST", "/compact")


@router.get("/harness/agent/sessions/{sid}/context")
async def agent_context(sid: str, request: Request, device: Device = Depends(require_device)):
    return await _delegate(request, device, sid, "GET", "/context")


@router.get('/harness/agent/sessions/{sid}/attachments')
async def agent_attachments(sid: str, request: Request, device: Device = Depends(require_device)):
    state = await ready_gate(request)
    binding = state.routing.get(sid, device)
    _policy(state, device, binding, request)
    binding = await state.routing.recover_boot(binding)
    caps = await _bound_attachments(state, binding)
    if caps and caps.get('toolResultImages') is True:
        await _check_image_owner(state, binding, device, request)
    return {'attachments': caps}


@router.post('/harness/agent/sessions/{sid}/documents')
async def agent_upload_documents(sid: str, body: DocumentUploadRequest, request: Request, device: Device = Depends(require_device)):
    state = gate(request)
    binding = state.routing.get(sid, device)
    _policy(state, device, binding, request, require_model=False)
    validate_prompt(body, node_attachments(state.nodes.snapshots.get(binding['node_id'])))
    return await _delegate(request, device, sid, 'POST', '/documents')


@router.get('/harness/agent/sessions/{sid}/documents')
async def agent_documents(sid: str, request: Request, device: Device = Depends(require_device)):
    return await _delegate(request, device, sid, 'GET', '/documents')


@router.get('/harness/agent/sessions/{sid}/documents/{document_id}')
async def agent_document_page(sid: str, document_id: str, request: Request, device: Device = Depends(require_device)):
    return await _delegate(request, device, sid, 'GET', '/documents/'+quote(document_id, safe=''))


@router.delete('/harness/agent/sessions/{sid}/documents/{document_id}')
async def agent_delete_document(sid: str, document_id: str, request: Request, device: Device = Depends(require_device)):
    return await _delegate(request, device, sid, 'DELETE', '/documents/'+quote(document_id, safe=''))


@router.post("/harness/agent/sessions/{sid}/tasks/{task_id}/stop")
async def agent_stop(sid: str, task_id: str, request: Request, device: Device = Depends(require_device)):
    return await _delegate(request, device, sid, "POST", f"/tasks/{quote(task_id, safe='')}/stop")


@router.get("/harness/agent/sessions/{sid}/turns/{turn_id}")
async def agent_turn(sid: str, turn_id: str, request: Request, device: Device = Depends(require_device)):
    state = gate(request)
    binding = state.routing.get(sid, device)
    _policy(state, device, binding, request, require_model=False, require_sdk=False)
    binding = await state.routing.recover_boot(binding)
    response = await state.nodes.request(binding["node_id"], "GET", _path(binding, f"/turns/{quote(turn_id, safe='')}"),
                                         params={"toolResultRecovery": "1"},
                                         expected_boot=binding["boot_id"])
    if response.status_code != 200:
        return _response(response)
    status = response.json()
    status['turnScopedStop'] = {'version': 1, 'supported': turn_stop.supported(state.nodes, binding)}
    callbacks = status.pop("toolCallbacks", None)
    if isinstance(callbacks, dict) and all(callbacks.get(key) == value for key, value in {
        "version": 1, "sessionId": binding["local_id"], "nodeId": binding["node_id"],
        "bootId": binding["boot_id"], "turnId": turn_id, "seq": status.get("seq"),
    }.items()) and status.get("turnId") == turn_id and status.get("done") is False:
        pending = callbacks.get("pendingCallIds")
        if isinstance(pending, list) and all(isinstance(call, str) and call for call in pending):
            status["toolCallbacks"] = dict(callbacks, sessionId=sid)
    return JSONResponse(status, headers={"Cache-Control": "private, no-store"})


@router.get("/harness/agent/sessions/{sid}/turns/{turn_id}/events")
async def agent_events(sid: str, turn_id: str, request: Request, device: Device = Depends(require_device)):
    state = gate(request)
    binding = state.routing.get(sid, device, include_closed=True)
    _policy(state, device, binding, request, require_model=False, require_sdk=False)
    try:
        after, wait = int(request.query_params.get("after", 0)), int(request.query_params.get("wait", 0))
        if after < 0 or wait < 0:
            raise ValueError
    except ValueError:
        raise GateError(422, "invalid_request", "after/wait должны быть неотрицательными числами")
    response, doc = await _read_event_page(state, binding, turn_id, device, after, min(wait, 30000),
                                            retry_window=3, verify_frontier=True)
    if doc and (_protected_history(binding) or any(ev.get('type') == 'subagent_report' for ev in doc['events'])):
        derived = _protected_history(binding) and any(
            ev.get('type') != 'subagent_report' for ev in doc['events'])
        reports = any(ev.get('type') == 'subagent_report' for ev in doc['events'])
        disclose = await _report_access(state, binding, device, request, derived=derived, project=reports)
        if doc.get('turnId') != turn_id:
            raise GateError(502, 'child_report_invalid', 'Отчёт другого хода')
        doc = dict(doc, events=[public_report(binding, turn_id, ev, disclose=disclose)
                                if ev.get('type') == 'subagent_report' else ev for ev in doc['events']])
    return JSONResponse(doc) if doc is not None else _response(response)


@router.get('/harness/agent/sessions/{sid}/turns/{turn_id}/receipt')
async def agent_turn_receipt(sid: str, turn_id: str, request: Request, device: Device = Depends(require_device)):
    state = gate(request)
    binding = state.routing.get(sid, device, include_closed=True)
    _policy(state, device, binding, request, require_model=False, require_sdk=False)
    binding = await state.routing.recover_boot(binding)
    response = await state.nodes.request(binding['node_id'], 'GET',
        _path(binding, f'/turns/{quote(turn_id, safe="")}/receipt'), expected_boot=binding['boot_id'])
    if response.status_code != 200:
        return _response(response)
    terminal = state.routing.translate(binding, response.json())
    if accountable_terminal(terminal):
        state.routing.usage(binding, turn_id, terminal, device)
    if terminal.get('type') in ('result', 'error'):
        state.store._exec('UPDATE router_operations SET finished=1,accounted=1 WHERE session_id=? AND turn_id=?',
                         (binding['id'], turn_id))
    if _protected_history(binding):
        await _report_access(state, binding, device, request, derived=True, project=False)
    return JSONResponse(terminal, headers={'Cache-Control': 'private, no-store'})


async def _check_close(state, sid):
    for pending in state.store._all("SELECT * FROM router_operations WHERE session_id=? AND path LIKE '%/compact' AND finished=0", (sid,)):
        if (await _control_receipt(state, pending))['state'] != 'complete':
            raise GateError(409, 'compact_pending', 'Сжатие ещё выполняется; закрытие сессии требует явной отмены')


@router.delete("/harness/agent/sessions/{sid}")
async def agent_delete(sid: str, request: Request, device: Device = Depends(require_device)):
    state = gate(request)
    binding = state.store._one("SELECT * FROM router_bindings WHERE id=? AND device_id=? AND org=? AND status IN ('ready','closed')", (sid, device.device_id, device.org))
    if not binding:
        raise GateError(404, "not_found", "сессия не найдена")
    if idle_files.requires_withdrawal(state.store, binding):
        _policy(state, device, binding, request, require_model=False, require_sdk=False)
        await _check_close(state, sid)
        raw = await request.body()
        op, _ = state.operations.begin(device, binding, 'DELETE', _path(binding), json.loads(raw) if raw else {},
                                       request.headers.get('idempotency-key'), withdrawal=True)
        async with state.operations.delivery_lock('idle-file:' + sid):
            import httpx
            current = state.store._one('SELECT * FROM router_operations WHERE id=?', (op['id'],))
            if current['state'] == 'complete' and current['status'] >= 400:
                return _operation_response(httpx.Response(current['status'], content=current['response'].encode()), current)
            if not await idle_files.revoke_remote(state.store, state.nodes, binding):
                raise GateError(503, 'command_outcome_unknown', 'Отзыв файловой сессии ожидает подтверждения Router',
                                command_id=op['id'])
            state.store._exec("UPDATE router_bindings SET status='closed' WHERE id=?", (sid,))
            current = state.store._one('SELECT * FROM router_operations WHERE id=?', (op['id'],))
            if current['state'] == 'complete':
                return _operation_response(httpx.Response(current['status'], content=current['response'].encode()), current)
            # Legacy 404 with corroborating closed metadata, or a settled outbox.
            response = httpx.Response(200, json={'ok': True})
            state.operations.complete(op['id'], response)
            return _operation_response(response, op)
    # An upload still awaiting admission must see the withdrawal in its own transaction.
    idle_files.revoke_locally(state.store, binding, required=False)
    if binding["status"] == "closed":
        return JSONResponse({"ok": True})
    response = await _delegate(request, device, sid, "DELETE", "")
    # Positive receipts are projected atomically by Operations.complete.
    # A proxy 404 cannot establish closure.
    if response.status_code == 404:
        for group in state.routing.binding_groups(sid=sid).values():
            await state.routing.sync_group(group)
    return response


@router.get('/harness/agent/sessions/{sid}/sdk-tools')
async def agent_sdk_tools(sid: str, request: Request, device: Device = Depends(require_device)):
    return await _delegate(request, device, sid, 'GET', '/sdk-tools')


@router.get('/harness/agent/sessions/{sid}/reasoning')
async def agent_reasoning(sid: str, request: Request, device: Device = Depends(require_device)):
    state = gate(request)
    binding = state.routing.get(sid, device, include_closed=True)
    _policy(state, device, binding, request, require_model=False, require_sdk=False)
    binding = await state.routing.recover_boot(binding)
    response = await state.nodes.request(binding['node_id'], 'GET', _path(binding, '/reasoning'), expected_boot=binding['boot_id'])
    if response.status_code >= 400:
        return _response(response)
    doc = response.json()
    from .reasoning import confirm
    try:
        confirm(json.loads(binding.get('reasoning_snapshot') or '{}'), doc)
    except ValueError as failed:
        raise GateError(502, 'reasoning_confirmation_missing', str(failed)) from failed
    return JSONResponse(doc, headers={'Cache-Control':'private, no-store'})


@router.get('/harness/agent/sessions/{sid}/media')
async def agent_media(sid: str, request: Request, device: Device = Depends(require_device)):
    response = await _delegate(request, device, sid, 'GET', '/media')
    response.headers['Cache-Control'] = 'private, no-store'
    return response


@router.get('/harness/agent/sessions/{sid}/media/{artifact_id}')
async def agent_media_read(sid: str, artifact_id: str, request: Request, device: Device = Depends(require_device)):
    import re
    if not re.fullmatch(r'[a-f0-9]{64}', artifact_id):
        raise GateError(404, 'not_found', 'изображение не найдено')
    response = await _delegate(request, device, sid, 'GET', '/media/' + artifact_id)
    response.headers['Cache-Control'] = 'private, no-store'
    return response

@router.post('/harness/agent/sessions/{sid}/files')
async def agent_upload_files(sid: str, request: Request, device: Device = Depends(require_device)):
    key = request.headers.get('idempotency-key')
    if not key:
        return await _delegate(request, device, sid, 'POST', '/files')
    state = gate(request)
    async with state.operations.delivery_lock('idle-file:' + sid):
        binding = state.routing.get(sid, device, include_closed=True)
        _policy(state, device, binding, request, require_model=False)
        if _protected_history(binding):
            check_grant(binding, device, org_of(state, device))
        if request.query_params:
            row = state.store._one('SELECT idle_file_scope FROM router_operations WHERE id=? AND session_id=?',
                                   (state.operations.key(device, key), sid))
            if row and row['idle_file_scope']:
                raise GateError(409, 'idempotency_conflict', 'Параметры исходной файловой операции изменены')
            return await _delegate(request, device, sid, 'POST', '/files')
        raw = await request.body()
        body = json.loads(raw) if raw else {}
        existing = state.store._one('SELECT id FROM router_operations WHERE id=? AND session_id=?',
                                    (state.operations.key(device, key), sid))
        scope = None
        if not existing:
            if binding['status'] != 'ready' or binding['idle_file_revoke']:
                raise GateError(404, 'not_found', 'Активная файловая сессия не найдена')
            binding = await state.routing.recover_boot(binding)
            scope = await idle_files.admission_scope(state, binding, body)
        op, fresh = state.operations.begin(device, binding, 'POST', _path(binding, '/files'), body, key,
                                          keyed_file=True, file_scope=scope)
        if binding['status'] != 'ready' and op['state'] != 'complete' and not idle_files.authorized(state.store, binding, op):
            raise _tool_result_pending(op)
        response = await _deliver_operation(state, binding, op, fresh, raw, request.query_params, file_upload=True)
        return await _public_operation(state, binding, op, response)


def _adaptive_offer(binding):
    offer = json.loads(binding.get('response') or '{}').get('adaptiveFiles')
    if isinstance(offer, dict) and offer.get('version') == 1 and offer.get('branchId') and offer.get('bootId'):
        return offer
    return None


def _adaptive_binding(request, device, sid, *, receipt=False):
    state = gate(request)
    binding = state.routing.get(sid, device, include_closed=receipt)
    _policy(state, device, binding, request, require_model=not receipt, require_sdk=not receipt)
    if not receipt and not org_of(state, device).sdk_tools.files:
        raise GateError(403, 'policy_denied', 'Организация отключила доступ к оригиналам')
    if not _adaptive_offer(binding):
        raise GateError(409, 'adaptive_files_not_negotiated', 'Сессия не согласовала адаптивные файлы')
    return state, binding


@router.get('/harness/agent/sessions/{sid}/files/adaptive')
async def agent_adaptive_capability(sid: str, request: Request, device: Device = Depends(require_device)):
    state, binding = _adaptive_binding(request, device, sid)
    if not state.routing.adaptive_transport(binding['node_id']):
        raise GateError(409, 'adaptive_files_not_negotiated', 'Connector не подтвердил адаптивные файлы')
    binding = await state.routing.recover_boot(binding)
    response = await state.nodes.request(binding['node_id'], 'GET', _path(binding, '/files/adaptive'),
                                         expected_boot=binding['boot_id'])
    if response.status_code != 200:
        return _response(response)
    try:
        capability = response.json()['adaptiveFiles']
        expected = dict(_adaptive_offer(binding), bootId=binding['boot_id'])
        if capability != expected:
            raise ValueError('capability mismatch')
    except (ValueError, KeyError, TypeError) as failed:
        raise GateError(502, 'adaptive_files_ack_invalid', 'Router не подтвердил capability') from failed
    return JSONResponse({'adaptiveFiles': capability}, headers={'Cache-Control': 'private, no-store'})


@router.get('/harness/agent/sessions/{sid}/files/adaptive/{request_id}')
async def agent_adaptive_receipt(sid: str, request_id: uuid.UUID, request: Request, device: Device = Depends(require_device)):
    state, binding = _adaptive_binding(request, device, sid, receipt=True)
    response = await state.nodes.request(binding['node_id'], 'GET', _path(binding, '/files/adaptive/' + str(request_id)))
    result = _response(response)
    result.headers['Cache-Control'] = 'private, no-store'
    return result


@router.post('/harness/agent/sessions/{sid}/files/adaptive/{request_id}')
async def agent_adaptive_reply(sid: str, request_id: uuid.UUID, request: Request, device: Device = Depends(require_device)):
    state, binding = _adaptive_binding(request, device, sid)
    if request.headers.get('idempotency-key') != str(request_id):
        raise GateError(422, 'adaptive_file_idempotency_key_required', 'Ожидается исходный requestId')
    raw = await request.body()
    # Recheck policy and owner after the body read, before forwarding to the original boot.
    state, binding = _adaptive_binding(request, device, sid)
    response = await state.nodes.request(binding['node_id'], 'POST', _path(binding, '/files/adaptive/' + str(request_id)),
        expected_boot=binding['boot_id'], request_id=str(request_id), content=raw)
    return _response(response)

@router.get('/harness/agent/sessions/{sid}/files')
async def agent_list_files(sid: str, request: Request, device: Device = Depends(require_device)):
    state = gate(request)
    source = state.routing.get(sid, device)
    try:
        return await _delegate(request, device, sid, 'GET', '/files')
    except FileReadRestarted as interrupted:
        current = state.routing.get(sid, device)
        if any(current[k] != source[k] for k in ('node_id', 'local_id', 'sdk_id', 'sdk_alias')):
            raise GateError(409, 'router_identity_mismatch', 'Исходная файловая сессия изменилась')
        # One recovery of this read only. The renewed boot must prove the
        # precise physical session and native SDK through recover_boot first.
        return await _delegate(request, device, sid, 'GET', '/files', prior_file_owner=interrupted.owner)

@router.delete('/harness/agent/sessions/{sid}/files/{file_id}')
async def agent_delete_file(sid: str, file_id: str, request: Request, device: Device = Depends(require_device)):
    return await _delegate(request, device, sid, 'DELETE', '/files/'+quote(file_id, safe=''))
