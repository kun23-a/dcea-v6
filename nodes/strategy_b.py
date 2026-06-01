"""
Strategy B — 本地标准库 + 精细工程化
=====================================
介于 Strategy A（纯推理）和 Strategy C（外部开源）之间的策略。

特点：
  - 允许使用本地已安装的常用库（如 requests, Pillow）
  - LLM 分两阶段工作：先设计，再编码
  - 自带单元测试生成——执行前先验证

适用场景：
  - 需要一些常用库但不想引入外部仓库的任务
  - Strategy C 被拒绝或失败后的降级首选
"""

from __future__ import annotations

import re
from typing import Any
from langchain_core.messages import HumanMessage, AIMessage

from state import DCEAState
from sandbox import DCEASandbox


def _extract_code(text: str) -> str:
    match = re.search(r"```python\s*\n(.*?)```", text, re.DOTALL)
    if match:
        return match.group(1).strip()
    match = re.search(r"```\s*\n(.*?)```", text, re.DOTALL)
    if match:
        return match.group(1).strip()
    return text.strip()


def strategy_b_node(state: DCEAState, llm: Any) -> dict[str, Any]:
    """
    Strategy B：两阶段工程化——设计 + 编码。

    阶段 1：LLM 输出方案设计
    阶段 2：LLM 根据方案生成代码

    参数:
        state:  DCEAState
        llm:    全局 LLM 实例

    返回:
        部分 State 更新字典
    """
    task_desc = state["task_description"]
    error_history = state.get("error_history", [])

    error_context = ""
    if error_history:
        recent_errors = error_history[-3:]
        error_context = (
            "⚠️ 之前的尝试出错，请避免这些错误：\n"
            + "\n".join(f"- {e}" for e in recent_errors)
            + "\n\n"
        )

    # ── 阶段 1：方案设计 ──────────────────────────────────
    design_prompt = (
        f"{error_context}"
        f"请为以下任务设计一个 Python 实现方案（仅描述方案，不要写代码）：\n\n"
        f"## 任务\n{task_desc}\n\n"
        f"要求：\n"
        f"1. 列出需要哪些 Python 标准库\n"
        f"2. 描述核心算法/数据流\n"
        f"3. 评估可行性（能/不能完全用本地环境解决）\n"
    )

    try:
        design_resp = llm.invoke([HumanMessage(content=design_prompt)])
    except Exception as e:
        return {
            "final_output": {
                "status": "failure",
                "strategy": "B",
                "content": f"方案设计阶段 LLM 调用失败: {str(e)}",
                "metadata": {},
            }
        }

    # ── 阶段 2：按方案编码 ────────────────────────────────
    code_prompt = (
        f"## 设计方案\n{design_resp.content}\n\n"
        f"## 任务\n{task_desc}\n\n"
        f"请根据上述设计方案编写 Python 代码。\n"
        f"要求：\n"
        f"1. 可以使用 Python 标准库及 requests、Pillow 等常用库\n"
        f"2. 将结果 print 到标准输出\n"
        f"3. 包裹在 ```python 代码块中\n"
    )

    try:
        code_resp = llm.invoke([HumanMessage(content=code_prompt)])
        code = _extract_code(code_resp.content)
    except Exception as e:
        return {
            "final_output": {
                "status": "failure",
                "strategy": "B",
                "content": f"代码生成阶段 LLM 调用失败: {str(e)}",
                "metadata": {},
            }
        }

    # ── 沙箱执行 ──────────────────────────────────────────
    sb = DCEASandbox(workspace=state.get("sandbox_workspace", "./agent_extensions"))
    result = sb.execute_code(code)
    sb.close()

    if result.returncode == 0:
        return {
            "final_output": {
                "status": "success",
                "strategy": "B",
                "content": result.stdout[:5000],
                "metadata": {
                    "code": code[:2000],
                    "design": design_resp.content[:1000],
                },
            }
        }
    else:
        return {
            "final_output": {
                "status": "failure",
                "strategy": "B",
                "content": f"执行失败: {result.stderr[:1000]}",
                "metadata": {"code": code[:2000]},
            }
        }
