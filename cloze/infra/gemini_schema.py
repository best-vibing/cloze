"""Gemini 응답 JSON과 토큰 수를 외부 자원 없이 로컬 스키마로 검증한다."""

import json
from typing import Any, cast

from jsonschema import exceptions, validators
from referencing import Registry, Resource
from referencing.exceptions import Unresolvable
from referencing.jsonschema import DRAFT202012

from cloze.core.errors import LLMInvalidResponse, LLMPermanentError

type JSONObject = dict[str, Any]


def validated_token_count(total: object) -> int:
    """누락값, bool, 음수 및 정수가 아닌 토큰 계산값을 거절한다."""
    if type(total) is not int or total < 0:
        raise LLMInvalidResponse("Gemini token count must be a non-negative integer")
    return total


def validator(schema: JSONObject) -> validators.Draft202012Validator:
    """로컬 스키마를 확인하고 외부 참조를 다운로드하지 않는 검증기를 만든다."""
    try:
        validators.Draft202012Validator.check_schema(schema)
    except exceptions.SchemaError:
        raise LLMPermanentError("Invalid response JSON Schema") from None
    resource = Resource.from_contents(schema, default_specification=DRAFT202012)
    registry: Registry[Any] = Registry().with_resource("", resource)
    _check_references(resource, registry.resolver())
    return validators.Draft202012Validator(schema, registry=registry)


def _check_references(resource: Resource[Any], resolver: Any) -> None:
    """스키마 위치의 참조를 전송 전에 검사하며 외부 자원을 가져오지 않는다."""
    resolver = resolver.in_subresource(resource)
    _check_resource_references(resource, resolver)
    for child in resource.subresources():
        _check_references(child, resolver)


def _check_resource_references(resource: Resource[Any], resolver: Any) -> None:
    """스키마 리소스의 정적 참조와 동적 참조를 사전에 검증한다."""
    for keyword in ("$ref", "$dynamicRef"):
        reference = resource.contents.get(keyword) if isinstance(resource.contents, dict) else None
        if reference is not None:
            try:
                resolver.lookup(reference)
            except Unresolvable:
                raise LLMPermanentError("Unresolvable response schema reference") from None


def _reject_constant(value: str) -> None:
    """표준 JSON에 없는 NaN과 Infinity 상수를 거절한다."""
    raise ValueError("Non-finite JSON number")


def parse_response(raw: str, checker: validators.Draft202012Validator) -> JSONObject:
    """JSON 객체를 파싱하고 로컬 스키마로 검증한다."""
    try:
        result: object = json.loads(raw, parse_constant=_reject_constant)
    except (ValueError, RecursionError):
        raise LLMInvalidResponse("Gemini response is not valid JSON") from None
    if not isinstance(result, dict):
        raise LLMInvalidResponse("Gemini response must be a JSON object")
    try:
        checker.validate(result)
    except (exceptions.ValidationError, Unresolvable):
        raise LLMInvalidResponse("Gemini response does not match its JSON Schema") from None
    return cast(JSONObject, result)
