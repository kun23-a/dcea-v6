"""
Strategy C — 搜索节点
=====================
职责：GitHub 搜索 → LLM 审计打分 → HITL 用户审批
不负责：克隆、安装依赖、运行代码（交给 strategy_c_execute）

设计精要：
  - LLM 先规划搜索关键词，再审计打分，保证选出的仓库最优
  - interrupt() 在此节点触发用户审批——审批期间 state 已持久化
  - 用户恢复后直接进入 execute 节点，零网络重试
"""

from __future__ import annotations

import os
import json
import requests
from typing import Any
from langchain_core.messages import HumanMessage, AIMessage
from langgraph.types import interrupt

from state import DCEAState, GitHubSearchPlanner, TopRepoScorer

# ─── 配置 ─────────────────────────────────────────────────────

GITHUB_API = "https://api.github.com/search/repositories"
GITHUB_HEADERS = {
    "Accept": "application/vnd.github.v3+json",
    "User-Agent": "DCEA-v6-Agent/1.0",
}
SEARCH_TIMEOUT = 15  # 秒
MAX_CANDIDATES = 3


def _get_github_token() -> str | None:
    """从环境变量获取 GitHub Token（可选但推荐，提升 API 限额）"""
    return os.getenv("GITHUB_TOKEN") or os.getenv("GH_TOKEN")


def _build_github_headers() -> dict[str, str]:
    headers = dict(GITHUB_HEADERS)
    token = _get_github_token()
    if token:
        headers["Authorization"] = f"token {token}"
    return headers


# ─── 核心节点 ─────────────────────────────────────────────────

def strategy_c_search_node(state: DCEAState, llm: Any) -> dict[str, Any]:
    """
    Strategy C 第一阶段：搜索 & 审计 & 审批

    LangGraph 中断点：用户审批安装请求。
    审批期间 chosen_repo 已持久化在 state 中，恢复后不重搜。

    参数:
        state:  DCEAState（LangGraph 传入当前全量 State）
        llm:    全局低温度 LLM 实例（由 main.py 注入）

    返回:
        部分 State 更新字典（LangGraph 自动合并）
    """
    task_desc = state["task_description"]

    # ── 1. 动态关键词生成 ──────────────────────────────────
    plan_prompt = (
        f"任务：'{task_desc}'\n\n"
        "请为上述任务生成最精准的 GitHub 英文搜索关键词组合（2-5 个词），"
        "用于在 GitHub 上搜索相关的开源实现。仅返回关键词本身。"
    )

    try:
        planner: GitHubSearchPlanner = llm.with_structured_output(
            GitHubSearchPlanner
        ).invoke([HumanMessage(content=plan_prompt)])
        keywords = planner.search_keywords.strip()
    except Exception as e:
        return {
            "error_history": state.get("error_history", [])
            + [f"关键词生成失败: {str(e)}"],
            "final_output": {
                "status": "failure",
                "strategy": "C",
                "content": f"LLM 关键词规划失败: {str(e)}",
                "metadata": {},
            },
        }

    # ── 2. 真实 GitHub API 搜索 ────────────────────────────
    params = {
        "q": keywords,
        "sort": "stars",
        "order": "desc",
        "per_page": MAX_CANDIDATES,
    }

    try:
        res = requests.get(
            GITHUB_API,
            headers=_build_github_headers(),
            params=params,
            timeout=SEARCH_TIMEOUT,
        )
        res.raise_for_status()
        items: list[dict] = res.json().get("items", [])[:MAX_CANDIDATES]

        if not items:
            return {
                "error_history": state.get("error_history", [])
                + [f"GitHub 未找到与 '{keywords}' 匹配的仓库"],
                "final_output": {
                    "status": "failure",
                    "strategy": "C",
                    "content": f"搜索关键词 '{keywords}' 无匹配结果",
                    "metadata": {"keywords": keywords},
                },
            }

    except requests.RequestException as e:
        return {
            "error_history": state.get("error_history", [])
            + [f"GitHub API 请求失败: {str(e)}"],
            "final_output": {
                "status": "failure",
                "strategy": "C",
                "content": f"GitHub 检索失败: {str(e)}",
                "metadata": {"keywords": keywords},
            },
        }

    # ── 3. LLM 交叉审计打分 ────────────────────────────────
    candidates_text = ""
    for i, r in enumerate(items):
        candidates_text += (
            f"[{i + 1}] {r['full_name']} "
            f"| Stars: {r['stargazers_count']:,} "
            f"| License: {r.get('license', {}).get('spdx_id', 'N/A')}\n"
            f"描述: {r.get('description', '无描述')}\n"
            f"URL: {r['clone_url']}\n\n"
        )

    audit_prompt = (
        f"任务：'{task_desc}'\n\n"
        f"候选 GitHub 仓库：\n{candidates_text}\n"
        "请评估上述候选仓库，选择**最适合用来解决该任务**且**最易于脚本驱动**的那个。\n"
        "考量因素：代码质量、文档完备度、API 友好性、安装简便度、与任务的匹配度。"
    )

    try:
        scored: TopRepoScorer = llm.with_structured_output(
            TopRepoScorer
        ).invoke([HumanMessage(content=audit_prompt)])
        chosen_repo_dict = scored.model_dump()
    except Exception as e:
        # 降级：直接取第一个结果
        first = items[0]
        chosen_repo_dict = {
            "repo_url": first["clone_url"],
            "project_name": first["full_name"],
            "confidence_score": 7,
            "has_requirements": True,  # 保守估计
            "reasoning": f"LLM 打分异常，自动选 Stars 最多的仓库: {first['full_name']}",
        }

    # ── 4. HITL 审批中断 ───────────────────────────────────
    approval_payload = {
        "type": "install_approval",
        "strategy": "C",
        "task": task_desc,
        "package": chosen_repo_dict["project_name"],
        "repo": chosen_repo_dict["repo_url"],
        "score": chosen_repo_dict["confidence_score"],
        "reasoning": chosen_repo_dict["reasoning"],
        "keywords_used": keywords,
    }

    # 触发 LangGraph 中断——等待外部用户决策
    user_decision = interrupt(approval_payload)

    if user_decision != "approved":
        return {
            "chosen_repo": None,
            "install_approved": False,
            "error_history": state.get("error_history", [])
            + [f"用户拒绝了开源仓库安装许可: {chosen_repo_dict['project_name']}"],
        }

    # ── 5. 持久化到 State ──────────────────────────────────
    return {
        "chosen_repo": chosen_repo_dict,
        "install_approved": True,
        "messages": state.get("messages", [])
        + [
            AIMessage(
                content=(
                    f"[Strategy C] 用户批准安装组件: "
                    f"{chosen_repo_dict['project_name']} "
                    f"(评分 {chosen_repo_dict['confidence_score']}/10)\n"
                    f"理由: {chosen_repo_dict['reasoning']}"
                )
            )
        ],
    }
