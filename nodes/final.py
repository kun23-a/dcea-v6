"""
最终输出节点
============
所有策略完成后的终点——统一格式化输出结果。
"""

from __future__ import annotations

from typing import Any
from langchain_core.messages import AIMessage

from state import DCEAState, StrategyOutput


def final_node(state: DCEAState) -> dict[str, Any]:
    """
    最终节点：汇总结果并输出。

    参数:
        state:  DCEAState

    返回:
        部分 State 更新字典
    """
    final_output = state.get("final_output")
    strategy = state.get("strategy", "?")

    if final_output and final_output.get("status") == "success":
        summary = (
            f"✅ DCEA v6.0 任务执行成功\n"
            f"策略: {final_output.get('strategy', strategy)}\n"
            f"结果:\n{final_output.get('content', '')}"
        )
        status_icon = "✅"
    else:
        error_history = state.get("error_history", [])
        last_errors = "\n".join(f"  - {e}" for e in error_history[-5:]) if error_history else "无"
        summary = (
            f"❌ DCEA v6.0 任务执行失败\n"
            f"最后策略: {strategy}\n"
            f"错误堆栈:\n{last_errors}"
        )
        status_icon = "❌"

    fallback_stack = state.get("fallback_stack", [])
    if fallback_stack:
        summary += f"\n降级路径: {' → '.join(fallback_stack + [strategy])}"

    return {
        "messages": state.get("messages", []) + [AIMessage(content=summary)],
    }
