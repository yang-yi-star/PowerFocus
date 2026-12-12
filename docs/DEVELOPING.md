# PowerFocus 开发规范

> 本文件是当前源码、构建与发布契约。历史方案和一次性实测只作证据，不覆盖本文件；
> 每次变更需在 `DEVELOPMENT_LOG.md` 追加可核验记录。示例命令均从仓库根目录执行。

## 1. 定位与硬约束

PowerFocus 是 Windows 单机算力调度控制台：统一管理进程、内存、本地模型和训练任务，
计算本身交给 llama.cpp 等成熟推理引擎。

1. **单模型优先**：当前资源规划以单模型驻留为边界，不虚称多模型并发能力。
2. **参数不跨模型复用**：未命中当前内核 `model-profiles.json` 的模型，禁止直接套用其他模型档位。
3. **单当前内核**：运行、测试和打包都跟随 `versions/current.json`；禁止静默回退旧内核组件。
4. **失败可见、操作可回滚**：dry-run 与 apply 契约必须一致；实测失败要保留原因和恢复路径。

## 2. 当前目录

| 路径 | 角色 | 入库边界 |
|---|---|---|
| `product/v1.00/` | 桌面产品、前端、安装与 PyInstaller 构建 | 源码/配置/文档入库，`dist/`、`build/pyi/` 忽略 |
| `versions/<槽>/` | 各内核槽；当前槽由 `versions/current.json` 指定 | 源码和公开配置入库，运行态忽略 |
| `config/inference.example.json` | 可移植推理配置模板 | 入库，不写开发机路径 |
| `config/inference.local.json` | 本机引擎与默认模型路径 | 忽略，不提交 |
| `mcp/` | 独立 MCP Server 发行物 | 与主应用 Release 同版本 |
| `tools/` | 长期维护工具；`Resolve-InferenceEngine.ps1` 是引擎定位真源 | 入库 |
| `tests/` | 全量本地测试入口与 Python 回归测试 | 入库 |
| `docs/`、`DEVELOPMENT_LOG.md` | 当前规范、历史证据和追加式开发记录 | 入库；历史记录不回写冒充新事实 |
| `archive/`、`out/`、`logs/` | 历史或一次性产物 | 按 `.gitignore` 边界处理 |

内部槽 `product/v1.00`、`versions/v0.13` 不是对外发布号；唯一对外版本是 GitHub Release tag。

## 3. 工具链与推理配置

- Windows 10/11，Python 3.13，PowerShell 7（`pwsh`），Microsoft Edge WebView2 Runtime。
- 项目依赖安装在仓库 `.venv`，版本由 `requirements*.txt` 精确声明；不依赖某台机器的 `D:\Python...`。
- 本机命令被其他运行时劫持时，可先 dot-source `tools/env.ps1`；它只纠正已被接管的命令，不重写系统 PATH。
- llama.cpp 当前实测基线为 **b12032**。本轮没有升级引擎，也没有重测或改写历史模型 profile。

引擎与默认模型路径按以下优先级解析：

1. `LLAMA_SERVER_EXE`、`POWERFOCUS_MODEL_PATH` 环境变量；
2. 本机 `config/inference.local.json`；
3. 公开 `config/inference.example.json` 与 PATH／仓库内可选引擎。

首次配置：

```powershell
Copy-Item config/inference.example.json config/inference.local.json
# 编辑 inference.local.json，填写 llama_cpp.server_exe；实验统一内存模块可另填 default_model_path。
```

显式环境变量指向不存在的文件会直接报错，避免静默退回另一份旧引擎。

## 4. 安装、运行与构建

```powershell
python -m venv .venv
.venv/Scripts/python.exe -m pip install --upgrade pip==26.3.1
.venv/Scripts/python.exe -m pip install -r requirements-dev.txt

# 源码桌面端
.venv/Scripts/python.exe product/v1.00/app/main.py

# 发布元数据与已装依赖一致性
.venv/Scripts/python.exe tools/check_release.py --check-installed

# 当前发布构建；tag 必须与 app/VERSION.json 和 mcp/VERSION.json 一致
pwsh -NoProfile -File product/v1.00/build/build.ps1 -Clean -ReleaseTag v0.13.0
```

构建脚本只打包 `versions/current.json` 指向的组件。指针缺失、组件不全、应用/MCP/tag
不一致或许可证生成失败，均应停止构建。

## 5. 测试与质量门禁

```powershell
# 全量本地验收（含 PowerShell、JSON、Python、前端、MCP 和仓库卫生）
pwsh -NoProfile -File tests/run-tests.ps1

# 快速 Python 回归
.venv/Scripts/python.exe -m pytest tests/py -q
.venv/Scripts/python.exe -m ruff check product/v1.00/app tests/py mcp/powerfocus_mcp app_paths.py tools/check_release.py tools/generate_license_bundle.py tools/build_mcp_package.py tools/scan-gguf.py tools/scan-py-components.py

# 只读环境审计
pwsh -NoProfile -File tools/dev-check.ps1 -Json
```

- 修改 `.ps1`、Python、配置 JSON、前端或构建链后，必须跑相应测试；发版前跑全量。
- CI 使用 `requirements-ci.txt`，不包含 WebView2/.NET 打包依赖；Release 使用完整 lock。
- Starlette 1.10 TestClient 使用 `httpx2`；产品运行时的云端/本地 HTTP 客户端仍是 `httpx`。
- 测试通过只证明对应断言通过，不自动等于真实 UI、全部模型或全部硬件场景已验收。

## 6. 运行态与密钥

- 日志、心跳、锁、回执和命令总线位于当前内核目录或 `%LOCALAPPDATA%/PowerFocus`，不得提交。
- 当前内核 `.auth_token`、`*.token`、`*.secret`、`*.key` 永不入库，不写入命令行或日志。
- `authorized_apps.json`、`scenes.json`、`rules.json` 是公开配置；本机私有覆盖与密钥分开保存。
- MCP 统一使用 `mcp/powerfocus_mcp/server.py`。`v2-archive/mcp-server-legacy.py` 仅为归档，
  不参与新安装，不得作为默认客户端入口。
- 云端凭据由 Windows DPAPI 保护；配置导出必须剥离密钥。

## 7. 版本与发布

1. 按 `docs/VERSION_POLICY.md` 判定 SemVer 段位。
2. 同步 `product/v1.00/app/VERSION.json`、`mcp/VERSION.json`、产品 MANIFEST、CHANGELOG 和版本索引。
3. 跑 `tools/check_release.py`、全量测试和真实健康接口；应用代码变化后必须重打 EXE。
4. 构建后跑 `tools/check_release.py --dist`，记录 EXE/MCP/SBOM 的字节数与 SHA256。
5. tag 与源码 commit 一一对应。Release workflow 在同一 job 内完成测试、构建和附件打包，
   全部成功后才公开 Release；不得恢复 EXE `continue-on-error` 或并行抢先发布。
6. GitHub 推送、tag 和 Release 是独立远端写操作；本地构建成功不代表远端已经发布。

## 8. 提交与排障

- 提交前缀：`feat:` / `fix:` / `docs:` / `chore:` / `refactor:`，说明为什么改。
- 代码变更与 `DEVELOPMENT_LOG.md` 记录保持可追溯；错误结论应当轮更正，不删改历史证据。
- 排障先查开发日志和本机错误库，再查官方文档与最新社区资料；未核实信息不写成事实。
- 网络问题先分型：断网、速度、代理、配置；依赖升级后同时检查声明版本、实装版本和测试结果。
