"""
DCEA v6.0 全局状态定义
======================
TypedDict 风格的 LangGraph State + Pydantic 结构化输出模型。

设计原则：
  - 所有跨节点状态通过 DCEAState 传递
  - LLM 结构化输出用 Pydantic BaseModel 约束
  - strategy_c 的 chosen_repo 持久化在 state 中，避免中断后丢失
"""

from __future__ import annotations

from typing import Any, Literal, NotRequired, TypedDict
from pydantic import BaseModel, Field


# ─── LLM 结构化输出模型 ───────────────────────────────────────

class GitHubSearchPlanner(BaseModel):
    """大模型生成精准的 GitHub 搜索关键词"""
    search_keywords: str = Field(
        ...,
        description="精准的 GitHub 英文搜索关键词组合，如 'text-to-speech python lightweight'",
    )


class TopRepoScorer(BaseModel):
    """大模型交叉审计打分后的优选仓库"""
    repo_url: str = Field(..., description="优选仓库的 HTTPS 克隆链接")
    project_name: str = Field(..., description="项目名称 (owner/repo)")
    confidence_score: int = Field(..., ge=1, le=10, description="1-10 综合打分")
    has_requirements: bool = Field(..., description="是否需要通过 pip 安装额外依赖")
    reasoning: str = Field(..., description="选择该仓库的工程学考量（中文阐述）")


class BridgeCodeResult(BaseModel):
    """桥接代码生成结果"""
    code: str = Field(..., description="纯 Python 桥接代码")
    entry_point: str = Field(default="main()", description="建议的入口调用方式")


# ─── Strategy 返回结构 ────────────────────────────────────────

class StrategyOutput(BaseModel):
    """任一策略节点的标准化输出"""
    status: Literal["success", "failure", "pending_approval", "delegated"]
    strategy: Literal["A", "B", "C"]
    content: str = ""
    metadata: dict[str, Any] = Field(default_factory=dict)


# ─── DCEA State (LangGraph TypedDict) ──────────────────────────

class DCEAState(TypedDict, total=False):
    """
    DCEA v6.0 全局 Agent 状态

    所有 LangGraph 节点通过此 State 通信。
    使用 TypedDict 而非 Pydantic 以兼容 LangGraph 的 StateGraph。
    """

    # ── 核心字段 ──
    messages: list[Any]                    # LangChain Message 历史
    task_description: str                  # 用户输入的任务描述
    strategy: Literal["A", "B", "C"]       # 当前策略路由
    final_output: NotRequired[StrategyOutput | None]  # 最终输出

    # ── 错误追踪与自愈 ──
    error_history: NotRequired[list[str]]           # 错误历史记录
    retry_count: NotRequired[int]                   # 当前策略重试次数
    max_retries: NotRequired[int]                   # 每策略最大重试次数 (default 2)
    fallback_stack: NotRequired[list[str]]          # 已尝试的策略栈

    # ── Strategy C 专属持久化字段 ──
    chosen_repo: NotRequired[dict[str, Any] | None]  # TopRepoScorer.model_dump()
    bridge_code: NotRequired[str | None]             # 生成的桥接代码
    sandbox_workspace: NotRequired[str]              # 沙箱工作目录
    install_approved: NotRequired[bool]              # 用户是否批准安装

    # ── 通用元信息 ──
    session_id: NotRequired[str]                     # 会话 ID
    started_at: NotRequired[str]                     # 启动时间 ISO 8601
    model_name: NotRequired[str]                     # 使用的 LLM 模型


# ─── 工厂函数 ──────────────────────────────────────────────────

def create_initial_state(
    task_description: str,
    strategy: Literal["A", "B", "C"] = "C",
    max_retries: int = 2,
    session_id: str = "",
) -> DCEAState:
    """创建初始 State，供 LangGraph invoke 使用"""
    from datetime import datetime, timezone

    return DCEAState(
        messages=[],
        task_description=task_description,
        strategy=strategy,
        error_history=[],
        retry_count=0,
        max_retries=max_retries,
        fallback_stack=[],
        chosen_repo=None,
        bridge_code=None,
        sandbox_workspace="./agent_extensions",
        install_approved=False,
        session_id=session_id,
        started_at=datetime.now(timezone.utc).isoformat(),
        model_name="",
    )
