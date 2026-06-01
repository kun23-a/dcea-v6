# DCEA v6.0 — Deep Code Execution Agent

基于 **LangGraph** 的多策略代码执行 Agent，具备完整的**自愈降级链路**和**人机交互审批**能力。

## 🏗️ 架构

```
用户任务
   │
   ▼
┌──────────┐
│  Router  │──┬──► Strategy A（纯 LLM 推理）
└──────────┘  ├──► Strategy B（本地标准库 + 精细工程化）
              └──► Strategy C（GitHub 搜索 → 克隆 → 沙箱执行）
                     │
                     ├── strategy_c_search（搜索 + HITL 审批）
                     └── strategy_c_execute（克隆 + pip install + 执行）
                              │
                     ┌───────┴────────┐
                     ▼                ▼
                  [final]      [error_handler]
                     ▲                │
                     │     ┌──────────┼──────────┐
                     │     ▼          ▼          ▼
                     │   retry     fallback   exhausted
                     │   (同策略)  (降级)     (最终失败)
                     └─────┴──────────┘          │
                                                  ▼
                                               [final]
```

## 🔄 自愈降级链

```
Strategy C（GitHub 开源组件）
  │  失败/被拒
  ▼
Strategy B（本地标准库 + 精工）
  │  失败
  ▼
Strategy A（纯 LLM 推理）
  │  失败
  ▼
最终失败报告
```

每策略最多重试 2 次，再失败则降级。

## 🚀 快速开始

### 1. 安装依赖

```bash
cd dcea-v6
pip install -r requirements.txt
```

### 2. 配置环境

```bash
cp .env.example .env
# 编辑 .env，填入 DEEPSEEK_API_KEY
```

### 3. 运行

```bash
# 命令行模式
python main.py "将一段中文文本转换成语音 MP3 文件"

# 指定初始策略
python main.py --strategy B "用 Python 实现一个 HTTP 压力测试工具"
```

### 4. 程序化调用

```python
from main import run_task

result = run_task(
    task_description="批量下载某个网页的所有图片",
    strategy="C",
)
print(result["final_output"])
```

## 📂 项目结构

```
dcea-v6/
├── main.py                    # 入口：LLM 初始化 + LangGraph 拓扑
├── state.py                   # DCEAState 定义 + Pydantic 模型
├── sandbox.py                 # 双后端沙箱（subprocess / E2B）
├── nodes/
│   ├── router.py              # 策略路由器
│   ├── strategy_a.py          # 纯 LLM 代码生成
│   ├── strategy_b.py          # 本地标准库工程化
│   ├── strategy_c_search.py   # GitHub 搜索 + HITL 审批
│   ├── strategy_c_execute.py  # 克隆 → 安装 → 执行
│   ├── error_handler.py       # 自愈降级处理器
│   └── final.py               # 最终输出
├── requirements.txt
├── .env.example
└── README.md
```

## 🔒 安全设计

| 层级 | 措施 |
|------|------|
| **沙箱隔离** | 所有代码执行通过 `DCEASandbox`，支持 subprocess 和 E2B 微VM |
| **三层扫描** | 命令黑名单 → 注入检测 → 代码静态分析 |
| **路径沙箱** | 强制执行在 workspace 子树内 |
| **环境隔离** | 沙箱子进程自动剥离 TOKEN/SECRET 类环境变量 |
| **网络安全** | 仅允许 HTTPS 克隆，禁止 SSH/file 协议 |
| **超时熔断** | 默认 120 秒超时，防止死循环 |

## ⚙️ 配置项

| 环境变量 | 说明 | 默认值 |
|----------|------|--------|
| `DEEPSEEK_API_KEY` | DeepSeek API 密钥（必填） | - |
| `DEEPSEEK_BASE_URL` | DeepSeek API 地址 | `https://api.deepseek.com/v1` |
| `GITHUB_TOKEN` | GitHub Token（提升 API 限额） | - |
| `DCEA_SANDBOX_MODE` | 沙箱模式 | `subprocess` |
| `DCEA_WORKSPACE` | 工作目录 | `./agent_extensions` |
| `DCEA_MAX_RETRIES` | 每策略最大重试次数 | `2` |
| `DCEA_TIMEOUT` | 命令执行超时（秒） | `300` |

## 🧪 TODO / 后续优化

- [ ] E2B 沙箱完整集成
- [ ] 更细粒度的 pip 依赖解析（setup.py / pyproject.toml）
- [ ] 并行策略执行（try A+B+C 同时跑，取先成功的）
- [ ] Web Dashboard 可视化拓扑
- [ ] LangSmith tracing 集成
