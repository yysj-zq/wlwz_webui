"""NPC 节点：单次 LLM 调用，配合 ToolNode 在子图级循环。"""

from __future__ import annotations

from typing import Any

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage
from langchain_core.runnables import RunnableConfig

from app.core import get_logger, resolve_chat_model
from app.graph.prompt_render import render_npc_messages
from app.graph.state import NpcSubgraphState
from app.graph.tool_calls import NO_TOOL_CALL_FEEDBACK, prepare_turn_tool_calls
from app.graph.tools import NPC_TOOLS, submit_response
from app.runtime.trajectory import recorder_from_config
from app.schemas import NPCResponse
from app.services import WorldController

logger = get_logger(__name__)


async def npc_step(state: NpcSubgraphState, config: RunnableConfig) -> dict[str, Any]:
    """单次 NPC LLM 调用。首次渲染 prompt 并调用；后续（tool 循环回来）用已有 messages 续写。

    流程：
    1. 从 config 取 controller，从 state 取 perceiver/context/messages
    2. 检查 entity 是否存在，不存在则直接返回空响应跳过
    3. 加载 entity 信息、mind_view（记忆/情感）、name_lookup（id→名字映射）
    4. 若 messages 为空（首次进入）：render 初始 prompt（system + context messages）
    5. 调用 LLM（bind_tools 注入可用工具的 JSON schema）
    6. 返回增量 messages（首次 = 初始 prompt + ai_msg；后续 = 仅 ai_msg）
    """
    controller: WorldController = config["configurable"]["controller"]
    recorder = recorder_from_config(config)
    perceiver = state["npc_perceiver"]
    context = state["npc_context"]
    messages: list[BaseMessage] = list(state.get("messages") or [])

    # 检查 entity 是否仍存在于世界状态中（可能被剧情删除）
    ws = controller.world_state
    if perceiver.actor_id not in ws.entities:
        return {"npc_responses": [(perceiver.actor_id, NPCResponse())]}

    # 准备 LLM 所需的上下文数据
    entity = ws.entities[perceiver.actor_id]
    mind_view = await controller.load_mind_view(perceiver.actor_id)
    name_lookup = ws.name_lookup()

    # new_msgs 追踪本次调用的增量（reducer 会追加到 state["messages"]）
    new_msgs: list[BaseMessage] = []
    if not messages:
        # 首次进入：渲染 system prompt + timeline context 作为初始 messages
        new_msgs = render_npc_messages(context, entity, mind_view, perceiver.perception_reason, name_lookup)
        messages = new_msgs  # 供下方 LLM 调用使用完整列表
        if recorder is not None:
            recorder.record_llm_input(
                actor_type="npc",
                actor_id=perceiver.actor_id,
                messages=messages,
            )
    elif isinstance(messages[-1], AIMessage) and not messages[-1].tool_calls:
        feedback = HumanMessage(content=NO_TOOL_CALL_FEEDBACK)
        if recorder is not None:
            recorder.record_reject(
                actor_type="npc",
                actor_id=perceiver.actor_id,
                reason=str(feedback.content),
            )
        new_msgs.append(feedback)
        messages.append(feedback)

    # tool_choice 取值与 director 同构，理由见 app/graph/nodes/director.py。
    # 模型来源同 director：configurable["chat_model_factory"]，缺省 get_chat_model。
    llm = resolve_chat_model(config, temperature=0.8, streaming=False).bind_tools(NPC_TOOLS, tool_choice="auto")
    ai_msg = await llm.ainvoke(messages)
    if isinstance(ai_msg, AIMessage):
        ai_msg = prepare_turn_tool_calls(ai_msg, submit_name=submit_response.name)
    else:
        logger.warning("NPC[%s] LLM 返回了非 AIMessage: %s", perceiver.actor_id, type(ai_msg))
    if recorder is not None and isinstance(ai_msg, AIMessage):
        recorder.record_llm_output(
            actor_type="npc",
            actor_id=perceiver.actor_id,
            content=ai_msg.content,
            tool_calls=ai_msg.tool_calls,
        )
    new_msgs.append(ai_msg)
    return {"messages": new_msgs}
