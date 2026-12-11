"""Schema-validated diet tools for the existing stateless MCP listener."""
from __future__ import annotations

import asyncio
from datetime import datetime
from functools import lru_cache
import json
import re
import time

from jsonschema import Draft202012Validator, FormatChecker
from mcp import types
from mcp.server import MCPServer

from diet_assets import CATALOG
from diet_config import DietConfig
from diet_exchange import call_exchange
from diet_records import DietError
from diet_stats import call_stats

FORMATS = FormatChecker()


@FORMATS.checks("date-time", raises=(ValueError, OverflowError))
def _instant(value):
    if not isinstance(value, str):
        return True
    if not re.fullmatch(r"\d{4}-\d\d-\d\d[Tt]\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)", value):
        return False
    return datetime.fromisoformat(value).tzinfo is not None


def _dependencies(schema):
    if isinstance(schema, list):
        for item in schema:
            yield from _dependencies(item)
    if isinstance(schema, dict):
        if "$ref" in schema:
            yield schema["$ref"].rsplit("/", 1)[1]
        for item in schema.values():
            yield from _dependencies(item)


@lru_cache(maxsize=64)
def schema_for(name, direction):
    base = CATALOG["tools"][name][direction]
    definitions = {}
    pending = list(_dependencies(base))
    while pending:
        key = pending.pop()
        if key not in definitions:
            definitions[key] = CATALOG["$defs"][key]
            pending.extend(_dependencies(definitions[key]))
    return {"type": "object", **base, **({"$defs": definitions} if definitions else {})}


@lru_cache(maxsize=64)
def _validator(name, direction):
    return Draft202012Validator(schema_for(name, direction), format_checker=FORMATS)


def _json(value):
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def validate_args(name, args):
    try:
        size = len(_json(args).encode("utf-8"))
    except (ValueError, UnicodeError, TypeError, RecursionError):
        raise DietError("VALIDATION") from None
    if size > 1024 * 1024:
        raise DietError("LIMIT")
    error = next(_validator(name, "inputSchema").iter_errors(args), None)
    if error is not None:
        field = next((part for part in reversed(error.absolute_path) if isinstance(part, str)), None)
        raise DietError("VALIDATION", field)


@lru_cache(maxsize=1)
def _exchange_validator():
    return Draft202012Validator({"$defs": CATALOG["$defs"], "$ref": "#/$defs/exchange"},
                                format_checker=FORMATS)


def valid_exchange_row(entry):
    return _exchange_validator().is_valid(entry)


DESCRIPTIONS = {
    "get_profile":"현재 소유자의 프로필과 식단 관리 지침을 조회합니다.",
    "update_profile":"현재 리비전으로 프로필 전체를 저장합니다. 최초 리비전은 0입니다.",
    "get_goals":"기준일 적용 목표와 적용일별 이력을 조회합니다.",
    "update_goals":"변경 사유와 새 적용일을 가진 목표를 추가합니다.",
    "save_meal":"실제로 먹은 음식·섭취량·음주·추정 근거를 한 식사로 저장합니다. 재전송 시 같은 출처 키를 사용하세요.",
    "get_meals":"한국 날짜 범위의 실제 식사를 조회합니다.",
    "update_meal":"기존 ID와 리비전으로 같은 식사 전체를 정정합니다.",
    "save_body_measurement":"출처 기기와 측정 조건을 포함한 체성분 기록을 저장합니다.",
    "get_body_measurements":"지정 기간의 체성분 측정을 기기별로 조회합니다.",
    "update_body_measurement":"기존 측정의 ID와 리비전으로 측정값을 정정합니다.",
    "save_exercise":"운동 세션 하나를 저장합니다.",
    "get_exercises":"지정 기간의 운동 세션을 조회합니다.",
    "upsert_daily_activity":"하루 걸음·활동 및 총소비량을 날짜별로 한 번 집계합니다.",
    "get_daily_activity":"한국 날짜별 활동 집계를 조회합니다.",
    "save_sleep":"수면 구간과 확인된 실제 수면 시간을 저장합니다.",
    "get_sleep":"기상일 기준 수면 기록을 조회합니다.",
    "save_health_note":"직접 보고와 문서화된 진단을 구분하여 건강 메모를 저장합니다.",
    "get_health_notes":"지정 기간의 건강 메모를 조회합니다.",
    "save_weekly_menu":"실제 섭취와 분리된 구내식당 예정 식단표를 저장합니다.",
    "get_weekly_menu":"지정 기간에 적용되는 예정 식단을 조회합니다.",
    "get_daily_summary":"일별 영양, 목표, 음주, 운동, 수면 및 결측을 집계합니다.",
    "get_weekly_summary":"월요일 시작 한 주의 일별 집계·표본수·평균을 조회합니다.",
    "get_monthly_summary":"역월 기준으로 일별 집계·표본수·평균을 조회합니다.",
    "get_weight_trend":"기기별 최근 7일 평균과 직전 7일 변화를 조회합니다.",
    "get_energy_balance":"확인된 총섭취와 일 총소비로 일별·누적 수지를 조회합니다.",
    "get_context":"새 대화에서 프로필, 목표, 최근 식단·활동, 체중 추세, 운동 제한과 누락을 복원합니다.",
    "export_records":"소유자의 현재 기록을 버전이 있는 JSON으로 내보냅니다.",
    "import_records":"이전할 JSON을 먼저 dry_run으로 검사합니다. 실제 반영에는 검토한 배치에 대한 소유자의 별도 승인이 필요합니다.",
}
SUMMARY = {"get_weekly_summary", "get_monthly_summary", "get_daily_summary", "get_context",
           "get_energy_balance", "get_weight_trend"}
MESSAGES = {
    "UNAUTHENTICATED":"검증된 개인 로그인이 필요합니다.", "FORBIDDEN":"이 기록에 접근할 권한이 없습니다.",
    "UNAVAILABLE":"개인 기록 저장소를 사용할 수 없습니다.", "VALIDATION":"입력 형식과 필드 값을 확인하세요.",
    "NOT_FOUND":"기록을 찾을 수 없습니다.", "CONFLICT":"최신 기록을 조회하고 정정 내용을 확인하세요.",
    "LIMIT":"조회 기간 또는 요청 크기를 줄이세요.", "STALE_PREVIEW":"미리보기를 다시 실행하세요.",
    "APPROVAL_REQUIRED":"소유자의 명시적 승인이 필요합니다.", "INVALID_CURSOR":"첫 페이지부터 다시 조회하세요.",
}


def _property_names(schema):
    if isinstance(schema, dict):
        yield from schema.get("properties", {})
        for child in schema.values():
            yield from _property_names(child)
    elif isinstance(schema, list):
        for child in schema:
            yield from _property_names(child)


SAFE_FIELDS = frozenset(_property_names(CATALOG))


def _error(code, field=None):
    if code not in MESSAGES:
        code = "UNAVAILABLE"
    error = {"code": code, "message": MESSAGES[code]}
    if field in SAFE_FIELDS:
        error["field"] = field
    return {"success": False, "error": error}


class DietMCPServer(MCPServer):
    """The ordinary MCPServer handles all previously registered tools."""

    def __init__(self, *args, diet_config: DietConfig, **kwargs):
        super().__init__(*args, **kwargs)
        self.diet_config = diet_config

    def streamable_http_app(self, **kwargs):
        from diet_transport import PrivateEnvelopeErrors
        app = super().streamable_http_app(**kwargs)
        app.add_middleware(PrivateEnvelopeErrors)
        return app

    async def list_tools(self):
        items = await super().list_tools()
        for name in CATALOG["tools"]:
            short = name.removeprefix("diet_")
            readonly = short.startswith("get_") or short == "export_records"
            items.append(types.Tool(name=name, description=DESCRIPTIONS[short],
                                    input_schema=schema_for(name, "inputSchema"),
                                    output_schema=schema_for(name, "outputSchema"),
                                    annotations=types.ToolAnnotations(read_only_hint=readonly,
                                        destructive_hint=not readonly, idempotent_hint=True,
                                        open_world_hint=False)))
        return items

    def _dispatch(self, name, arguments, request):
        self.diet_config.verify(request)
        validate_args(name, arguments)
        store = self.diet_config.store()
        short = name.removeprefix("diet_")
        if short in SUMMARY:
            data = call_stats(store, name, arguments)
        elif short in ("export_records", "import_records"):
            data = call_exchange(store, name, arguments)
        else:
            data = store.call(name, arguments)
        result = {"success": True, "data": data}
        if not _validator(name, "outputSchema").is_valid(result):
            raise DietError("UNAVAILABLE")
        return result

    async def call_tool(self, name, arguments, context=None):
        if name not in CATALOG["tools"]:
            return await super().call_tool(name, arguments, context)
        started = time.monotonic()
        try:
            request = context.request_context.request if context is not None else None
            result = await asyncio.to_thread(self._dispatch, name, arguments, request)
        except DietError as exc:
            result = _error(exc.code, exc.field)
        except Exception:
            # Neither validation errors nor storage exceptions may enter SDK error logs.
            result = _error("UNAVAILABLE")
        wire = types.CallToolResult(content=[types.TextContent(type="text", text=_json(result))],
                                    structured_content=result, is_error=not result["success"])
        if name == "diet_get_context" and len(wire.model_dump_json(by_alias=True).encode()) > 256 * 1024:
            result = _error("LIMIT")
            wire = types.CallToolResult(content=[types.TextContent(type="text", text=_json(result))],
                                        structured_content=result, is_error=True)
        try:
            from operations_store import record
            record("tool", name, "success" if result["success"] else "error",
                   round((time.monotonic() - started) * 1000))
        except Exception:
            pass
        return wire
