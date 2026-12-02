"""Ошибки гейта в форме `{error: {code, message}}` — только на маршрутах `/harness/*`.

Обработчик исключений приложения гейт не ставит (это правка `main.py` сверх одного блока):
форму держит свой класс маршрута `GateRoute` — он оборачивает обработчик вместе с разрешением
зависимостей, так что `require_device`, валидация тела и `HTTPException` админских зависимостей
роутера (`require_token`, `local_only`) отвечают той же формой. Прежние маршруты `/v1/*` не затронуты.
"""

from __future__ import annotations

from collections.abc import Callable, Coroutine
from typing import Any

from fastapi import Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
# Базовый класс Starlette: FastAPI бросает именно его (например, «error parsing the body»), а
# fastapi.HTTPException — его подкласс; ловить подкласс значит пропустить часть отказов.
from starlette.exceptions import HTTPException

STATUS_CODES = {400: "invalid_request", 401: "unauthorized", 403: "forbidden", 404: "not_found",
                409: "conflict", 413: "payload_too_large", 422: "invalid_request", 502: "agent_backend_error",
                503: "gateway_down"}


class GateError(Exception):
    def __init__(self, status: int, code: str, message: str, **extra: Any) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.extra = extra


class FileReadRestarted(GateError):
    """The pinned Router explicitly rejected the boot on a read-only catalog request."""
    def __init__(self, owner):
        super().__init__(409, 'session_suspended', 'Версия запуска Router изменилась во время чтения')
        self.owner = owner


class GateFreshNodeError(GateError):
    """Internal provenance: Nodes rejected this exact request before client I/O.

    A provider/relay error body or another GateError with the same public code
    cannot establish this fact. Never construct this from an HTTP response.
    """
    def __init__(self, message: str, *, node_id: str, method: str, path: str, reason: str,
                 retryable: bool = False, diagnostics: dict | None = None) -> None:
        super().__init__(503, 'node_unavailable', message, node_id=node_id, **(diagnostics or {}))
        self.node_id, self.method, self.path, self.reason = node_id, method, path, reason
        self.retryable = retryable


def error_body(code: str, message: str, **extra: Any) -> dict[str, Any]:
    return {"error": {"code": code, "message": message, **extra}}


def error_response(status: int, code: str, message: str, headers: dict[str, str] | None = None,
                   **extra: Any) -> JSONResponse:
    return JSONResponse(status_code=status, content=error_body(code, message, **extra), headers=headers)


class GateRoute(APIRoute):
    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        inner = super().get_route_handler()

        async def handler(request: Request) -> Response:
            try:
                from .maintenance import blocks
                if blocks(request):
                    return error_response(503, 'gate_maintenance', 'Gate обновляется; повторите сверку после паузы',
                                          headers={'Retry-After': '1'}, retryable=True)
                return await inner(request)
            except GateError as failed:
                extra = dict(failed.extra)
                if 'correlationId' in extra:
                    extra['operation'] = self.name
                    if 'sid' in request.path_params:
                        extra['sessionId'] = request.path_params['sid']
                    if 'turn_id' in request.path_params:
                        extra['turnId'] = request.path_params['turn_id']
                return error_response(failed.status, failed.code, failed.message, **extra)
            except RequestValidationError as bad:
                first = bad.errors()[0] if bad.errors() else {}
                where = ".".join(str(x) for x in first.get("loc", ()))
                return error_response(422, "invalid_request", f"{where}: {first.get('msg', 'неверный запрос')}")
            except HTTPException as http:
                return error_response(http.status_code, STATUS_CODES.get(http.status_code, "error"),
                                      str(http.detail), headers=http.headers)

        return handler
