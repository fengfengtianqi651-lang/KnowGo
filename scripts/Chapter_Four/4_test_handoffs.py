"""
第 04 章冒烟测试：Middleware 驱动的 8 步 Handoffs 流程

用法：
    uv run python scripts/test_ch04_handoffs.py

看点：
- 每一轮都打印 current_step
- 看它从 requirement_collection 一路推到 report_generation
- 观察每一步的 tools 数量（Middleware 只暴露 1-2 个）
"""
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Windows 事件循环兼容（见第 02 章 6.1）
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
import sys
import asyncio
import selectors
import uuid

if sys.platform == "win32":
    selector = selectors.SelectSelector()
    loop = asyncio.SelectorEventLoop(selector)
    asyncio.set_event_loop(loop)
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

from langchain_core.messages import HumanMessage, AIMessage, ToolMessage

from app.core.checkpointer import checkpointer_lifespan
from app.core.store import store_lifespan
from app.agents.handoffs.travel_agent import create_travel_agent

THREAD_ID = f"ch04_handoffs_thread_{uuid.uuid4().hex[:8]}"
USER_ID = f"ch04_handoffs_user_{uuid.uuid4().hex[:8]}"

# 每一步对应的用户发言：同一步可以有多条（先描述，再确认）
# 模型可能在一轮里连跳多步，所以不能按固定顺序逐条发送，
# 下一句要根据真实的 current_step 来选。
STEP_USER_TURNS = {
    "requirement_collection": [
        "我想在 10 月 1 日从北京出发，去武汉玩 4 天，两个人，预算大约每人 5000 元，喜欢文化探索和美食。",
        "确认，就按这个来。",
    ],
    "destination_recommendation": ["确认，选武汉。"],
    "transport_planning": ["选高铁吧。"],
    "accommodation_planning": ["选经济酒店。"],
    "food_planning": ["特色美食和本地小吃都要。"],
    "itinerary_generation": ["帮我把每天安排排出来。"],
    "budget_summarization": ["汇总下预算吧。"],
    "report_generation": ["给我一份完整的旅行报告。"],
}

# 防止模型一直不调工具导致死循环
MAX_TURNS = 15

def _short(text: str, n: int = 200) -> str:
    if len(text) <= n:
        return text
    return text[:n] + "..."

async def main():
    print("╔" + "═" * 58 + "╗")
    print("║" + " 第 04 章 · Middleware 驱动 8 步流程冒烟".center(58) + "║")
    print("╚" + "═" * 58 + "╝")

    async with checkpointer_lifespan():
        async with store_lifespan():
            agent = await create_travel_agent()

            config = {
                "configurable": {
                    "thread_id": THREAD_ID,
                    "user_id": USER_ID,
                }
            }

            print("\n开始对话，每一轮打印 current_step 变化...")

            step = "requirement_collection"
            used = {name: 0 for name in STEP_USER_TURNS}
            prev_step = None

            for i in range(1, MAX_TURNS + 1):
                texts = STEP_USER_TURNS[step]
                user_text = texts[min(used[step], len(texts) - 1)]
                used[step] += 1

                print("\n" + "─" * 60)
                print(f"[第 {i} 轮 · {step}]")
                print(f"  用户: {user_text}")

                # 只推新消息；current_step 显式带上，避免首轮读出来是 None
                input_state = {
                    "messages": [HumanMessage(content=user_text)],
                    "current_step": step,
                    "user_id": USER_ID,
                }

                try:
                    # 工具执行完就暂停，避免模型在同一轮里连跳多步
                    result = await agent.ainvoke(
                        input_state,
                        config=config,
                        interrupt_after=["tools"],
                    )
                except Exception as e:
                    print(f"  ❌ 本轮出错: {type(e).__name__}: {e}")
                    break

                # 从 result 里挑 AI 最后一条可读回复
                last_msg = result["messages"][-1]
                if isinstance(last_msg, AIMessage):
                    text = last_msg.content if isinstance(last_msg.content, str) else str(last_msg.content)
                    print(f"  Agent: {_short(text)}")
                    if last_msg.tool_calls:
                        for tc in last_msg.tool_calls:
                            print(f"    🔧 {tc['name']}({list(tc['args'].keys())})")
                elif isinstance(last_msg, ToolMessage):
                    print(f"  🛠️  {str(last_msg.content)[:200]}")

                # 打印 current_step 变化，并据此决定下一轮该说什么
                cur_step = result.get("current_step") or step
                if cur_step != prev_step:
                    arrow = f"{prev_step or '(未开始)'} → {cur_step}"
                    print(f"  📌 步骤推进: {arrow}")
                else:
                    print(f"  📌 步骤保持: {cur_step}")
                prev_step = cur_step
                step = cur_step

                # 报告步骤没有工具，模型吐出文字就说明流程结束
                if step == "report_generation" and isinstance(last_msg, AIMessage) and not last_msg.tool_calls:
                    break
            else:
                print(f"\n  ⚠️ 达到最大轮数 {MAX_TURNS}，流程仍未结束")

            # 结束后再拉一次 State 看总览
            print("\n" + "=" * 60)
            print(" 最终 State 概览")
            print("=" * 60)
            state = await agent.aget_state(config)
            values = state.values
            for k in [
                "current_step", "user_requirement", "selected_destination",
                "selected_transport", "selected_accommodation_types",
                "selected_food_types", "itinerary", "budget",
            ]:
                v = values.get(k)
                if v is None:
                    print(f"  {k}: (未填)")
                else:
                    s = str(v)
                    if len(s) > 200:
                        s = s[:200] + "..."
                    print(f"  {k}: {s}")

            print("\n" + "🎉" * 20)
            print("  第 04 章冒烟完成！")
            print("🎉" * 20 + "\n")

if __name__ == "__main__":
    asyncio.run(main())