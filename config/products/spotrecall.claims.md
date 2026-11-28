# SpotRecall 事实清单（初稿，待逐条校正）

规则：只有本文件里的 `claim:` 条目可以被回复草稿引用；价格、性能数字、用户数、benchmark 一律不写。
草稿中的 `claim_refs` 必须是下面的 id 之一。来源均为本机产品仓库，未经线上再次核对。

## claim: local-only
- 事实: 页面内容与搜索查询都在设备端处理，不上传；无账号、无云同步、无分析埋点。
- 来源: SpotRecall/README.md 首段与 PRIVACY.md；营销计划中确认的无 analytics 约束。

## claim: keyword-offline
- 事实: 关键词搜索（BM25，支持中日英分词）从安装起即可离线使用，不需要联网或下载模型。
- 来源: SpotRecall/README.md Quick start 与 Architecture 段。

## claim: semantic-on-device
- 事实: 语义搜索使用设备端多语言模型，首次需下载约 135MB 到本地缓存，完成后可完全离线使用；不上传查询。
- 来源: SpotRecall/README.md Quick start（semantic model download）与 Architecture 段。

## claim: recall-closed-pages
- 事实: 可用自然语言描述“之前看过的那页”，从快捷键面板（Cmd/Ctrl+Shift+K）找回已关闭的页面并重新打开。
- 来源: SpotRecall/README.md Quick start；STORE_LISTING.md 的短描述与详细描述。

## claim: auto-tab-cleanup
- 事实: 产品会自动关闭闲置标签页，同时保留页面以便之后召回；商店短描述为 “Auto-closes idle tabs safely”。
- 来源: STORE_LISTING.md 的 Name / Summary / Detailed description。

## claim: cross-lingual
- 事实: 支持英文/日文/简体中文界面；跨语言搜索在设备端翻译查询（Chrome 138+，不支持时静默降级）。
- 来源: SpotRecall/README.md Quick start（cross-lingual search / i18n）。

## claim: offline-build
- 事实: 可将模型打包进安装包（约 155MB）实现完全离线部署；默认包约 22MB，不含模型。
- 来源: SpotRecall/README.md Optional air-gapped / offline build。

## claim: open-source
- 事实: 代码以 AGPL-3.0 开源；Chrome MV3，最低 Chrome/Chromium 116。
- 来源: SpotRecall/README.md 徽章与 STORE_LISTING.md Package 段。
