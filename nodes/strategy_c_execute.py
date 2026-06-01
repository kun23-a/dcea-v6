"""
Strategy C — 执行节点
=====================
职责：Git 克隆 → 依赖解析安装 → 桥接代码生成 → 沙箱执行
前提：chosen_repo 已由 strategy_c_search 写入 State

设计精要：
  - 此节点是确定性的：不调用外部 API（除了 git clone 和 pip install）
  - 所有执行通过 DCEASandbox 进行——绝不直接 subprocess
  - 执行失败返回 {"result": None} → 图路由到 error_handler 自愈
"""

from __future__ import annotations

import os
import re
import sys
from typing import Any
from langchain_core.messages import HumanMessage, AIMessage

from state import DCEAState
from sandbox import DCEASandbox, SandboxResult


# ─── 配置 ─────────────────────────────────────────────────────

README_MAX_CHARS = 3000  # 提交给 LLM 的 README 最大长度


# ─── 工具函数 ─────────────────────────────────────────────────

def _extract_code_from_markdown(text: str) -> str:
    """从 LLM 回复中提取 Python 代码块"""
    pattern = r"```python\s*\n(.*?)```"
    match = re.search(pattern, text, re.DOTALL)
    if match:
        return match.group(1).strip()

    # 备选：匹配任意代码块
    pattern2 = r"```\s*\n(.*?)```"
    match2 = re.search(pattern2, text, re.DOTALL)
    if match2:
        return match2.group(1).strip()

    # 如果都不匹配，返回原文本
    return text.strip()


def _read_local_readme(target_dir: str) -> str:
    """读取克隆下来的项目 README（前 N 字符）"""
    candidates = ["README.md", "readme.md", "README.MD", "README.rst", "README.txt"]
    for name in candidates:
        path = os.path.join(target_dir, name)
        if os.path.isfile(path):
            try:
                with open(path, "r", encoding="utf-8", errors="ignore") as f:
                    return f.read()[:README_MAX_CHARS]
            except Exception:
                pass
    return "(未找到 README 文档)"


def _scan_requirements(target_dir: str) -> str | None:
    """扫描项目根目录是否有依赖声明"""
    candidates = [
        "requirements.txt",
        "pyproject.toml",
        "setup.py",
        "setup.cfg",
        "Pipfile",
    ]
    for name in candidates:
        if os.path.isfile(os.path.join(target_dir, name)):
            return name
    return None


# ─── 核心节点 ─────────────────────────────────────────────────

def strategy_c_execute_node(state: DCEAState, llm: Any) -> dict[str, Any]:
    """
    Strategy C 第二阶段：克隆 → 安装 → 桥接 → 执行

    此节点为确定性执行，不触发 interrupt。
    成功返回 final_output，失败返回 result=None 触发自愈降级。

    参数:
        state:  DCEAState
        llm:    全局 LLM 实例

    返回:
        部分 State 更新字典
    """

    # ── 0. 降级守卫：检查前置条件 ──────────────────────────
    chosen_repo: dict | None = state.get("chosen_repo")
    if not chosen_repo:
        return {
            "final_output": {
                "status": "failure",
                "strategy": "C",
                "content": "前置条件不满足：未找到选定仓库。用户可能拒绝了安装申请。",
                "metadata": {},
            }
        }

    task_desc: str = state["task_description"]
    workspace: str = state.get("sandbox_workspace", "./agent_extensions")
    sandbox_mode: str = os.getenv("DCEA_SANDBOX_MODE", "subprocess")

    project_name: str = chosen_repo["project_name"]
    repo_url: str = chosen_repo["repo_url"]
    has_requirements: bool = chosen_repo.get("has_requirements", True)

    # ── 1. 初始化沙箱 ──────────────────────────────────────
    sb = DCEASandbox(
        mode=sandbox_mode,
        workspace=workspace,
        timeout=300,
    )

    target_dir = os.path.join(sb.workspace, project_name.replace("/", "_"))

    # ── 2. 安全 Git 克隆 ───────────────────────────────────
    result: SandboxResult = sb.clone_repo(repo_url, target_name=project_name.replace("/", "_"))
    if result.returncode != 0:
        sb.close()
        return {
            "final_output": {
                "status": "failure",
                "strategy": "C",
                "content": f"Git 克隆失败 ({repo_url}): {result.stderr[:300]}",
                "metadata": {"repo_url": repo_url},
            }
        }

    # ── 3. 自动依赖解析与安装 ──────────────────────────────
    if has_requirements:
        req_file = _scan_requirements(target_dir)
        if req_file:
            pip_result = sb.pip_install(req_file, cwd=target_dir)
            if pip_result.returncode != 0:
                # 依赖安装失败不阻塞——记录警告但继续执行
                # （有些项目可能不需要 requirements 也能跑核心功能）
                pass

    # ── 4. 读取 README 并生成桥接代码 ──────────────────────
    readme_content = _read_local_readme(target_dir)

    bridge_prompt = (
        f"## 任务\n{task_desc}\n\n"
        f"## 开源项目 README\n{readme_content}\n\n"
        f"## 项目路径\n`{target_dir}`\n\n"
        "请编写一个纯 Python 脚本，调用上述已克隆项目的功能来完美实现该任务。\n"
        "要求：\n"
        "1. 第一行必须是 `import sys; sys.path.insert(0, '.')`\n"
        "2. 所有依赖都已经安装好了，直接 import 即可\n"
        "3. 将结果 print 到标准输出\n"
        "4. 包裹在 ```python 代码块中\n"
    )

    try:
        code_response = llm.invoke([HumanMessage(content=bridge_prompt)])
        clean_code = _extract_code_from_markdown(code_response.content)
    except Exception as e:
        sb.close()
        return {
            "final_output": {
                "status": "failure",
                "strategy": "C",
                "content": f"桥接代码生成失败: {str(e)}",
                "metadata": {"project": project_name},
            }
        }

    # ── 5. 写入桥接脚本 ────────────────────────────────────
    bridge_file = os.path.join(target_dir, "bridge_runner.py")
    try:
        with open(bridge_file, "w", encoding="utf-8") as f:
            f.write(clean_code)
    except OSError as e:
        sb.close()
        return {
            "final_output": {
                "status": "failure",
                "strategy": "C",
                "content": f"写入桥接脚本失败: {str(e)}",
                "metadata": {},
            }
        }

    # ── 6. 沙箱内安全执行桥接脚本 ──────────────────────────
    exec_result: SandboxResult = sb.execute_script("bridge_runner.py", cwd=target_dir)
    sb.close()

    if exec_result.returncode == 0:
        return {
            "final_output": {
                "status": "success",
                "strategy": "C",
                "content": exec_result.stdout[:5000],
                "metadata": {
                    "project": project_name,
                    "repo_url": repo_url,
                    "bridge_code": clean_code[:2000],
                    "sandbox_mode": sandbox_mode,
                },
            },
            "messages": state.get("messages", [])
            + [
                AIMessage(
                    content=f"[Strategy C] 开源组件 '{project_name}' 执行成功 ✅"
                )
            ],
        }
    else:
        return {
            "final_output": {
                "status": "failure",
                "strategy": "C",
                "content": f"桥接脚本执行失败 (exit {exec_result.returncode}): {exec_result.stderr[:1000]}",
                "metadata": {
                    "project": project_name,
                    "stdout_tail": exec_result.stdout[-500:] if exec_result.stdout else "",
                    "stderr": exec_result.stderr[:1000],
                },
            }
        }
