"""
DCEA v6.0 — Deep Code Execution Agent
======================================
LangGraph 驱动的多策略代码执行 Agent，支持：
  Strategy C — GitHub 搜索开源组件 → 克隆 → 沙箱执行
  Strategy B — 本地标准库 + 精细工程化
  Strategy A — 纯 LLM 推理代码生成

自愈降级链：C → B → A → 最终失败报告

用法:
    python main.py "你的任务描述"

环境变量:
    DEEPSEEK_API_KEY   — DeepSeek API 密钥
    GITHUB_TOKEN        — GitHub Personal Access Token（可选，提升 API 限额）
    DCEA_SANDBOX_MODE   — subprocess（默认）或 e2b
"""

from __future__ import annotations

import os
import sys
import json
from typing import Any, Literal
from dotenv import load_dotenv

from langgraph.graph import StateGraph, START, END
from langgraph.checkpoint.memory import MemorySaver

from state import DCEAState, create_initial_state
from sandbox import DCEASandbox

# 节点导入
from nodes.router import router_node
from nodes.strategy_a import strategy_a_node
from nodes.strategy_b import strategy_b_node
from nodes.strategy_c_search import strategy_c_search_node
from nodes.strategy_c_execute import strategy_c_execute_node
from nodes.error_handler import error_handler_node
from nodes.final import final_node

load_dotenv()


# ─── LLM 工厂 ─────────────────────────────────────────────────

def create_llm(
    model: str = "deepseek-chat",
    temperature: float = 0.1,
    max_tokens: int = 8192,
):
    """
    创建 LLM 实例——当前使用 DeepSeek（OpenAI 兼容 API）。

    可替换为:
      - ChatOpenAI(model="gpt-4o", ...)
      - ChatAnthropic(model="claude-sonnet-4-6", ...)
      - ChatGoogleGenerativeAI(model="gemini-2.5-flash", ...)
    """
    from langchain_openai import ChatOpenAI

    api_key = os.getenv("DEEPSEEK_API_KEY")
    base_url = os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com/v1")

    if not api_key:
        raise RuntimeError(
            "DEEPSEEK_API_KEY 未设置。请在 .env 文件中设置或设置环境变量。\n"
            "获取 Key: https://platform.deepseek.com/api_keys"
        )

    return ChatOpenAI(
        model=model,
        temperature=temperature,
        max_tokens=max_tokens,
        api_key=api_key,
        base_url=base_url,
    )


# ─── 图工厂 ───────────────────────────────────────────────────

def create_dcea_graph(llm: Any):
    """
    构建 DCEA v6.0 LangGraph 状态机。

    拓扑结构:

        START
          │
          ▼
       ┌──────┐
       │router│
       └──┬───┘
          │ (conditional: strategy field)
    ┌─────┼─────┐
    ▼     ▼     ▼
   [A]   [B]  [C_search]
    │     │      │
    │     │      ▼ (deterministic edge)
    │     │  [C_execute]
    │     │      │
    └──┬──┘──────┘
       │ (conditional: status)
    ┌──┴──┐
    ▼     ▼
  [final] [error_handler]
    │        │
    │        │ (conditional: retry / fallback / exhausted)
    │   ┌────┼────┐
    │   ▼    ▼    ▼
    │ [router] [final]  (retry=router, exhausted=final)
    │   (重试)   (失败)
    └───┴──────┴──► END
    """

    # 使用工厂闭包将 llm 注入各节点
    def _router(state: DCEAState) -> dict:
        return router_node(state)

    def _strategy_a(state: DCEAState) -> dict:
        return strategy_a_node(state, llm)

    def _strategy_b(state: DCEAState) -> dict:
        return strategy_b_node(state, llm)

    def _strategy_c_search(state: DCEAState) -> dict:
        return strategy_c_search_node(state, llm)

    def _strategy_c_execute(state: DCEAState) -> dict:
        return strategy_c_execute_node(state, llm)

    def _error_handler(state: DCEAState) -> dict:
        return error_handler_node(state)

    def _final(state: DCEAState) -> dict:
        return final_node(state)

    # ── 构建图 ────────────────────────────────────────────
    workflow = StateGraph(DCEAState)

    # 注册节点
    workflow.add_node("router", _router)
    workflow.add_node("strategy_a", _strategy_a)
    workflow.add_node("strategy_b", _strategy_b)
    workflow.add_node("strategy_c_search", _strategy_c_search)
    workflow.add_node("strategy_c_execute", _strategy_c_execute)
    workflow.add_node("error_handler", _error_handler)
    workflow.add_node("final", _final)

    # ── 边 ────────────────────────────────────────────────
    # START → router
    workflow.add_edge(START, "router")

    # router → 策略分流
    workflow.add_conditional_edges(
        "router",
        lambda s: s.get("strategy", "C"),
        {
            "A": "strategy_a",
            "B": "strategy_b",
            "C": "strategy_c_search",
        },
    )

    # Strategy C 内部：search → execute（确定性，无分支）
    workflow.add_edge("strategy_c_search", "strategy_c_execute")

    # 策略执行完毕后 → 成功/失败分流
    def _strategy_result_router(state: DCEAState) -> Literal["success", "fail"]:
        fo = state.get("final_output")
        if fo and fo.get("status") == "success":
            return "success"
        return "fail"

    for node_name in ["strategy_a", "strategy_b", "strategy_c_execute"]:
        workflow.add_conditional_edges(
            node_name,
            _strategy_result_router,
            {
                "success": "final",
                "fail": "error_handler",
            },
        )

    # 错误处理器 → 重试/降级/最终失败
    def _error_result_router(state: DCEAState) -> Literal["retry", "fallback", "exhausted"]:
        """
        自愈路由决策：
          - 如果有 final_output（失败标记）且当前策略无降级 → exhausted
          - 如果 retry_count < max_retries → retry
          - 如果策略变了 → fallback（通过 router 重新分流）
        """
        fo = state.get("final_output")
        if fo and fo.get("status") == "failure":
            metadata = fo.get("metadata", {})
            if metadata.get("total_errors"):
                # 自愈链路耗尽
                return "exhausted"

        # 检查是否已降级切换了策略
        retry_count = state.get("retry_count", 0)
        max_retries = state.get("max_retries", 2)

        if retry_count < max_retries:
            return "retry"

        return "fallback"

    workflow.add_conditional_edges(
        "error_handler",
        _error_result_router,
        {
            "retry": "router",     # 重新路由到相同策略（重试）
            "fallback": "router",   # 通过 router 分流到降级策略
            "exhausted": "final",   # 无可降级 → 最终失败报告
        },
    )

    # final → END
    workflow.add_edge("final", END)

    # ── 编译 ──────────────────────────────────────────────
    # MemorySaver 用于 HITL (Human-in-the-Loop) 中断
    checkpointer = MemorySaver()
    compiled_graph = workflow.compile(checkpointer=checkpointer)

    return compiled_graph


# ─── CLI 入口 ─────────────────────────────────────────────────

def main():
    """DCEA v6.0 命令行入口"""
    if len(sys.argv) < 2:
        print("用法: python main.py \"你的任务描述\"")
        print("示例: python main.py \"将一段中文文本转换成语音 MP3 文件\"")
        sys.exit(1)

    task_description = sys.argv[1]
    strategy: Literal["A", "B", "C"] = "C"

    # 可选：通过 --strategy 指定初始策略
    if "--strategy" in sys.argv:
        idx = sys.argv.index("--strategy")
        val = sys.argv[idx + 1].upper()
        if val in ("A", "B", "C"):
            strategy = val

    print("=" * 60)
    print("🔧 DCEA v6.0 — Deep Code Execution Agent")
    print("=" * 60)
    print(f"📋 任务: {task_description}")
    print(f"🎯 初始策略: {strategy}")
    print(f"🔗 降级链: C → B → A → 最终失败")
    print("=" * 60)

    # 初始化 LLM
    try:
        llm = create_llm()
        print(f"🤖 LLM: DeepSeek (deepseek-chat) 已连接")
    except RuntimeError as e:
        print(f"❌ {e}")
        sys.exit(1)

    # 构建图
    graph = create_dcea_graph(llm)
    init_state = create_initial_state(task_description, strategy=strategy)
    config = {"configurable": {"thread_id": init_state.get("session_id", "dcea-default")}}

    print("🚀 开始执行...")
    print("-" * 60)

    try:
        # 首次 invoke——会在 interrupt() 处挂起
        final_state = graph.invoke(init_state, config)

        # 检查是否有中断
        snapshot = graph.get_state(config)
        while snapshot.next:
            # 有挂起的中断——等待用户输入
            print("\n⏸️  Agent 请求用户审批。")
            print(f"   当前节点: {snapshot.next}")
            user_input = input("\n输入 'approved' 批准，或 'rejected' 拒绝: ").strip().lower()

            if user_input == "approved":
                # 恢复执行——传入用户批准
                graph.update_state(config, {"install_approved": True})
                final_state = graph.invoke(None, config)
            else:
                # 拒绝——也恢复执行，但 state 中的 install_approved=False
                graph.update_state(config, {"install_approved": False})
                final_state = graph.invoke(None, config)

            snapshot = graph.get_state(config)

    except KeyboardInterrupt:
        print("\n⚠️ 用户中断执行")
        sys.exit(130)

    # ── 输出结果 ──────────────────────────────────────────
    print("\n" + "=" * 60)
    fo = final_state.get("final_output")
    if fo:
        status = fo.get("status", "unknown")
        strategy_used = fo.get("strategy", "?")
        content = fo.get("content", "")
        if status == "success":
            print(f"✅ 成功 (策略 {strategy_used})")
            print("-" * 40)
            print(content[:2000])
        else:
            print(f"❌ 失败 (策略 {strategy_used})")
            print("-" * 40)
            print(content[:2000])
    else:
        print("⚠️ 无最终输出")

    print("=" * 60)

    # 输出降级历史
    fallback_stack = final_state.get("fallback_stack", [])
    if fallback_stack:
        print(f"📜 降级路径: {' → '.join(fallback_stack)}")
    error_count = len(final_state.get("error_history", []))
    if error_count > 0:
        print(f"⚠️ 累计错误数: {error_count}")


# ─── 程序化 API ──────────────────────────────────────────────

def run_task(
    task_description: str,
    strategy: Literal["A", "B", "C"] = "C",
    llm_model: str = "deepseek-chat",
    llm_temperature: float = 0.1,
) -> DCEAState:
    """
    程序化调用入口——用于嵌入到其他应用或 API 服务。

    参数:
        task_description: 任务描述
        strategy:         初始策略 (A/B/C)
        llm_model:        LLM 模型名
        llm_temperature:  LLM 温度

    返回:
        最终的 DCEAState
    """
    llm = create_llm(model=llm_model, temperature=llm_temperature)
    graph = create_dcea_graph(llm)
    init_state = create_initial_state(task_description, strategy=strategy)
    config = {"configurable": {"thread_id": f"dcea-{hash(task_description) % 100000}"}}

    return graph.invoke(init_state, config)


if __name__ == "__main__":
    main()
