<div align="center">

# 抖音沉淀工具

**把你亲自勾选的抖音和小红书收藏，沉淀成 Obsidian 里可溯源的来源笔记。**<br>
基于 [抖库 Dou-wiki](https://github.com/WYgao29/Dou-wiki) 改造，在你的 Mac 上本地转写，由你的 AI 助手通过 MCP 逐条整理。<br>
v0.4.1 起，勾选的小红书视频和图文也能处理。

[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.12%20%7C%203.13-blue.svg)](pyproject.toml)
[![MCP](https://img.shields.io/badge/MCP-STDIO%20server-8A2BE2.svg)](#接入-ai-助手)
[![Platform](https://img.shields.io/badge/platform-macOS%20·%20Apple%20Silicon-lightgrey.svg)](#环境要求)
[![Fork of Dou-wiki](https://img.shields.io/badge/fork%20of-Dou--wiki-orange.svg)](https://github.com/WYgao29/Dou-wiki)

</div>

> **English summary.** A personal-study fork of [Dou-wiki](https://github.com/WYgao29/Dou-wiki) (MIT, © 2026 WYgao29). It lets you tick videos in *your own* Douyin favorites from an Obsidian checklist, then transcribes them locally and writes one source note per video into your Obsidian vault, with batch undo. Since v0.4.1 it does the same for your own Xiaohongshu (rednote) favorites, both videos and image notes. It only processes content you saved yourself, never bypasses captchas or rate limits (it pauses and hands control back to you), and restricts network access to an explicit domain allowlist. Both platforms' terms of service prohibit unauthorized automated reading, so your account may be restricted; use it at your own risk and respect copyright law. The rest of this README is in Chinese.

## 目录

[为什么](#为什么) · [使用声明](#使用声明) · [功能](#功能) · [工作流程](#工作流程) · [生成什么](#生成什么) · [快速开始](#快速开始) · [接入 AI 助手](#接入-ai-助手) · [日常使用](#日常使用) · [小红书收藏](#小红书收藏) · [升级和退回](#升级和退回) · [安全设计](#安全设计) · [常见问题](#常见问题) · [和上游的关系](#和上游的关系) · [路线图](#路线图) · [参与贡献](#参与贡献) · [许可证](#许可证)

## 为什么

抖音和小红书的收藏夹里攒了很多「以后再看」的教程和经验，但它们困在 App 里：搜不到、引用不了，也很难和自己的笔记连起来。

[Dou-wiki](https://github.com/WYgao29/Dou-wiki) 已经解决了「在本地把抖音作品转成文字」的问题。这个改造版专注一件事：**从你自己的收藏里挑选，逐条沉淀成 Obsidian 来源笔记**，而且每一步都可控：

- **你来挑**：工具只列出清单，你在 Obsidian 里打勾，没勾的不会处理。
- **AI 来整理**：转写在本机完成，只把文字交给你正在用的 AI 助手，由它校对错字、写要点和摘录。
- **随时能撤**：每一批都会生成报告；不满意可以整批撤销，文件移进 `.trash/`，不会直接删除。

## 使用声明

- **仅用于个人学习和笔记整理。** 工具只读取你登录的账号里**你自己的收藏**，而且必须由你在清单里逐条勾选后才会处理。
- **使用前请先了解账号风险。** 抖音和小红书的用户协议都禁止未经许可的自动读取。放慢速度、只供自用都不能消除违约，账号可能被限制或关闭。建议先用不重要的小号试。
- **请遵守平台协议和相关版权法律。** 转写和整理出的内容只供你个人使用，不要公开传播或用于商业用途。使用本工具产生的风险由你自行承担。
- **不提供绕过验证码、滑块或频率限制的能力。** 遇到登录过期、验证或 429 时，工具会立即暂停整批任务，等你在手机上处理好再继续，不会自动重试。
- 本项目和抖音、字节跳动、小红书没有任何关系。

## 功能

| | 功能 | 说明 |
|---|---|---|
| ☑️ | **Obsidian 勾选清单** | 清点你的收藏，生成 `抖音待选清单.md`：标题、作者、时长或图片张数、原链接。重新清点只追加新条目，已有的行、勾选状态和你写的 `// 备注` 都不会被覆盖。 |
| 📕 | **小红书收藏** | 读取你在 rednote 网页版的收藏，生成 `小红书待选清单.md`；勾选后逐条处理：保存作者正文，视频在本机转写，图文按原顺序逐张识别文字。三种内容在笔记里分开放。见[小红书收藏](#小红书收藏)。 |
| 📦 | **批次导入** | 把勾选的作品组成一批，逐条下载、转写、提交；两条之间随机间隔（抖音 2–5 秒，小红书打开网页至少隔 8–15 秒）。每批最多 20 条，只处理一个平台。中断或暂停后可以从断点继续。 |
| 🎙️ | **本地转写** | 沿用上游的 Qwen3-ASR（Apple Silicon / MLX）和 OCR；视频按句子自动分段，图文把 OCR 断行接回成段落。原视频不会上传给任何模型。 |
| 📝 | **来源笔记** | 每个作品一篇笔记，包含一句话总结、要点、做法与工具、原文片段（视频带时间戳）、完整逐字稿，以及留给你自己的「我的备注」。图文作品的图片作为附件保存。 |
| ✅ | **提交前质量检查** | AI 助手提交时，工具会检查要点数量、摘录是否逐字来自逐字稿等；不合格就拒绝并说明原因，不允许靠删减内容绕过检查。 |
| 📋 | **批次报告** | 每批结束生成一份报告：建议优先抽查的笔记、需要你处理的问题、跳过的作品、校对时删掉的段落。 |
| ↩️ | **整批撤销** | 先预览要移走的文件和确认码，确认后把笔记和附件移进 `.trash/<操作说明> 日期/`，可以手动恢复。 |
| 🛡️ | **Vault 保护** | 列在保护名单里的 Vault 一律拒绝写入；状态库、临时媒体和专用浏览器目录都必须在 Vault 外。 |
| 🌐 | **出站域名白名单** | 抖音和小红书各有一份白名单，互不相通；专用浏览器和媒体下载只能访问名单里的域名，遥测域名一律拒绝；每次放行或拒绝都按域名计数记进日志，方便事后人工检查。 |

## 工作流程

```mermaid
flowchart LR
  F[你的抖音收藏] -- refresh_favorites --> C[Obsidian<br/>抖音待选清单.md]
  C -- 你在 Obsidian 里勾选 --> B[start_selected_batch<br/>组成一批]
  B --> L[本机：下载 + 转写<br/>Qwen3-ASR / OCR]
  L -- 只交文字 --> A[你的 AI 助手<br/>校对 + 写要点和摘录]
  A -- submit_import_source --> N[(05 知识库/10-原始资料/抖音<br/>来源笔记 + 附件)]
  N --> R[批次报告]
  R -. 不满意 .-> U[undo_batch<br/>移进 .trash/]
```

小红书的流程相同，清单是 `小红书待选清单.md`，笔记写进 `05 知识库/10-原始资料/小红书`。

遇到登录过期、验证码或频率限制时，整批暂停在当前位置。你在手机上处理好以后，让助手调用 `resume_import_batch` 继续。

## 生成什么

### 1. 勾选清单（`00 收件箱/抖音待选清单.md`）

```markdown
# 抖音待选清单
> 更新于 2026-12-01 21:40 · 共 2 条 …
> 勾选想沉淀的，然后回 Codex 说「处理已勾选的」

## 2026-12-01 清点（2 条）
- [x] 🆕 示例：三分钟看懂复利 · @示例作者 · 3:12 · [▶](<https://www.douyin.com/video/7000000000000000001>) // 想看后半段的公式 ^dy7000000000000000001
- [ ] 🆕 🖼 示例：书单分享 · @另一位作者 · 6 张图 · [▶](<https://www.douyin.com/note/7000000000000000002>) ^dy7000000000000000002
```

导入后，对应的行会标上 `✅ 已入库`，并链接到生成的笔记；不可用或失败的作品会标出原因。

### 2. 来源笔记（`05 知识库/10-原始资料/抖音/`）

frontmatter 记录 `type: source`、平台、原链接、作品 ID、作者、采集日期、时长、`topics`（从 `05 知识库/20-主题研究/` 里的主题页文件名中选择）和 `status`（`待归类`，或需要人工看一眼时标为 `待核对`）。正文结构：

```text
# 标题
## 一句话总结
## 要点                     3–7 条
## 做法与工具               没有就写「无」
## 带时间戳的原文片段       视频；图文为「原文摘录」
## 完整逐字稿               校对后的全文
## 我的备注                 留给你自己写
```

小红书笔记写进 `05 知识库/10-原始资料/小红书/`，作品 ID 同样放在 `video_id`。正文结构多一节「作者正文」，图文没有逐字稿，改为「图片文字」：

```text
## 作者正文                 作者写的原文，助手不能修改
## 完整逐字稿               只有视频有
## 图片文字                 只有图文有，按「第 1 张 / 共 5 张」分开
```

没识别出文字、或识别把握低的图片会在那一张下面标「待复核」。

### 3. 批次报告（`00 收件箱/抖音批次报告 <批次号>.md` 或 `小红书批次报告 <批次号>.md`）

列出本批的处理结果：👀 建议优先抽查、⚠️ 需要你处理、已跳过、校对删除的段落、来源笔记清单。报告末尾附有撤销本批的说法。

## 快速开始

### 环境要求

- macOS；本地转写需要 Apple Silicon（MLX）
- Python 3.12–3.13、[`uv`](https://github.com/astral-sh/uv)、`ffmpeg`
- [Obsidian](https://obsidian.md/)，以及一个支持 STDIO MCP 的 AI 助手（例如 Codex）
- 建议先准备一个**测试 Vault**，确认效果后再用于正式 Vault

### 1. 安装

```bash
git clone https://github.com/171717Kevin/douyin-sediment-public.git douyin-sediment
cd douyin-sediment
uv sync --locked --extra dev --extra asr --extra ocr --extra mlx
uv run --no-sync python -m playwright install chromium
```

### 2. 下载语音模型（只需一次，之后转写全程离线）

```bash
uv run --no-sync hf download mlx-community/Qwen3-ASR-1.7B-bf16 --revision e1f6c266914abc5a46e8756e02580f834a6cf8a7 --include '*.safetensors' --include '*.json' --include '*.txt'
uv run --no-sync hf download mlx-community/silero-vad --revision 7bc17f22d3c0451bd3a6cd71e759b009271ff49a --include '*.safetensors' --include '*.json' --include '*.txt'
uv run --no-sync hf download mlx-community/Qwen3-ForcedAligner-0.6B-8bit --revision 0e1a68e91d815300c7c9754b2a7639378b23db15 --include '*.safetensors' --include '*.json' --include '*.txt'
```

需要镜像时设置 `HF_ENDPOINT`。

### 3. 准备 Vault 和配置

在 Vault 里建好默认目录（目前还不能配置）：

```text
<Vault>/
├── 00 收件箱/                      # 清单和批次报告
├── 05 知识库/10-原始资料/抖音/      # 来源笔记和「附件/<作品ID>/」
├── 05 知识库/10-原始资料/小红书/    # 同上，用小红书时需要
├── 05 知识库/20-主题研究/           # 你的主题页，只读取文件名
└── .trash/                         # 撤销时移入
```

写一个配置文件（例如 `~/douyin-sediment/config.toml`，放在 Vault 外），最少只需要指定 Vault：

```toml
vault_path = "/绝对路径/测试 Vault"
```

其他配置项（转写、OCR 等）和上游相同，见 [Dou-wiki 文档](https://github.com/WYgao29/Dou-wiki/tree/main/docs)。

### 4. 环境变量

| 变量 | 必填 | 用途 |
|---|---|---|
| `DOUYIN_WIKI_CONFIG` | 是 | 上一步的配置文件路径 |
| `DOUYIN_SEDIMENT_STATE` | 是 | 状态目录（状态库、批次暂存、出站日志），必须在 Vault 外 |
| `DOUYIN_SEDIMENT_PROTECTED_VAULTS` | 是 | 绝不能写入的 Vault 路径列表，例如你的正式 Vault |
| `DOUYIN_WIKI_BROWSER_PROFILE` | 建议 | 专用浏览器配置目录，必须在 Vault 外；不要用日常的 Chrome 配置 |
| `DOUYIN_SEDIMENT_XHS_PROFILE` | 用小红书时必填 | 小红书专用浏览器目录。没有默认值；必须在 Vault 外，不能和抖音的浏览器目录或状态目录相同、互相包含 |
| `DOUYIN_SEDIMENT_ALLOWED_TARGET` | 否 | 正式使用时，允许写入的那**一个**受保护 Vault；它必须同时在保护名单里 |
| `DOUYIN_SEDIMENT_INVENTORY_LIMIT` | 否 | 每次清点最多读取多少条收藏，默认 100，两个平台共用。小红书按新增条数计算，读完当前一页才停，所以可能略多 |

> 把正式 Vault 放进保护名单后，开发和测试时都写不进去。只有同时设置 `DOUYIN_SEDIMENT_ALLOWED_TARGET` 指向它，才允许写入，而且状态目录和浏览器目录仍然必须在它外面。

### 5. 扫码登录

先在终端里 `export` 上面的环境变量（至少前三个），再运行：

```bash
uv run --no-sync python -m douyin_wiki.sediment_auth login
```

工具会打开专用浏览器显示二维码，用手机抖音扫码即可。退出登录用 `logout`。登录过程不会创建或修改任何 Vault。

## 接入 AI 助手

在助手里注册 STDIO MCP 服务。以 Codex 的 `config.toml` 为例（其他客户端写法类似）：

```toml
[mcp_servers.sediment]
command = "/绝对路径/douyin-sediment/.venv/bin/python"
args = ["-B", "-m", "douyin_wiki.sediment_mcp"]
startup_timeout_sec = 30
# Codex 默认 60 秒就放弃等待，长视频转写不完，必须调大
tool_timeout_sec = 1800

[mcp_servers.sediment.env]
DOUYIN_WIKI_CONFIG = "/绝对路径/config.toml"
DOUYIN_SEDIMENT_STATE = "/绝对路径/Vault 外的状态目录"
DOUYIN_WIKI_BROWSER_PROFILE = "/绝对路径/专用浏览器目录"
DOUYIN_SEDIMENT_PROTECTED_VAULTS = "/绝对路径/正式 Vault"
# 只在使用小红书时需要
DOUYIN_SEDIMENT_XHS_PROFILE = "/绝对路径/小红书专用浏览器目录"

# 撤销会把文件移出 Vault，建议每次都由你手动批准
[mcp_servers.sediment.tools.undo_batch]
approval_mode = "prompt"
```

服务提供 10 个工具：

| 工具 | 作用 |
|---|---|
| `refresh_favorites` | 清点抖音收藏，更新勾选清单 |
| `refresh_xiaohongshu_favorites` | 清点小红书收藏，更新小红书勾选清单 |
| `continue_xiaohongshu_refresh` | 你明确说「继续」后，接着清点小红书，或解除暂停 |
| `start_selected_batch` | 把一个平台清单里已勾选、未入库的作品组成一批；可以指定平台 |
| `get_import_batch` | 查看批次状态 |
| `get_import_context` | 取下一条作品的文字、元数据和你的备注（会自动等待随机间隔） |
| `submit_import_source` | 提交校对、要点、摘录等，生成来源笔记 |
| `resume_import_batch` | 你处理好登录或验证后，继续暂停的批次 |
| `prepare_batch_undo` | 预览撤销范围，返回确认码 |
| `undo_batch` | 凭确认码把本批笔记和附件移进 `.trash/` |

服务启动时会先检查配置。路径缺失、状态目录在 Vault 里、目标 Vault 在保护名单里等情况，都会直接报错，不会启动。

## 日常使用

1. 对助手说「刷新收藏清单」→ 打开 Obsidian 里的 `抖音待选清单.md`，勾选想沉淀的作品，需要时在行尾写 `// 备注`。
2. 对助手说「处理已勾选的」→ 助手逐条取文字、校对、写要点，并提交笔记。
3. 如果中途暂停（登录、验证码、429），先在手机上处理好，再对助手说「继续」。
4. 批次结束后，按报告里「👀 建议优先抽查」的顺序检查笔记。
5. 不满意的话，对助手说「撤销批次 <批次号>」，确认范围后再撤销。
6. 笔记积累到一定数量后，主题整合由你另外发起，本工具只负责写来源笔记。

## 小红书收藏

> 目前只支持 rednote 网页版（`www.rednote.com`），并且只在境外网络下做过小规模试用。

1. 设置 `DOUYIN_SEDIMENT_XHS_PROFILE`，指向一个空白目录，然后在终端运行：

   ```bash
   uv run --no-sync python -m douyin_wiki.sediment_auth login --platform xiaohongshu
   ```

   在弹出的浏览器里依次点「登录」→「使用手机号或扫码登录」→「二维码」，用小红书 App 扫码。封面、头像显示空白是正常的，浏览器里没有放行图片域名。同一个账号在别的网页端登录时，可能会互相踢下线。
2. 对助手说「刷新小红书收藏清单」，然后在 `00 收件箱/小红书待选清单.md` 里勾选。
3. 收藏较多或中途暂停时，清单顶部会写明读了多少条、为什么停下。处理好以后说「继续刷新小红书清单」。
4. 对助手说「处理已勾选的小红书」。每批只处理一个平台：只说「处理已勾选的」时先处理抖音，抖音没有待处理的才处理小红书，另一边的勾选会保留。
5. 退出登录用 `logout --platform xiaohongshu`，不影响抖音的登录和两份清单。

处理时可能遇到的提示：

| 提示 | 意思和做法 |
|---|---|
| 访问链接已过期 | 小红书的笔记要带临时令牌才能打开，令牌会过期。勾选都保留，先说「刷新小红书收藏清单」，刷新完再说「继续」 |
| 登录失效、安全验证、访问频率限制 | 工具已停止访问，也不会自己重试。按提示重新登录，或在手机 App 里确认账号状态后再说「继续」 |
| 连续两条笔记打不开 | 可能是笔记失效，也可能是账号受限，所以先停下。请在手机 App 里看看这几条，再说「继续」 |
| ⚠️ 不可用 | 笔记已删除或看不到。如果 App 里还能打开，删掉清单那一行的「⚠️ 不可用 · 」就能重新处理 |

网页没有给出时长或图片张数时，清单写「时长未知」或「张数未知」。

## 升级和退回

- **从 v0.4.0 升级**：状态库结构没有变，不需要转换数据。先停掉工具，备份整个状态目录，更新代码后重新运行 `uv sync`；再建好 `05 知识库/10-原始资料/小红书/`，并给 Codex 配置加上 `tool_timeout_sec = 1800`（见[接入 AI 助手](#接入-ai-助手)）。
- **退回 v0.4.0**：先处理完或撤销还没完成的小红书批次。v0.4.0 不认识小红书的导入记录，不能继续处理或撤销这些批次；已经写进 Vault 的笔记不受影响。
- **从 v0.3 升级**：第一次启动时，工具会先备份状态库，再升级旧数据。抖音清单、勾选、备注和旧批次都不变，旧批次可以继续处理和撤销。升级失败时会尝试自动恢复；如果提示「自动恢复没有成功」，请停止使用，并保留提示里写的备份文件。
- **退回 v0.3**：备份文件是状态目录里的 `backup-v0.3-<日期时间>.sqlite3`。先停掉工具，用它替换 `state.sqlite3`，再启动旧版本。**不要让 v0.3 直接使用升级后的状态库**：它不会报版本错误，但数据结构已经不同。备份之后新增的导入记录不在备份里。

## 安全设计

- **只用测试 Vault 起步**：保护名单 + 唯一允许目标的双重设计，防止开发或误操作时写进正式 Vault。
- **数据不进 Vault**：状态库、临时媒体和浏览器会话都放在 Vault 外；临时媒体处理完就清除。
- **专用浏览器**：两个平台各用一个独立的 Playwright 配置目录，不读取你日常使用的 Chrome。
- **出站白名单**：浏览器页面只能经由本机代理访问逐个审查过的域名，抖音媒体只能从抖音的 CDN 下载，而且只走 HTTPS。小红书的浏览器只放行 4 个主机；图片和视频由工具单独下载，只允许 `sns-web-i<编号>.rednotecdn.com` 和 `sns-v<编号>.rednotecdn.com`，不带登录信息。
- **不绕过风控**：遇到验证码或限流就暂停，不自动重试；清点和导入都带随机间隔。
- **令牌不进 Vault**：小红书的临时访问令牌只存在状态目录里，不写进清单、笔记、日志，也不交给 AI 助手。
- **外部文字只当内容**：标题、正文和图片文字里的链接、标签、标题符号和类似指令的句子都按普通文字写入（列表保留列表样式），并提醒助手不要照做。
- **撤销可恢复**：撤销只移动文件，不删除；对同一批重复撤销不会再移动任何文件。
- **备注不外泄进笔记**：你在清单里写的备注只给助手作理解参考，不会被原样写进来源笔记。

## 常见问题

<details><summary><b>需要 OpenAI / Anthropic 的 API 密钥吗？</b></summary>

不需要。工具不保存任何模型密钥。校对和整理由调用它的 AI 助手用自己的模型完成。
</details>

<details><summary><b>我的视频会被上传吗？</b></summary>

不会。媒体在你的 Mac 上下载和转写，只有文字交给 AI 助手；临时媒体处理完就清除。
</details>

<details><summary><b>能处理别人的主页、合集或随便一个链接吗？</b></summary>

这个改造版只处理你自己收藏里、并且由你勾选过的作品。处理博主主页、合集或分享链接是上游 Dou-wiki 的功能（`douyin_wiki.mcp_server`），本仓库原样保留，但不在本 README 的范围内。
</details>

<details><summary><b>遇到「需要验证」或 429 怎么办？</b></summary>

停下来，不要反复重试。用手机打开对应的 App 确认账号状态、完成验证，过一段时间后再让助手继续。频繁触发说明节奏太快，可以减小 `DOUYIN_SEDIMENT_INVENTORY_LIMIT` 或分多批处理。
</details>

<details><summary><b>小红书清单里的链接打不开怎么办？</b></summary>

用手机上的小红书 App 打开。在电脑浏览器里打开时，网页会要求扫码登录，没登录就看不到内容。清单里的链接只有笔记地址，不带临时访问令牌，这是为了不把令牌写进 Vault。
</details>

<details><summary><b>能改目录结构吗？</b></summary>

目前目录是固定的（见[准备 Vault 和配置](#3-准备-vault-和配置)），可配置目录已列入路线图。
</details>

<details><summary><b>只支持 macOS 吗？</b></summary>

本地转写依赖 Apple Silicon 上的 MLX，所以目前只支持 Apple Silicon 的 Mac。
</details>

## 和上游的关系

- 本仓库的历史 = Dou-wiki 上游基线 `4833018` + 本项目的改造提交。
- 新增的模块：`sediment_mcp.py`、`sediment_auth.py`、`sediment_guard.py`、`import_batch.py`、`import_undo.py`、`inbox.py`、`inbox_render.py`、`source_writer.py`、`media_stage.py`、`adapters/egress.py`、`adapters/egress_proxy.py`、`adapters/field_probe.py`；v0.4.0 起又新增 `sediment_platforms.py`、`sediment_state.py`、`sediment_mcp_upgrade.py`、`xhs_*.py` 和 `adapters/xiaohongshu_*.py`。
- 上游原有的功能、文档（`docs/`）、脚本（`scripts/`）和 `douyin-wiki` / `douyin-wiki-mcp` 命令都保留不变，用法见 [Dou-wiki 的 README](https://github.com/WYgao29/Dou-wiki#readme)。

## 路线图

- [ ] Vault 目录可配置
- [ ] 英文文档
- [ ] 一个用假数据演示完整流程的示例 Vault
- [ ] CI 自动化测试

## 参与贡献

欢迎提交 Issue 和 PR。开始前请先阅读 [AGENTS.md](AGENTS.md)，尤其是「不写私人信息」和「不绕过平台限制」两条。

```bash
uv run pytest        # 浏览器相关测试需要先安装 Playwright 的 Chromium
uv run ruff check .
```

## 许可证

[MIT](LICENSE)。原作品 © 2026 WYgao29，改造部分 © 2026 KevinLi2004628。

本项目不分发模型权重，权重遵循各自上游的许可：[Qwen3-ASR](https://github.com/QwenLM/Qwen3-ASR) / ForcedAligner（Apache-2.0）、[Silero VAD](https://github.com/snakers4/silero-vad)（MIT）、[RapidOCR](https://github.com/RapidAI/RapidOCR)。
