# MCPOrb 事实清单（初稿，待逐条校正）

规则：只有本文件里的 `claim:` 条目可以被回复草稿引用；价格、性能数字、客户案例、benchmark 一律不写。
草稿中的 `claim_refs` 必须是下面的 id 之一。来源均为本机产品仓库与营销文档，未经线上再次核对。

## claim: single-file
- 事实: 一个 Orb 文件同时包含知识、索引与运行时；不需要 npm install、Docker 或外部数据库。
- 来源: MCPOrb/README.md 开头与 Features 表（Single-file portable Orb）。

## claim: local-zero-upload
- 事实: Orb 完全在设备端运行，不上传数据、不依赖云服务、无 telemetry。
- 来源: MCPOrb/README.md Features 表（Zero-trust local execution）。

## claim: multi-strategy-search
- 事实: 内置 BM25 / TF-IDF / Trigram / Vector / Hybrid 多种检索策略，不调用外部检索服务。
- 来源: MCPOrb/README.md Features 表（Multi-strategy search）。

## claim: mcp-native
- 事实: 通过 stdio JSON-RPC 暴露标准 MCP 工具 `search_knowledge`，可供 Claude Desktop、Cursor、VS Code 等 MCP 客户端调用。
- 来源: MCPOrb/README.md 开头与 Features 表（MCP-native）。

## claim: inspectable-ui
- 事实: 内置本地 Web UI（带 token 的 127.0.0.1 地址），可查看每篇文档、分块、来源与检索结果；也可启用 Streamable HTTP 端点。
- 来源: MCPOrb/README.md 开头与 Features 表（Local Web UI）。

## claim: encrypted-orb
- 事实: Orb 支持可选的 AES 加密与访问密码，用于分发敏感知识包。
- 来源: MCPOrb/README.md Features 表（Password-gated + encrypted）。

## claim: cross-platform
- 事实: 运行时支持 Apple Silicon、Linux（Ubuntu 20.04+ / Debian）与 Windows x64。
- 来源: MCPOrb/README.md Features 表（Cross-platform runtime）。

## claim: builder-app
- 事实: 提供 Builder 桌面 App 用来构建/打包 Orb，并可通过 mcporb.store 获取预制 Orb 与试用许可。
- 来源: MCPOrb/README.md 开头说明与营销计划中的产品事实记录（MCPOrb.ai / mcporb.store）。
