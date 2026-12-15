# 第三方许可证包（LICENSES）

生成时间：`2026-12-16T01:35:01+08:00`
包数量：**41**（不含 pip；pip 不随 exe 分发）

本目录由 `tools/generate_license_bundle.py` 从本机 `.venv` 生成。
每份 `<包名>-<版本>.txt` 含：SPDX 标识、元数据声明、许可证来源与 SHA256、许可证全文。
`index.json` 为机器可读索引，根目录 `SBOM.cdx.json` 为 CycloneDX 1.5 SBOM。

## 重要口径

- **源码仓库**只含项目原创代码与 Apache-2.0 许可证。
- **Release 单文件 exe** 内含 CPython 与本目录所列 Python 包；分发 exe 时须同时附带 `LICENSE`、`THIRD_PARTY_NOTICES.md`、`LICENSES/` 与 `SBOM.cdx.json`。
- KVRT、Node.js、卡巴斯基完整版安装器**不随包分发**，不进入本目录。

## 本机环境与 lock 的漂移

无版本漂移。

## 已核实的上游元数据冲突

- `proxy_tools 0.1.0`：PyPI 元数据写 MIT，上游仓库 `LICENSE.txt` 正文为 BSD-2-Clause；本包按正文收录并保留冲突说明。
