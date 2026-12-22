# 交接文档：将 `freefall-jiuwen` 合入桌宠热更模块

> **适用目标机器**：`debian-roving-spark`（及后续 Windows / macOS / Linux 桌宠客户端）
> **仓库地址**：`https://github.com/yzcleam/freefall-jiuwen`
> **交接日期**：2026-12-22

---

## 1. 背景与架构决策

为了在**端侧零 GPU**的条件下，把传统“截屏 → 上传 → 等完整回复 → 点一下 → sleep”的阻塞式 Computer Use 升级为类 OpenAI Skydive 的**流式读取 + 异步推理 + 顺序指令**体验，本仓库采用**“留脑换手”**解耦整合方案：

- **上层大脑（Freefall Brain, MIT）**：直接复用 `walidboulanouar/freefall`（`freefall==0.3.0`，验证提交 `67d375713405aab12cea4bc5eadab121d822af71`），获得：
  - 逐行流式命令解析与边生成边派发（首行到达即执行，无需等整段 JSON 结束）；
  - 云端 Planner + Decision 双模型异步解耦（把完成态/风险/计划过期判断剥离给快速决策模型或本地启发式）；
  - 1ms 本地指令直通车（`scroll down`、`next tab`、`again` 等零模型调用）；
  - 6 段耗时可观测打点（`obs / net / inf / line / disp / app / fb`）。
- **底层手脚（openJiuwen ComputerUseEngine, Apache-2.0）**：直接复用 `openJiuwen-ai/computer-use`（`develop` 分支验证提交 `a42ba925ad758566959737faf4af3d5f4f3e957c`），补齐 Freefall 在 Windows / Linux 端的执行短板，提供三端统一截屏、无障碍控件树、DPI/多屏坐标映射以及剪贴板保护式粘贴。
- **中间粘合层（本仓库 `src/freefall_jiuwen/`）**：纯 Python、零端侧 GPU，通过 Freefall 原生 v1 本地 WebSocket 协议（`freefall-protocol.v1.json`）桥接两边，并补齐生产级护栏。

> 协议合规：MIT + Apache-2.0 均无传染性，商用/闭源热更分发安全，保留各自 LICENSE / NOTICE 即可。

---

## 2. 当前已完成与实测状态

### 模块清单

| 文件 | 核心职责 |
| :--- | :--- |
| `src/freefall_jiuwen/protocol.py` | 严格符合 `freefall-protocol.v1.json` 的信封构造、Owner HMAC 双向鉴权、13 字节媒体帧头（`>BdI`）。 |
| `src/freefall_jiuwen/keys.py` | Freefall 键位到 openJiuwen 规范键位的三端映射（已修复 `delete`=`BackSpace`、`forwarddelete`=`Delete` 及修饰键差异）。 |
| `src/freefall_jiuwen/frames.py` | 纯 CPU `ChangeGatedFrameProcessor`：1280px 压缩、编码前密码区黑块涂黑脱敏、像素帧差/重复动画噪音抑制、心跳帧复用缓存、帧/源坐标双向映射。 |
| `src/freefall_jiuwen/elements.py` | `ElementBridge`：openJiuwen 控件树/`VisualIndex` → Freefall `#N` 表（浮层置顶、严格剔除密码控件并导出脱敏框、未变化发 `unchanged: true`），以及动作前 `verify_fresh()` 返回 `stale_target` / `element_disabled`。 |
| `src/freefall_jiuwen/safety.py` | `ClientSafetyBarrier` + `ConfirmPolicy`：客户端纵深防御——`guide` 模式禁一切写操作、`dry-run` 零 OS 输入、拦截危险 Shell（`rm -rf`/`sudo` 等）与不可逆高危按钮（永久删除/确认付款）。 |
| `src/freefall_jiuwen/engine.py` | `OpenJiuwenEngine`（专用单线程亲和调用 openJiuwen 同步 SDK + 中文/多行/长文本自动切剪贴板安全 `paste()`）与无头仿真 `SimulatedEngine`。 |
| `src/freefall_jiuwen/adapter.py` | `JiuwenFreefallClient`：自适应帧率推流（动作后立即强制补帧唤醒 `_settle`）、顺序执行队列、`stale_target` / `Esc×2` 抢占清空（Flush）并回传 `computer.input.nack`、收集 6 段 `clock.report`。 |
| `src/freefall_jiuwen/hybrid.py` | `HybridRouter`：结构化快通道（CLI / DOM / MCP / 编译技能）优先，未命中自动回落 GUI 流式通道。 |
| `src/freefall_jiuwen/cli.py` | `freefall-jiuwen` CLI（`run` / `client` / `doctor`）。 |
| `scripts/bootstrap.sh` | 一键拉取两个上游依赖并解决 `pillow` 版本冲突、安装测试环境的引导脚本。 |

### 验证记录

- `pytest -v`：**14/14 全部通过**（`3.77s`，零警告），包含：
  - 连接真实 `freefall.server.Hub` 的全链路 WebSocket 联调，且线上发出的每一条客户端消息均通过 `freefall-protocol.v1.json` 的 JSON Schema 严格校验；
  - 流式逐行 `#N` 控件执行 + 中文粘贴（`pasted=True`）+ 6 段打点（实测 CPU 本地 `obs ≈ 5.0 ms`、`net ≈ 0.4 ms`、`disp ≈ 5~9 ms`）；
  - 控件位移触发 `stale_target` 立即 Flush 同批次后续指令、高危按钮拦截、`guide` 模式零输入、`scroll down` 1ms 零模型执行、`Esc×2` 中断释放按住键鼠并上报 `nack`、`HybridRouter` 路由分流。

---

## 3. 在 `debian-roving-spark` 上的快速启动与已知坑点

### 一键拉起开发环境

```bash
git clone https://github.com/yzcleam/freefall-jiuwen.git
cd freefall-jiuwen
bash scripts/bootstrap.sh
.venv/bin/pytest -v
.venv/bin/freefall-jiuwen doctor
```

### 3 个必须注意的坑（已踩过并给出解法）

1. **Pillow 版本声明冲突**：
   - `freefall` 锁死 `pillow==13.0.0`，`openjiuwen-computeruse` 声明 `pillow>=12.3,<13`。
   - **已验证解法**：先安装 `freefall`（带入 `pillow==13.0.0`），再用 `uv pip install --no-deps --no-build-isolation -e third_party/openjiuwen-computer-use` 安装 openJiuwen SDK（已写入 `scripts/bootstrap.sh`），运行期完全兼容。
2. **本机原生驱动构建与 Linux 会话限制**：
   - 真机执行 `OpenJiuwenEngine` 前需运行：
     ```bash
     cd third_party/openjiuwen-computer-use
     ../../.venv/bin/computer-use-build
     ../../.venv/bin/computer-use-permissions
     ```
   - Linux 下完整截屏与模拟键鼠需要 **X11 会话** + PyGObject + AT-SPI 2 + D-Bus；Wayland 会话仅支持读取无障碍树和执行 AX 原生动作。
3. **不要绕过 `keys.py` 直接传键位**：
   - Freefall 语法沿用 macOS 习惯（`delete` 表示退格、`forwarddelete` 表示向前删除），而 openJiuwen 使用 `BackSpace` / `Delete`。所有快捷键必须经 `freefall_jiuwen.keys.translate_combo()` 转换。

---

## 4. 合入“桌宠热更”模块的建议改造清单

接下来在 `debian-roving-spark` 上接手时，按以下 5 步即可无痛合入现有桌宠热更体系：

### 第 1 步：分层打包（保持热更包极小）
- **底座层（随客户端安装包/运行环境固化，低频更新）**：Python 运行时 + `freefall` + `openjiuwen-computeruse` 及其本机编译好的原生驱动。
- **热更层（高频下发，仅 ~100KB 纯 Python）**：打包 `src/freefall_jiuwen/` 与自定义 `skills/*.md`、HybridRouter 业务路由脚本。每次热更校验 SHA256 后动态重载该子包即可。

### 第 2 步：对接桌宠主进程生命周期与状态机
- 桌宠启动 Computer Use 模块时，在后台启动内嵌 `freefall.server.Hub`（绑定 `127.0.0.1:0` 随机端口 + 每次启动随机生成 32B `owner_token` 做 HMAC 双向校验，防止本机其他进程蹭调），并拉起 `JiuwenFreefallClient`。
- 将 `JiuwenFreefallClient(..., on_event=...)` 接到桌宠事件总线，映射桌宠动画与气泡状态：
  - `computer.label.updated`: `Listening`（待机）/ `Thinking`（思考动画）/ `Working`（操作中）/ `Waiting for you`（等待确认气泡）/ `Paused`（暂停）
  - `say`: 直接在桌宠气泡中播报/显示简短反馈
  - `task.updated`: 更新任务进度条与完成态通知
  - `clock.report`: 上报端到端 6 段耗时指标（监控云端推理与端侧采集瓶颈）

### 第 3 步：接通桌宠 UI 确认弹窗与物理急停
- **高危确认**：将 `ConfirmPolicy(mode="callback", callback=pet_confirm_dialog)` 绑定到桌宠确认气泡（点击“允许/拒绝”或超时自动拒绝），覆盖 `confirm.request` 和 `ClientSafetyBarrier`。
- **物理打断（待在真机补齐）**：在桌宠客户端挂载全局输入钩子（如 `pynput` / OS 原生 Hook）：
  - 1 秒内双击 `Esc` → 立刻调用 `await client.interrupt(scope="escape")`；
  - `drive` 模式下检测到用户主动移动鼠标/敲键盘 → 立刻调用 `await client.interrupt(scope="user-input")`。

### 第 4 步：挂载 `HybridRouter` 与应用 Skill
- 把桌宠已有的确定性能力（本地文件/命令执行、浏览器 CDP / Playwright、MCP 工具、常用软件快捷脚本）注册到 `HybridRouter`，高优先级命中直接毫秒级返回，只把无 API 的桌面软件操作交给 `JiuwenFreefallClient`。
- 为高频办公软件准备 `skills/<app>.md`（或复用 openJiuwen `computer.document("compile")` 沉淀的方法），通过 `AdapterConfig(memory_text=...)` 或 `OpenJiuwenEngine(skills_dir=...)` 自动经 `memory.set` 注入规划器。

### 第 5 步：热更灰度与回滚保护
- 热更包加载后先用 `engine="simulated"` + `mode="dry-run"` 跑一次 150ms 内部冒烟自检（或 `freefall-jiuwen doctor`），通过后再切换到 `engine="jiuwen"`；
- 默认先走 `mode="background"`（绑定单目标应用，支持 `#N` 控件表与后台不抢前台焦点），用户显式授权后再开放 `mode="drive"`（`drive_consent=True`）；若热更模块异常自动回退上一版本热更包。

---

## 5. 给 `debian-roving-spark` 新会话的直接开工指令

切到 `debian-roving-spark` 后，可直接把下面这段话发给新会话：

> 请先 `git clone https://github.com/yzcleam/freefall-jiuwen.git` 并阅读其中的 `HANDOFF.md` 和 `README.md`。
> 然后检查当前机器上的桌宠项目目录和现有的热更机制（目录结构、manifest 清单格式、模块加载/重载入口、事件总线与弹窗回调），按 `HANDOFF.md` 第 4 节的方案把 `freefall-jiuwen` 合入桌宠热更模块：
> 1. 保持热更包仅包含轻量的 `freefall_jiuwen` 纯 Python 层（底座依赖与热更层分离）；
> 2. 接通桌宠气泡状态（`on_event`）、高危确认回调（`ConfirmPolicy`）和全局双击 `Esc` / 用户接管急停（`client.interrupt`）；
> 3. 保留 `simulated` + `dry-run` 热更冒烟自检，并在本机执行完整测试验证。
