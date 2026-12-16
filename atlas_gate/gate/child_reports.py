"""Child reports are observations of the original turn, never new Gate commands."""
import json

from .errors import GateError


_STATES = ('accepted', 'offered', 'included', 'reply_accepted', 'replied', 'cancelled',
           'unanswered', 'unknown')
_IDS = ('parentCallId', 'taskId', 'executionId', 'callId', 'uuid', 'reportId')


def _grants(raw):
    head = json.loads(raw)
    return [head, *head.pop('inherited', [])]


def history_grant(*sources):
    """Keep obligations across resume, never capabilities. No recursive ancestry."""
    sources = list(dict.fromkeys(raw for raw in sources if raw))
    if len(sources) < 2:
        return sources[0] if sources else None
    grants = {}
    for raw in sources:
        for grant in _grants(raw):
            grants.setdefault((grant['user'], grant['agent']), set()).update(grant['tools'])
    # A scoped role already requires the same user. A local resume cannot
    # erase the role, nor should it add a second owner-only obligation.
    for user, agent in list(grants):
        if agent is not None:
            grants.pop((user, None), None)
    head, *rest = [dict(user=user, agent=agent, tools=sorted(tools))
                   for (user, agent), tools in grants.items()]
    if rest:
        head['inherited'] = rest
    return json.dumps(head, sort_keys=True)


def check_grant(binding, device, org):
    """Recheck the scoped grant for new inputs and disclosure, never for Stop."""
    raw = binding.get('report_grant')
    if not raw:
        if binding.get('creation_scope'):
            # No record of whether a missing role was local or has since been deleted.
            raise GateError(403, 'policy_denied', 'Нет подтверждения роли исходной сессии отчётов')
        return
    for grant in _grants(raw):
        if grant['user'] != device.user_id:
            raise GateError(403, 'policy_denied', 'Владелец сессии отчётов изменился')
        if grant['agent'] is None:
            continue
        agent = next((a for a in org.agents if a.id == grant['agent']), None)
        if (agent is None or (agent.allowed_routes and binding['route'] not in agent.allowed_routes)
                or ('*' not in agent.tools_allowlist and not set(grant['tools']).issubset(agent.tools_allowlist))):
            raise GateError(403, 'policy_denied', 'Полномочия агента исходной сессии отчётов отозваны')


def public_report(binding, turn, event, *, disclose=False):
    """Project one authenticated wire record without mutating the shared event page."""
    state = event.get('state')
    if (binding.get('child_reports') != 1 or binding.get('interactive_delegation') != 1
            or event.get('type') != 'subagent_report' or event.get('origin') != 'agent'
            or event.get('id') != turn or 'sessionId' in event
            or type(event.get('seq')) is not int or event['seq'] <= 0
            or type(event.get('waitForReply')) is not bool or state not in _STATES
            or any(not isinstance(event.get(k), str) or not event[k].strip() for k in _IDS)
            or event['reportId'] != event['uuid']
            or state == 'accepted' and not isinstance(event.get('content'), str)):
        # No skippable placeholder in the v1 journal. Never silently advance the cursor.
        raise GateError(502, 'child_report_invalid', 'Router не подтвердил событие отчёта исполнителя')
    out = {k: event[k] for k in ('type', 'id', 'seq', 'origin', 'state', 'waitForReply', *_IDS)}
    if disclose:
        for key in ('reason', 'replyCallId', 'bodySha256', 'replySha256'):
            if isinstance(event.get(key), str):
                out[key] = event[key]
        if state == 'accepted':
            out['content'] = event['content']
    return out
