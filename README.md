# freefall-jiuwen

**Freefall Brain（MIT） × openJiuwen ComputerUseEngine（Apache-2.0）** 端侧零 GPU 流式异步桌面操控整合框架。

将 `walidboulanouar/freefall` 的 **流式逐行派发 + 云端双模型异步决策 + 1ms 本地指令 + 6 段耗时观测** 与 `openJiuwen-ai/computer-use` 的 **跨平台桌面引擎（macOS / Windows / Linux） + DPI 坐标映射 + 剪贴板保护粘贴** 通过 Freefall 原生 v1 WebSocket 协议解耦整合。

---

## 架构总览

```text
┌────────────────────────────────────────────────────────────────────┐
│  Freefall Brain (freefall.server.Hub, 端侧零 GPU)                   │
│  • 逐行流式命令解析器（首行到达即派发执行）                          │
│  • 1ms 本地快指令（scroll / next tab / again 等零模型调用）          │
│  • 云端 Planner + Decision 双模型异步解耦                            │
│  • 6 段耗时观测（obs / net / inf / line / disp / app / fb）          │
└───────────────────────────────┬────────────────────────────────────┘
                                │ 本地 WebSocket (freefall-protocol.v1)
                                ▼
┌────────────────────────────────────────────────────────────────────┐
│  JiuwenFreefallClient (src/freefall_jiuwen/adapter.py, 纯 CPU)      │
│  • ChangeGatedFrameProcessor: 1280px 压缩 + 像素帧差 + 密码框涂黑    │
│  • ElementBridge: 控件 #N 编号 + unchanged 差量 + stale_target 校验  │
│  • ClientSafetyBarrier: Guide 禁操作 + 高危同步确认屏障              │
│  • Preemptive Flush: Esc×2 / 画面漂移立即清空队列并回传 nack         │
│  • HybridRouter: 优先走 CLI/DOM/MCP 结构化快通道，GUI 作为兜底       │
└───────────────────────────────┬────────────────────────────────────┘
                                │ 进程内 Python SDK (单线程亲和执行)
                                ▼
┌────────────────────────────────────────────────────────────────────┐
│  openJiuwen ComputerUseEngine (computer_use.Computer / App)        │
│  • macOS / Windows / Linux(X11) 统一截屏、控件树、DPI 映射、键鼠注入  │
│  • CJK / 多行 / 长文本自动走剪贴板保护式 paste()，避免输入法吞字      │
└────────────────────────────────────────────────────────────────────┘
```

---

## 目录结构

| 文件 | 职责 |
| :--- | :--- |
| `src/freefall_jiuwen/protocol.py` | 严格符合 `freefall-protocol.v1.json` 的信封构建与 13 字节媒体帧头编解码 |
| `src/freefall_jiuwen/keys.py` | Freefall 键位（如 `delete`=退格、`cmd`）到 openJiuwen 规范键位的三端映射 |
| `src/freefall_jiuwen/frames.py` | 纯 CPU 变化门控抽帧、密码区黑块脱敏、重复动画过滤与源/帧坐标双向换算 |
| `src/freefall_jiuwen/elements.py` | openJiuwen 观察结果 → Freefall `ax.elements` 映射、`unchanged` 压缩与 `stale_target` 预校验 |
| `src/freefall_jiuwen/safety.py` | 客户端纵深防御安全屏障（Guide 硬拒绝、危险 Shell 拦截、高危目标确认策略） |
| `src/freefall_jiuwen/engine.py` | `DesktopEngine` 抽象、`OpenJiuwenEngine` 真实 SDK 封装（含 CJK 粘贴路由）与 `SimulatedEngine` |
| `src/freefall_jiuwen/adapter.py` | `JiuwenFreefallClient` 异步 WebSocket 适配器（自适应帧率推流 + 顺序派发 + 抢占清空） |
| `src/freefall_jiuwen/hybrid.py` | `HybridRouter`（结构化路由优先，未命中自动回落 GUI 流式通道） |
| `src/freefall_jiuwen/cli.py` | 统一命令行入口 `freefall-jiuwen`（`run` / `client` / `doctor`） |
| `tests/` | 单元测试 + 连接真实 Freefall Brain 的端到端 WebSocket 集成测试 |

---

## 快速开始

### 1. 环境检查与无桌面仿真演示（当前已验证通过）

```bash
cd /home/antigravity/freefall-jiuwen
.venv/bin/freefall-jiuwen doctor

# 离线仿真演练（无需 API Key、无需图形桌面）
.venv/bin/freefall-jiuwen run \
  --engine simulated \
  --provider fake:demo \
  --decider local \
  --mode dry-run \
  --target-app DemoApp \
  --text "show me a dry run" \
  -v
```

### 2. 在真实桌面机上部署（Windows / macOS / Linux）

在目标桌面机上构建 openJiuwen 本机原生驱动并授予权限：

```bash
cd third_party/openjiuwen-computer-use
../../.venv/bin/computer-use-build
../../.venv/bin/computer-use-permissions
```

配置任意云端大模型 Key 后启动（推荐**云端快慢双模型异步**：高速 VLM 做 Planner + 快速 Decision 模型做边界判断）：

```bash
# 示例 A：OpenAI 云端双模型（Planner + Decisions API）
export OPENAI_API_KEY="sk-..."
.venv/bin/freefall-jiuwen run \
  --engine jiuwen \
  --provider openai:gpt-6-luna \
  --decider openai-decisions \
  --mode background \
  --target-app "Excel" \
  --confirm-policy prompt

# 示例 B：Anthropic / Gemini / DeepSeek / OpenRouter / 任意 OpenAI 兼容接口
export GEMINI_API_KEY="..."
.venv/bin/freefall-jiuwen run \
  --engine jiuwen \
  --provider gemini:gemini-3.1-flash-lite \
  --decider gemini-decision \
  --mode drive --drive-consent \
  --confirm-policy prompt
```

### 3. 连接已运行的外部 Freefall Brain

```bash
# 终端 1：单独启动 Freefall Brain
.venv/bin/freefall serve --provider anthropic:claude-haiku-5-5 --decider local

# 终端 2：以 openJiuwen 作为跨平台执行端接入
.venv/bin/freefall-jiuwen client \
  --url ws://127.0.0.1:8765/v1/session \
  --engine jiuwen \
  --mode background \
  --target-app "Chrome"
```

### 4. 在代码中组合使用 `HybridRouter`（结构化优先 + GUI 兜底）

```python
from freefall_jiuwen import AdapterConfig, HybridRouter, JiuwenFreefallClient, OpenJiuwenEngine

engine = OpenJiuwenEngine()
cfg = AdapterConfig(ws_url="ws://127.0.0.1:8765/v1/session", mode="background", target_app="Excel")

async with JiuwenFreefallClient(engine, cfg) as client:
    router = HybridRouter(gui_client=client)
    # 优先走本地 CLI / DOM / MCP 结构化快路径
    router.register("list_downloads", r"列出下载目录", lambda req, m: ...)
    # 未命中则自动走 Freefall × openJiuwen 流式 GUI 通道
    result = await router.execute("把采购单金额 1286 填进表格并保存草稿")
```

---

## 运行测试

```bash
.venv/bin/pytest -v
```
