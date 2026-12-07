"""Проверка Router receipt: отсутствие/повреждение не доказывает terminal outcome."""
import httpx


def file_upload_path(method, path):
    parts = path.split('/')
    return method == 'POST' and len(parts) == 5 and parts[:3] == ['', 'v1', 'sessions'] and parts[4] == 'files'


def completed_response(saved, request_id, *, require_id=False, operation=None):
    from . import turn_stop
    expected = turn_stop.owner(operation) if operation is not None else None
    require_id = require_id or expected is not None
    if (not isinstance(saved, dict) or saved.get('state') != 'complete'
            or saved.get('requestId', None if require_id else request_id) != request_id
            or type(saved.get('status')) is not int or not 100 <= saved['status'] <= 599
            or 'response' not in saved):
        return None
    if expected is not None and (not turn_stop.matches(saved.get('stopOwner'), expected)
                                 or not turn_stop.definitive(saved['status'], saved['response'], expected)):
        return None
    from .node_channel import result_headers
    try:
        headers = result_headers(saved.get('headers', {}))
    except ValueError:
        return None
    return httpx.Response(saved['status'], json=saved['response'], headers=headers)
