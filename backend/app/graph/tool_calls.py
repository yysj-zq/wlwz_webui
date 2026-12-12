"""Director 和 NPC 共用的工具调用规则。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from typing import Any, Literal
from uuid import uuid4

from langchain_core.messages import AIMessage, ToolCall, ToolMessage
from langchain_core.messages.tool import tool_call
from langchain_core.tools import BaseTool
from langgraph.prebuilt import ToolNode
from langgraph.prebuilt.tool_node import ToolCallRequest
from langgraph.types import Command

from app.runtime.trajectory import make_tool_observation_awrap

NO_TOOL_CALL_FEEDBACK = "上一条消息没有发出工具调用。需要更多信息时请使用查询工具，决策完成后请单独提交。"
_CALL_ERRORS_KEY = "turn_tool_call_errors"
_INVALID_ARGS = "工具参数无法解析为 JSON 对象。请用合法的 JSON 对象重新调用。"


def prepare_turn_tool_calls(message: AIMessage, *, submit_name: str) -> AIMessage:
    """检查整批调用，并为会被拒绝的调用准备可回传的消息记录。"""
    calls: list[tuple[str, dict[str, Any], str | None, str | None]] = [
        (call["name"], call["args"], call["id"], None) for call in message.tool_calls
    ] + [(call.get("name") or "invalid_tool", {}, call.get("id"), _INVALID_ARGS) for call in message.invalid_tool_calls]
    mixed_submit = len(calls) > 1 and any(name == submit_name for name, _, _, _ in calls)
    if not message.invalid_tool_calls and not mixed_submit:
        return message

    batch_error = (
        f"本批调用已取消。{submit_name} 必须单独调用。需要查询时，请先查询，收到结果后再提交。" if mixed_submit else ""
    )
    errors: dict[str, str] = {}
    prepared: list[ToolCall] = []
    used_ids: set[str] = set()
    for name, args, call_id, parse_error in calls:
        if not call_id or call_id in used_ids:
            call_id = f"call_{uuid4().hex}"
        used_ids.add(call_id)
        prepared.append(tool_call(name=name, args=args, id=call_id))
        error = "".join(part for part in (batch_error, parse_error) if part)
        if error:
            errors[call_id] = error

    # 用空参数对象占位并回传同 ID 的错误。原始坏参数不进入下一次模型请求。
    metadata = {**message.additional_kwargs, _CALL_ERRORS_KEY: errors}
    metadata.pop("tool_calls", None)
    return message.model_copy(update={"tool_calls": prepared, "invalid_tool_calls": [], "additional_kwargs": metadata})


def build_turn_tool_node(
    tools: Sequence[BaseTool], *, messages_key: str, actor_type: Literal["director", "npc"]
) -> ToolNode:
    """让 ToolNode 为被预检拒绝的调用返回可记录的错误，其他调用照常执行。"""
    observe = make_tool_observation_awrap(actor_type=actor_type)

    async def guard_and_observe(
        request: ToolCallRequest,
        execute: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command[Any]]],
    ) -> ToolMessage | Command[Any]:
        async def guarded(req: ToolCallRequest) -> ToolMessage | Command[Any]:
            message: AIMessage = req.state[messages_key][-1]
            call_id = req.tool_call["id"]
            errors = message.additional_kwargs.get(_CALL_ERRORS_KEY, {})
            if call_id is not None and call_id in errors:
                return ToolMessage(
                    content=errors[call_id], name=req.tool_call["name"], tool_call_id=call_id, status="error"
                )
            return await execute(req)

        result: ToolMessage | Command[Any] = await observe(request, guarded)
        return result

    return ToolNode(tools, messages_key=messages_key, handle_tool_errors=True, awrap_tool_call=guard_and_observe)
