# PowerFocus · 电脑算力调度中心

[![CI](https://github.com/yang-yi-star/PowerFocus/actions/workflows/ci.yml/badge.svg)](https://github.com/yang-yi-star/PowerFocus/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/yang-yi-star/PowerFocus?label=latest%20release)](https://github.com/yang-yi-star/PowerFocus/releases)
[![License](https://img.shields.io/github/license/yang-yi-star/PowerFocus)](LICENSE)
[![Platform](https://img.shields.io/badge/platform-Windows%2010%20%2F%2011-0078D4)](#快速开始从源码运行)

[English README](README_EN.md) · [MCP 接入](mcp/README.md) · [版本规则](docs/VERSION_POLICY.md) · [更新日志](CHANGELOG.md) · [使用教程](docs/user-guide.md)

一个 Windows 桌面算力调度工具，把「任务管理器 + 调度台 + 对话控制」塞进同一个窗口。
选中任何进程，就能给它让路、提优先级、回收内存、冻结恢复；嫌点来点去麻烦，
也可以直接对输入框说人话，由它翻译成调度指令。另带一条**真实运行的病毒扫描链路**
（可选能力，详见下文「安全扫描」）。

> 诚实定位：这是个人开发者维护的开源项目。**源码仓库**只含项目原创代码（Python / PowerShell / HTML），
> 不包含第三方二进制；**Release 单文件 exe** 由 PyInstaller 打包，内含 CPython 与锁文件声明的
> Python 依赖。卡巴斯基 KVRT、Node.js 等外部组件不入仓库、不入 exe，由应用在用户明确同意后
> 从官方源下载到本机。完整边界见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)、
> [LICENSES/](LICENSES/README.md) 与 [SBOM.cdx.json](SBOM.cdx.json)。

## 为什么做它

Windows 上把「跑大模型、打游戏、剪片子」挤在一台机器上时，真正的瓶颈往往不是硬件不够，
而是**没有人在替你做取舍**：Windows 自带的调度只看进程自身需求，不会知道「现在该让
llama-server 先歇一会」。市面上的工具也分得很碎——任务管理器只管看，游戏加速器只管游戏，
内存清理只管内存。PowerFocus 想做的是把这几个动作收进一个面板、一个入口，并且**说人话也能操作**；
顺带把「这套能力能不能被 AI 客户端直接调用」这件事做成标准 MCP 接口
（详见 [mcp/README.md](mcp/README.md)）。与同类工具的定位对比见
[docs/competitive-analysis.md](docs/competitive-analysis.md)。

## 界面预览

下面两张是总览页的实机截图（深色 / 浅色主题，数据为真实采样）：

![界面预览 · 深色主题](docs/images/ui-overview-dark.png)

![界面预览 · 浅色主题](docs/images/ui-overview-light.png)

## 核心特性

- **进程调度**：聚焦三档（温和 / 强制 / 极限）、优先级调整、内存回收、冻结恢复、终止（二次确认）。
- **授权白名单**：首次调度某应用前需加入授权清单，清单外目标一律拒绝；敏感操作需本机令牌。
- **自然语言控制**：中文指令离线规则解析优先，LLM 兜底；敏感命令（授权 / 撤销）永远不经 LLM 生成。
- **场景模式与规则引擎**：游戏 / 工作 / 全力等场景预设一键切换，规则驱动自动调度。
- **模型路由**：本地推理服务与云端 API 双通道，凭据经 DPAPI 加密存储。
- **安全扫描（可选）**：经用户同意后从卡巴斯基官方源下载 KVRT 扫描引擎，应用内验签、真实扫描、
  解析官方报告；支持多引擎识别与适配（详见下文）。

## 安全扫描链路（真实，非模拟）

v0.10 内核起，应用具备应用内病毒扫描能力。这不是模拟出来的演示——全链路实测跑通过，
6,943 个扫描对象是真扫出来的：

1. **下载**：仅从卡巴斯基官方 devbuild latest 通道获取 KVRT（免费专有工具；该通道不是普通消费者下载页），落到应用自身目录。
2. **验签**：纯 Python 调用 `WinVerifyTrust` + SHA256 校验，不依赖外部工具。
3. **同意**：界面必须由用户本人勾选 [KVRT EULA](https://support.kaspersky.com/8530)；后端 `accept_eula` 默认 `false`，未收到 JSON 布尔 `true` 直接 400，不代替用户接受协议。
4. **扫描**：真实调用引擎执行自定义范围或全盘扫描，默认只报告、不删除文件；处置需第二道显式确认。
5. **报告**：解析 KVRT 官方编码报告并落盘，应用内可查看与调度（每日自动扫描可配置）。
6. **多引擎适配**：识别本机已装的 Defender / 卡巴斯基 KES / ESET 等并统一接口；
   「识别 ≠ 可调用」，未经实测的引擎拒绝执行。

边界声明：**KVRT 不随本仓库或安装包分发**；卡巴斯基完整版只下载验签、由用户本人在官方向导安装；
扫描结果仅供参考，不替代专业安全软件（详见[免责声明](#免责声明)）。

## 算力融合（实验特性，默认关闭）

把多台设备的算力按「统一等级」调度，是对「5 / 15 / 100 / 150 取平均、不足补齐、统一算一个级别」
这句话的工程化实现。数学上不新（等价于 water-filling，见 HexGen / Parallax / Prima.cpp / Superfluid），
落成可算账的三步：

1. **统一等级 U = 活跃设备算力均值**。低于 U 的设备记缺口，高于 U 的记盈余，恒有 Σ缺口 ≡ Σ盈余。
   所谓「给不够的补一个平均数」，落地是**把它名下的活交给盈余设备**，不是凭空造出算力。
2. **工作份额 w_i = c_i / Σc**，让各设备同时完工；而不是按 1/n 均分。
3. **入池门槛** `drop_below`（默认 0，建议 0.2 起试）：低于门槛的弱节点先剔除、再重算 U。
   依据是 Prima.cpp 的实测——6 台设备曾比 3 台更慢，因为弱节点变成瓶颈。

已实测到的（2026-12-16，三节点：本机 CPU + 本机 GPU + 一台 Android 手机 CPU）：

- 节点自测速写回 → 均级账本守恒 → 集群网关按 `work_share` 加权派活；
- 12 个真实请求实测分流 **10 / 1 / 1**，理论期望 9.81 / 1.15 / 1.04，偏差均小于 0.5 次；
- 熔断：杀掉一个节点后连续 2 次 502 即熔断，其后请求全部切到存活节点。

**边界（读之前先看这段）：**

- 这是**实验特性，不是产品能力**。网关（`tools/cluster_gateway.py`）与各节点需**手动启动**，
  没有开机自启，关掉终端即停。
- 手机节点靠一条数据线（`adb forward`）接入，**拔线或锁屏后进程被杀即掉线**，手机端不自恢复。
- 上列分数是在本机有无关训练任务占用约 19 GB 内存、系统可用内存仅 783 MB 时测的，
  **只代表当时状态，不代表硬件上限，不得对外引用**。
- llama.cpp RPC 官方自述 “fragile and insecure”，只允许绑回环或内网，不得暴露到公网。
- Termux 下 NPU（HTP / Hexagon）不可用；部分机型 OpenCL 后端会段错误（实测 HONOR 90）。
- Android 安装包与 llama.cpp 安卓预编译包属第三方二进制，**不入仓库**（`tools/phone/` 已忽略）；
  节点表 `cluster-peers.json` 含内网地址，属运行态，同样不入库。

## 架构简图

```
┌────────────────────────────────────────────────────────────┐
│  桌面端 product/v1.00（WebView2 单页控制台，七页导航）          │
│  总览 · 进程 · 场景 · 模型与对话 · 安全态势 · 设置 · 日志        │
└───────────────┬────────────────────────────────────────────┘
                │ HTTP（仅 127.0.0.1，令牌鉴权）
┌───────────────▼────────────────────────────────────────────┐
│  应用服务 app/server.py + security.py（FastAPI / uvicorn）    │
│  组件自检 · 引擎适配 · 模型路由 · 凭据 DPAPI 加密              │
└───────────────┬────────────────────────────────────────────┘
                │ JSON 命令总线（commands/in → done → out）
┌───────────────▼────────────────────────────────────────────┐
│  调度内核 versions/<当前版本>（PowerShell 7）                 │
│  进程调度 · 白名单 · 规则引擎 · 场景 · NL 解析 · 安全扫描模块     │
└────────────────────────────────────────────────────────────┘
```

## 使用文档

下载后怎么用、每个界面是干什么的、常见任务分步教程、故障排查、卸载方法——
都在 [docs/user-guide.md](docs/user-guide.md)（用户手册）里。

## 快速开始（从源码运行）

环境要求：Windows 10 / 11，Python 3.13+（含 pip），PowerShell 7（pwsh），
Microsoft Edge WebView2 Runtime（Win11 自带）。

```powershell
# 1. 克隆仓库
git clone https://github.com/yang-yi-star/PowerFocus.git PowerFocus
cd PowerFocus

# 2. 创建并激活虚拟环境
python -m venv .venv
.\.venv\Scripts\Activate.ps1

# 3. 安装运行依赖（顶层声明 + 完整传递依赖约束）
python -m pip install -r requirements.txt -c requirements.lock.txt

# 4. 配置本机 llama.cpp（只在使用本地模型时需要；私有文件不会提交）
Copy-Item config\inference.example.json config\inference.local.json
# 编辑 inference.local.json 的 llama_cpp.server_exe，或设置 LLAMA_SERVER_EXE

# 5. 运行桌面端（product/v1.00 源码形态）
python product\v1.00\app\main.py
```

打包为独立 exe（可选，完整开发/构建依赖见 `requirements-dev.txt`）：

```powershell
python -m pip install -r requirements-dev.txt
pwsh -NoProfile -File product\v1.00\build\build.ps1 -Clean -ReleaseTag v0.13.0
# 同批产物：独立 EXE、自动更新 ZIP、MCP ZIP、VERSION、SBOM、许可证与 SHA256SUMS.txt
```

### 应用内自动更新（打包 EXE）

- 在「设置 → 关于 → 检查更新」读取固定 GitHub 仓库的最新正式 Release；版本按 SemVer 三段数字比较，旧版本和同版本不会被当成升级。
- 自动安装资产固定为 `PowerFocus-vX.Y.Z-win-x64.zip`。Release 必须提供 GitHub 官方 `sha256` 摘要；下载后还会校验 ZIP 结构、包内清单、EXE 哈希、版本和成套许可证/SBOM。
- 用户确认后，应用先下载并验包，再把任务交给复制到 `%LOCALAPPDATA%\PowerFocus\v0.10\updates` 的独立更新程序。主程序退出后才替换文件，新版健康检查通过才算成功；失败会恢复旧 EXE 与附件并重新启动旧版。
- 更新不覆盖模型、私有推理配置、日志或 PowerShell 内核。旧版备份与 `last-result.json` 保留在上述更新数据目录。
- 源码运行继续用 Git 更新；旧 Release 缺少合格 ZIP 或官方摘要时只提供手动更新。当前 EXE 尚未配置 Authenticode 发布者签名，**SHA-256 完整性校验不等同于厂商签名验证**。

进程级升级与坏新版回滚回归（会构建隔离伪 EXE，只操作指定空目录）：

```powershell
pwsh -NoProfile -File tests\run-tests.ps1 -UpdaterIntegration
```

## 版本机制

- `versions/` 存放调度内核的各历史版本（v0.05 … v0.13），`versions/current.json`
  指向当前生效内核；根目录的 `电脑算力调度中心.ps1` 是跟随该指针的兼容转发壳。
- `product/v1.00/` 是桌面端产品（源码 + 打包 + 安装脚本），当前要求内核 ≥ v0.13。
- 对外发布号、产品目录槽和内核槽分开记录：当前源码对齐 Release `v0.13.0` / 产品槽 `v1.00` /
  内核槽 `v0.13`；应用关于页、EXE 旁 `VERSION.json` 和 MCP 元数据使用同一发布号。
- 变更历史见 [CHANGELOG.md](CHANGELOG.md)；开发日志见 `DEVELOPMENT_LOG.md`。

## 安全模型

- **只监听回环地址**：服务绑定 `127.0.0.1`，不开放局域网，无远程控制。
- **令牌鉴权**：接口需令牌访问，破坏性操作二次确认且需本机 token。
- **白名单动作**：写操作全部走内核白名单动作，后端不允许任意命令透传；
  不操作 PPL 保护的系统进程（lsass、csrss 等）。
- **数据落盘位置**：运行态数据统一写入 `%LOCALAPPDATA%\PowerFocus`，不写 Program Files，
  不写系统目录、注册表、服务或计划任务。
- **第三方组件获取原则**：应用只「提供安装能力」——缺什么先列给用户，用户点头同意后
  由应用进程从官方源下载并验签，绝不预置、绝不静默安装。

## 免责声明

- 本项目的病毒扫描结果**仅供参考**，不能替代专业安全软件的实时防护。
  KVRT 官方条款亦明确该工具「不用于长期持续防护」。
- 破坏性操作（终止进程、施压、清除）天然带风险，操作前请确认目标；
  重要工作请随时保存。
- 本软件按「现状」提供，不附带任何明示或默示的担保。使用风险由使用者自行承担，
  详见 [LICENSE](LICENSE) 的担保免责与责任限制条款。
- 本项目与卡巴斯基、Microsoft、Node.js 基金会等第三方无任何隶属或背书关系；
  各商标归其各自所有者所有。
- **数据流向如实说明**：本地快照（进程/资源数据）仅存于本机 `%LOCALAPPDATA%`，不上传；
  使用云端模型对话时，你的输入内容由**你自己配置的第三方模型服务商**按其隐私政策处理，
  本项目不经手、不存储、不转发该内容。
- 本工具仅限用于**你拥有合法权限的计算机**；不得用于未授权控制或干扰他人的计算机系统。
- 本项目的合规自查记录见 [docs/legal-review.md](docs/legal-review.md)，
  竞品与定位分析见 [docs/competitive-analysis.md](docs/competitive-analysis.md)。

## 参与贡献

欢迎 Issue 与 Pull Request，请先阅读 [CONTRIBUTING.md](CONTRIBUTING.md)。
发现安全漏洞请勿公开提交，按 [SECURITY.md](SECURITY.md) 的渠道报告。
社区行为规范见 [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md)。

## 许可

代码以 [Apache License 2.0](LICENSE) 发布。第三方组件的许可、逐包全文与来源见
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)、[LICENSES/](LICENSES/README.md)；
机器可读清单见 [SBOM.cdx.json](SBOM.cdx.json)。分发单文件 exe 时，这些附件必须一同提供。
