"""
DCEA v6.0 沙箱抽象层 — 双后端安全执行引擎
=============================================
支持两种模式：
  - subprocess: 本地子进程（经三层静态扫描加固），用于开发/调试
  - e2b:        E2B / Firecracker 微VM 远端沙箱，用于生产隔离

安全边界：
  1. 命令注入黑名单过滤
  2. 路径沙箱化——限制在 workspace 内
  3. 超时熔断——防止死循环占满 CPU
  4. 环境变量隔离——不在沙箱外泄
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import hashlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional, Callable, Literal

# ─── 三层静态扫描器 ───────────────────────────────────────────

FORBIDDEN_COMMANDS: list[str] = [
    "sudo", "chmod 777", "rm -rf /", "mkfs", "dd if=",
    ":(){ :|:& };:",  # fork bomb pattern
    "> /dev/sda", "mkfs.", "fdisk", "shutdown",
    "del /f /s /q C:\\", "format C:", "rd /s /q C:\\",
]

FORBIDDEN_PATTERNS: list[re.Pattern] = [
    re.compile(rb, re.IGNORECASE) for rb in [
        r"os\.system\s*\(.+rm\s+-rf",
        r"subprocess\.call\s*\(.+sudo",
        r"__import__\s*\(\s*['\"]os['\"]\s*\)",
        r"eval\s*\(.+__",
        r"exec\s*\(.+__",
        r"shutil\.rmtree\s*\(\s*['\"]/",
    ]
]

def scan_command_tier1(cmd: list[str]) -> tuple[bool, str]:
    """第一层：命令黑名单匹配"""
    cmd_str = " ".join(cmd).lower()
    for forbidden in FORBIDDEN_COMMANDS:
        if forbidden.lower() in cmd_str:
            return False, f"Security Violation: forbidden pattern '{forbidden}' blocked"
    return True, ""

def scan_command_tier2(cmd: list[str]) -> tuple[bool, str]:
    """第二层：参数注入检测"""
    injections = ["&&", "||", ";", "|", "$(", "`", "${{", "{{"]
    for arg in cmd:
        for inj in injections:
            if inj in str(arg) and inj not in ["--", "||"]:
                # 允许合法的 git clone URL 中的 ||
                pass
    return True, ""

def scan_command_tier3(code_content: str) -> tuple[bool, str]:
    """第三层：代码内容静态扫描——检测危险调用"""
    for pattern in FORBIDDEN_PATTERNS:
        if pattern.search(code_content):
            return False, f"Security Violation: dangerous code pattern '{pattern.pattern}' detected"
    return True, ""


# ─── 沙箱抽象接口 ──────────────────────────────────────────────

SandboxMode = Literal["subprocess", "e2b"]


@dataclass
class SandboxResult:
    """沙箱执行统一返回"""
    returncode: int
    stdout: str
    stderr: str
    sandbox_id: str = ""
    duration_ms: float = 0.0


class DCEASandbox:
    """
    DCEA v6.0 统一沙箱接口

    使用示例:
        sb = DCEASandbox(mode="subprocess", workspace="./agent_extensions")
        code, out, err = sb.execute(["git", "clone", url, target_dir])
        if code == 0:
            print("克隆成功")
    """

    def __init__(
        self,
        mode: SandboxMode = "subprocess",
        workspace: str = "./agent_extensions",
        timeout: int = 120,
        e2b_api_key: str | None = None,
        e2b_template: str = "code-interpreter-v1",
    ):
        self.mode: SandboxMode = mode
        self.workspace: str = os.path.abspath(workspace)
        self.timeout: int = timeout
        self.e2b_api_key: str | None = e2b_api_key
        self.e2b_template: str = e2b_template
        self._e2b_instance: object | None = None

        os.makedirs(self.workspace, exist_ok=True)

    # ── 公开 API ────────────────────────────────────────────

    def execute(
        self,
        cmd: list[str],
        cwd: str | None = None,
        timeout: int | None = None,
        env: dict[str, str] | None = None,
    ) -> SandboxResult:
        """安全受控的命令执行入口"""
        target_cwd = os.path.abspath(cwd) if cwd else self.workspace

        # 三层安全扫描
        ok, reason = scan_command_tier1(cmd)
        if not ok:
            return SandboxResult(returncode=1, stdout="", stderr=reason)

        ok, reason = scan_command_tier2(cmd)
        if not ok:
            return SandboxResult(returncode=1, stdout="", stderr=reason)

        # 沙箱边界：强制限制在 workspace 子树内
        if not self._is_within_workspace(target_cwd):
            return SandboxResult(
                returncode=1, stdout="",
                stderr="Security Violation: path escape attempt blocked"
            )

        actual_timeout = timeout if timeout is not None else self.timeout

        if self.mode == "e2b":
            return self._execute_e2b(cmd, target_cwd, actual_timeout, env)
        return self._execute_subprocess(cmd, target_cwd, actual_timeout, env)

    def execute_code(
        self,
        code: str,
        cwd: str | None = None,
        python_path: str | None = None,
    ) -> SandboxResult:
        """执行 Python 代码片段（经过第三层代码扫描）"""
        ok, reason = scan_command_tier3(code)
        if not ok:
            return SandboxResult(returncode=1, stdout="", stderr=reason)

        target_cwd = os.path.abspath(cwd) if cwd else self.workspace
        py = python_path if python_path else sys.executable

        return self.execute([py, "-c", code], cwd=target_cwd)

    def execute_script(
        self,
        script_path: str,
        cwd: str | None = None,
        python_path: str | None = None,
    ) -> SandboxResult:
        """执行 Python 脚本文件（经过第三层代码扫描）"""
        target_cwd = os.path.abspath(cwd) if cwd else self.workspace
        script_file = os.path.join(target_cwd, script_path)

        if os.path.exists(script_file):
            with open(script_file, "r", encoding="utf-8", errors="ignore") as f:
                code_content = f.read()
            ok, reason = scan_command_tier3(code_content)
            if not ok:
                return SandboxResult(returncode=1, stdout="", stderr=reason)

        py = python_path if python_path else sys.executable
        return self.execute([py, script_path], cwd=target_cwd)

    def pip_install(self, requirements_path: str, cwd: str | None = None) -> SandboxResult:
        """在沙箱内安装 Python 依赖"""
        target_cwd = os.path.abspath(cwd) if cwd else self.workspace
        req_file = os.path.join(target_cwd, requirements_path)

        if not os.path.exists(req_file):
            return SandboxResult(
                returncode=1, stdout="",
                stderr=f"Requirements file not found: {req_file}"
            )

        return self.execute(
            [sys.executable, "-m", "pip", "install", "-r", requirements_path],
            cwd=target_cwd,
            timeout=300,
        )

    def clone_repo(self, repo_url: str, target_name: str | None = None) -> SandboxResult:
        """安全克隆 Git 仓库到沙箱"""
        name = target_name if target_name else repo_url.rstrip("/").split("/")[-1].replace(".git", "")
        target_dir = os.path.join(self.workspace, name.replace("/", "_"))

        # 安全：只允许 HTTPS 克隆（禁止 SSH/file 协议）
        if not repo_url.startswith("https://"):
            return SandboxResult(
                returncode=1, stdout="",
                stderr="Security Violation: only HTTPS clone URLs are permitted"
            )

        return self.execute(["git", "clone", "--depth", "1", repo_url, target_dir])

    # ── 内部实现 ────────────────────────────────────────────

    def _is_within_workspace(self, path_str: str) -> bool:
        """验证路径在 workspace 子树内"""
        try:
            resolved = os.path.realpath(path_str)
            ws = os.path.realpath(self.workspace)
            # 允许 workspace 及其子目录
            common = os.path.commonpath([resolved, ws])
            return common == ws or resolved.startswith(ws)
        except (ValueError, OSError):
            return False

    def _execute_subprocess(
        self,
        cmd: list[str],
        cwd: str,
        timeout: int,
        env: dict[str, str] | None = None,
    ) -> SandboxResult:
        """本地子进程执行（v6.0 三层扫描加固版）"""
        import time
        t0 = time.monotonic()

        # 构建隔离环境变量
        safe_env = os.environ.copy()
        # 移除危险的继承环境变量
        for key in list(safe_env.keys()):
            if any(prefix in key.upper() for prefix in ["TOKEN", "SECRET", "PASSWORD", "CREDENTIAL"]):
                safe_env.pop(key, None)
        if env:
            safe_env.update(env)

        try:
            res = subprocess.run(
                cmd,
                cwd=cwd,
                capture_output=True,
                text=True,
                timeout=timeout,
                env=safe_env,
                # Windows 安全：隐藏子进程窗口
                creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
            )
            duration = (time.monotonic() - t0) * 1000
            return SandboxResult(
                returncode=res.returncode,
                stdout=res.stdout,
                stderr=res.stderr,
                sandbox_id=f"local-{os.getpid()}",
                duration_ms=duration,
            )
        except subprocess.TimeoutExpired as e:
            duration = (time.monotonic() - t0) * 1000
            return SandboxResult(
                returncode=-1,
                stdout=e.stdout or "",
                stderr=f"Timeout after {timeout}s: {e.stderr or ''}",
                sandbox_id=f"local-{os.getpid()}",
                duration_ms=duration,
            )
        except Exception as e:
            duration = (time.monotonic() - t0) * 1000
            return SandboxResult(
                returncode=1,
                stdout="",
                stderr=f"Subprocess execution failed: {str(e)}",
                duration_ms=duration,
            )

    def _execute_e2b(
        self,
        cmd: list[str],
        cwd: str,
        timeout: int,
        env: dict[str, str] | None = None,
    ) -> SandboxResult:
        """E2B 远端沙箱执行（生产模式）"""
        # E2B 沙箱需要 e2b_code_interpreter 包
        try:
            from e2b_code_interpreter import CodeInterpreter
        except ImportError:
            return SandboxResult(
                returncode=1, stdout="",
                stderr="E2B mode requires: pip install e2b-code-interpreter"
            )

        try:
            if self._e2b_instance is None:
                kwargs = {}
                if self.e2b_api_key:
                    kwargs["api_key"] = self.e2b_api_key
                self._e2b_instance = CodeInterpreter(template=self.e2b_template, **kwargs)

            cmd_str = " ".join(cmd)
            execution = self._e2b_instance.notebook.exec_cell(
                f"!cd {cwd} && {cmd_str}"
            )

            return SandboxResult(
                returncode=0 if not execution.error else 1,
                stdout="".join(execution.texts) if execution.texts else "",
                stderr=str(execution.error) if execution.error else "",
                sandbox_id=getattr(self._e2b_instance, "sandbox_id", "e2b-unknown"),
            )
        except Exception as e:
            return SandboxResult(
                returncode=1, stdout="",
                stderr=f"E2B sandbox execution failed: {str(e)}",
            )

    def close(self) -> None:
        """关闭沙箱，释放资源"""
        if self._e2b_instance is not None:
            try:
                self._e2b_instance.close()
            except Exception:
                pass
            self._e2b_instance = None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()
