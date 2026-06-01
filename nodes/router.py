"""
路由节点
========
职责：根据 state["strategy"] 分流到 A / B / C 三条策略线。

规则：
  - "A": strategy_a — 纯 LLM 代码生成（本地标准库）
  - "B": strategy_b — 本地标准库 + 精细工程化
  - "C": strategy_c_search — GitHub 搜索 + 开源组件组装
"""

from __future__ import annotations

from state import DCEAState


def router_node(state: DCEAState) -> DCEAState:
    """
    路由节点——透传 state，不做修改。

    实际的策略分流由 main.py 中的 conditional_edges 完成。
    此节点仅用于日志记录和预处理（如需要）。
    """
    strategy = state.get("strategy", "C")

    # 记录当前路由决策
    messages = state.get("messages", [])
    from langchain_core.messages import AIMessage
    messages.append(
        AIMessage(content=f"[DCEA Router] 策略路由: {strategy}")
    )

    return {**state, "messages": messages}
