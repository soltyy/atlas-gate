"""Child reports are observations of the original turn, never new Gate commands."""
from .errors import GateError


_STATES = ('accepted', 'offered', 'included', 'reply_accepted', 'replied', 'cancelled',
           'unanswered', 'unknown')
_IDS = ('parentCallId', 'taskId', 'executionId', 'callId', 'uuid', 'reportId')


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
