"""Classify Gemini access failures without exposing provider response text."""

from enum import StrEnum
from typing import Any

import httpx
from google.genai.errors import APIError

try:
    from httpx2 import TransportError as Httpx2TransportError
except ImportError:
    Httpx2TransportError = httpx.TransportError


class GeminiAccessFailure(StrEnum):
    INVALID_KEY = "GEMINI_KEY_INVALID"
    UNREACHABLE = "GEMINI_UNREACHABLE"

    @property
    def message(self) -> str:
        if self is self.INVALID_KEY:
            return "Gemini API キーが無効です。設定でキーを確認してください。"
        return "Gemini に接続できません。ネットワークを確認して再試行してください。"

    def task_error(self) -> dict[str, Any]:
        return {"code": self.value, "message": self.message, "retryable": self is self.UNREACHABLE}


def rejected_gemini_key(status: int, payload: object) -> bool:
    if status == 401:
        return True
    if status not in {400, 403} or not isinstance(payload, dict):
        return False
    error = payload.get("error", payload)
    details = error.get("details") if isinstance(error, dict) else None
    return isinstance(details, list) and any(
        isinstance(info, dict)
        and info.get("@type") == "type.googleapis.com/google.rpc.ErrorInfo"
        and info.get("reason") in ("API_KEY_INVALID", "API_KEY_EXPIRED")
        for info in details
    )


def gemini_task_error(error: Exception) -> dict[str, Any] | None:
    cause: BaseException | None = error
    while cause is not None:
        access_failure = getattr(cause, "access_failure", None)
        if isinstance(access_failure, GeminiAccessFailure):
            return access_failure.task_error()
        if isinstance(cause, APIError) and rejected_gemini_key(cause.code, cause.details):
            return GeminiAccessFailure.INVALID_KEY.task_error()
        if isinstance(cause, (httpx.TransportError, Httpx2TransportError, ConnectionError)):
            return GeminiAccessFailure.UNREACHABLE.task_error()
        cause = cause.__cause__
    return None
