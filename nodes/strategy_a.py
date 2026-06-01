"""
Strategy A — 纯 LLM 代码生成
=============================
最轻量的策略：完全依赖大模型推理生成代码，不使用外部依赖。

适用场景：
  - 纯算法 / 纯逻辑任务
  - 不需要第三方库的简单脚本
  - Strategy C/B 均失败后的最终降级
"""

from __future__ import annotations

import re
import sys
from typing import Any
from langchain_core.messages import HumanMessage, AIMessage

from state import DCEAState
from sandbox import DCEASandbox


def _extract_code(text: str) -> str:
    """从 LLM 回复中提取代码块"""
    match = re.search(r"```python\s*\n(.*?)```", text, re.DOTALL)
    if match:
        return match.group(1).strip()
    match = re.search(r"```\s*\n(.*?)```", text, re.DOTALL)
    if match:
        return match.group(1).strip()
    return text.strip()


def strategy_a_node(state: DCEAState, llm: Any) -> dict[str, Any]:
    """
    Strategy A：用 LLM 直接生成纯 Python 解决方案，在沙箱中执行。

    参数:
        state:  DCEAState
        llm:    全局 LLM 实例

    返回:
        部分 State 更新字典
    """
    task_desc = state["task_description"]
    error_history = state.get("error_history", [])

    # 构建提示（如果有之前的错误，让 LLM 修正）
    error_context = ""
    if error_history:
        recent_errors = error_history[-3:]
        error_context = (
            "⚠️ 之前的尝试出现了以下错误，请修复：\n"
            + "\n".join(f"- {e}" for e in recent_errors)
            + "\n\n"
        )

    prompt = (
        f"{error_context}"
        f"请为以下任务编写一个纯 Python 脚本：\n\n"
        f"## 任务\n{task_desc}\n\n"
        f"要求：\n"
        f"1. 仅使用 Python 标准库（os, sys, json, re, pathlib 等）\n"
        f"2. 将最终结果 print 到标准输出\n"
        f"3. 包裹在 ```python 代码块中\n"
        f"4. 独立可运行，不依赖任何第三方包\n"
    )

    try:
        response = llm.invoke([HumanMessage(content=prompt)])
        code = _extract_code(response.content)
    except Exception as e:
        return {
            "final_output": {
                "status": "failure",
                "strategy": "A",
                "content": f"LLM 代码生成失败: {str(e)}",
                "metadata": {},
            }
        }

    # 在沙箱中执行生成的代码
    sb = DCEASandbox(workspace=state.get("sandbox_workspace", "./agent_extensions"))
    result = sb.execute_code(code)
    sb.close()

    if result.returncode == 0:
        return {
            "final_output": {
                "status": "success",
                "strategy": "A",
                "content": result.stdout[:5000],
                "metadata": {"code": code[:2000]},
            }
        }
    else:
        return {
            "final_output": {
                "status": "failure",
                "strategy": "A",
                "content": f"执行失败: {result.stderr[:1000]}",
                "metadata": {"code": code[:2000]},
            }
        }
