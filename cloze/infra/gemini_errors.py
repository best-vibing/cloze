"""Gemini SDK 오류를 본문 노출 없이 공통 오류로 분류한다."""

import re
from typing import Any, NoReturn

from google.genai import errors

from cloze.core.errors import (
    LLMInvalidResponse,
    LLMPermanentError,
    LLMQuotaExhausted,
    LLMTransientError,
)

_RETRY_DELAY = re.compile(r"(\d{1,6}(?:\.\d{1,9})?)s")


class RateLimited(LLMTransientError):
    """분당 한도이거나 어느 한도인지 모르는 429. 재시도 판단에만 쓰고 밖으로 내보내지 않는다.

    대기 시간과 한도 종류를 예외 속성으로 들고 다닌다. 재시도 루프는 이미 분류된 예외만
    받으므로, 원본 APIError를 다시 읽지 않고 같은 자리에서 판단할 수 있다.
    """

    def __init__(self, retry_after_s: float | None, per_minute: bool) -> None:
        super().__init__("Gemini request rate limit exceeded")
        self.retry_after_s = retry_after_s
        self.per_minute = per_minute


class QuotaExhausted(LLMQuotaExhausted):
    """플래그 만료를 정하려고 한도 소진의 근거를 들고 다닌다. 밖에서는 LLMQuotaExhausted다.

    confirmed_daily=True는 응답이 하루 한도(PerDay)라고 밝힌 429,
    False는 어느 한도인지 모르는 429가 대기 상한까지 계속된 경우다.
    """

    def __init__(self, message: str, *, confirmed_daily: bool) -> None:
        super().__init__(message)
        self.confirmed_daily = confirmed_daily


def _error_details(error: errors.APIError) -> list[dict[str, Any]]:
    """SDK가 보관한 응답 JSON에서 google.rpc 상세 목록만 꺼낸다. 모양이 다르면 빈 목록."""
    body = error.details.get("error") if isinstance(error.details, dict) else None
    items = body.get("details") if isinstance(body, dict) else None
    return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []


def _detail_type(item: dict[str, Any]) -> str:
    kind = item.get("@type")
    return kind.rsplit("/", 1)[-1] if isinstance(kind, str) else ""


def _retry_after(details: list[dict[str, Any]]) -> float | None:
    """google.rpc.RetryInfo의 retryDelay("59s" 형식)를 초로 바꾼다. 없거나 이상하면 None."""
    for item in details:
        delay = item.get("retryDelay")
        if _detail_type(item) == "google.rpc.RetryInfo" and isinstance(delay, str):
            match = _RETRY_DELAY.fullmatch(delay)
            if match:
                return float(match.group(1))
    return None


def _quota_ids(details: list[dict[str, Any]]) -> list[str]:
    """google.rpc.QuotaFailure의 quotaId 목록. 예: GenerateRequestsPerMinutePerProjectPerModel."""
    ids: list[str] = []
    for item in details:
        violations = item.get("violations")
        if _detail_type(item) == "google.rpc.QuotaFailure" and isinstance(violations, list):
            ids += [v["quotaId"] for v in violations if isinstance(v, dict) and "quotaId" in v]
    return [quota for quota in ids if isinstance(quota, str)]


def _classify_rate_limit(error: errors.APIError) -> Exception:
    """429를 하루 한도, 분당 한도, 구분할 수 없음으로 나눈다. 본문은 메시지에 넣지 않는다."""
    details = _error_details(error)
    quota_ids = _quota_ids(details)
    if any("PerDay" in quota for quota in quota_ids):
        return QuotaExhausted("Gemini daily request quota exhausted", confirmed_daily=True)
    per_minute = any("PerMinute" in quota for quota in quota_ids)
    return RateLimited(_retry_after(details), per_minute)


def classify_api_error(error: errors.APIError) -> Exception:
    """외부 오류 본문을 노출하지 않고 상태 코드와 429의 한도 종류만 분류한다."""
    if error.code == 429:
        return _classify_rate_limit(error)
    if error.code == 408 or 500 <= error.code < 600:
        return LLMTransientError("Gemini service temporarily unavailable")
    return LLMPermanentError("Gemini authentication, model or request configuration failed")


def rate_limit_exhausted(failure: RateLimited, attempts: int) -> Exception:
    """기다릴 수 있는 만큼 기다린 뒤의 429. 분당 한도라고 밝힌 것만 일시적 오류로 남긴다."""
    if failure.per_minute:
        return LLMTransientError(f"Gemini rate limit persisted after {attempts} attempts")
    return QuotaExhausted("Gemini request quota appears exhausted", confirmed_daily=False)


def raise_detached(error: Exception) -> NoReturn:
    """처리기 밖에서 원본 예외 체인·traceback을 분리해 공개 오류만 올린다."""
    try:
        raise error.with_traceback(None) from None
    except (LLMInvalidResponse, LLMTransientError, LLMPermanentError):
        # 호출자가 다른 예외를 처리 중이면 raise가 context를 다시 붙이므로 직후 제거한다.
        error.__context__ = None
        error.__cause__ = None
        raise
