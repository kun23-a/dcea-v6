"""
自愈错误处理器
==============
DCEA v6.0 核心自愈链路——当任何策略失败时，此节点负责：
  1. 记录错误
  2. 判断是否可重试当前策略
  3. 决定降级路径：C → B → A → 最终失败

降级链设计：
  Strategy C（外部开源）失败
    → Strategy B（本地标准库 + 精细工程化）
      → Strategy A（纯 LLM 推理）
        → 最终失败报告
"""

from __future__ import annotations

from typing import Any
from langchain_core.messages import AIMessage

from state import DCEAState

# 降级映射表
FALLBACK_MAP: dict[str, str | None] = {
    "C": "B",   # C 失败 → 降级到 B
    "B": "A",   # B 失败 → 降级到 A
    "A": None,  # A 失败 → 无可降级，报告最终失败
}


def error_handler_node(state: DCEAState) -> dict[str, Any]:
    """
    自愈节点：评估失败状态，决定重试或降级。

    逻辑：
    1. 检查当前策略的 retry_count，如果未达上限则重试当前策略
    2. 如果已达上限，根据降级链切换到下一策略
    3. 如果无可降级（A 也失败了），标记最终失败

    参数:
        state:  DCEAState

    返回:
        部分 State 更新字典
    """
    current_strategy: str = state.get("strategy", "C")
    retry_count: int = state.get("retry_count", 0)
    max_retries: int = state.get("max_retries", 2)
    error_history: list[str] = list(state.get("error_history", []))
    fallback_stack: list[str] = list(state.get("fallback_stack", []))

    # 从 final_output 中提取错误信息
    final_output = state.get("final_output")
    last_error = ""
    if final_output and final_output.get("status") == "failure":
        last_error = final_output.get("content", "未知错误")

    # ── 重试逻辑 ──────────────────────────────────────────
    if retry_count < max_retries:
        new_count = retry_count + 1
        return {
            "retry_count": new_count,
            "error_history": error_history
            + [f"[{current_strategy}:重试{new_count}/{max_retries}] {last_error}"],
            "messages": state.get("messages", [])
            + [
                AIMessage(
                    content=(
                        f"⚠️ [自愈] 策略 {current_strategy} 第 {new_count}/{max_retries} 次重试"
                    )
                )
            ],
            # 不清除 final_output——让策略节点覆盖
        }

    # ── 降级逻辑 ──────────────────────────────────────────
    next_strategy = FALLBACK_MAP.get(current_strategy)

    if next_strategy is None:
        # 所有策略均已失败——给出最终失败报告
        return {
            "retry_count": 0,
            "strategy": "A",  # 保持不变
            "fallback_stack": fallback_stack + [current_strategy],
            "error_history": error_history
            + [f"所有策略（{' → '.join(fallback_stack + [current_strategy])}）均已失败"],
            "final_output": {
                "status": "failure",
                "strategy": current_strategy,
                "content": (
                    f"DCEA 自愈链路已耗尽。"
                    f"尝试过的策略: {' → '.join(fallback_stack + [current_strategy])}\n"
                    f"最后错误: {last_error}"
                ),
                "metadata": {
                    "attempted_strategies": fallback_stack + [current_strategy],
                    "total_errors": len(error_history) + 1,
                },
            },
            "messages": state.get("messages", [])
            + [
                AIMessage(
                    content="❌ [自愈] 所有策略均已失败，无法完成此任务。"
                )
            ],
        }

    # 切换到降级策略
    strategy_names = {"C": "GitHub 开源组件", "B": "本地标准库工程", "A": "纯 LLM 推理"}
    old_name = strategy_names.get(current_strategy, current_strategy)
    new_name = strategy_names.get(next_strategy, next_strategy)

    return {
        "strategy": next_strategy,
        "retry_count": 0,
        "chosen_repo": None,        # 清除 C 的缓存
        "bridge_code": None,
        "install_approved": False,
        "fallback_stack": fallback_stack + [current_strategy],
        "error_history": error_history
        + [f"[降级: {current_strategy}→{next_strategy}] {last_error}"],
        "final_output": None,        # 清除失败结果，让新策略写入
        "messages": state.get("messages", [])
        + [
            AIMessage(
                content=(
                    f"🔄 [自愈降级] {old_name}（策略 {current_strategy}）失败，"
                    f"自动切换到 {new_name}（策略 {next_strategy}）"
                )
            )
        ],
    }
