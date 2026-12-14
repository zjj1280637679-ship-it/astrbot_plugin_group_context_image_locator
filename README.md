<div align="center">

<img src="./logo.png" width="116" height="116" alt="刚才那张图 Logo" />

# 🔎 刚才那张图 (`astrbot_plugin_group_context_image_locator`)

**主代理统一的聊天视觉资产入口：按需取回群聊感知近期原图 (`ctximg:`) + 高清 QQ 用户/群头像 (`qq_avatar:` / `group_avatar:`)，支持看图审查与无损原文件转发**

[![Version](https://img.shields.io/badge/version-v0.3.0-3b82f6?style=flat-square)](https://github.com/zjj1280637679-ship-it/astrbot_plugin_group_context_image_locator)
[![AstrBot](https://img.shields.io/badge/AstrBot-%3E%3D4.26.1-10b981?style=flat-square)](https://github.com/AstrBotDevs/AstrBot)
[![Platform](https://img.shields.io/badge/Platform-aiocqhttp%20%2F%20OneBot%20v11-8b5cf6?style=flat-square)](https://github.com/zjj1280637679-ship-it/astrbot_plugin_group_context_image_locator)
[![LLM Tools](https://img.shields.io/badge/LLM%20Tools-1%20统一入口-f59e0b?style=flat-square)](#核心工作流与统一工具契约)
[![License](https://img.shields.io/badge/License-AGPL--3.0-64748b?style=flat-square)](LICENSE)

</div>

---

## ✨ 为什么要做「刚才那张图」？

开启 AstrBot 原生群聊感知后，AI 能看到“刚才群友发了一张带表格的截图”，但真到细节追问或原图转发时常常捉襟见肘：
1. **只有文字摘要，看不清细节**：原生群聊感知为了省 Token 只保留简短图片描述，问“第二列写的啥”就答不上来；
2. **转发变糊图**：普通消息转发容易被 QQ 二次压缩，动态 GIF 或高分辨率截图直接失真；
3. **头像取图零散**：想“看看我的头像”“把群头像发我原图”或者“拿刚才那张图 + 他的头像一起做二创”，过去要拼好几个分散插件；
4. **不该建第二套聊天库**：为了看几张近期图另建一套庞大的聊天记录数据库，既重又容易产生隐私残留。

**刚才那张图 v0.3.0** 依托 AstrBot 官方钩子，在不建立第二套聊天历史的前提下，用一个极简的统一工具 **`qq_context_image`** 同时接管 **群聊近期原图** 与 **QQ/群高清头像**，平时文字回合零视觉负担，需要时毫秒级精准取回！

---

## 🔄 核心工作流与统一工具契约

```mermaid
flowchart LR
    G["💬 群聊消息含图片"] --> S["📌 原生群聊感知前暂存<br/>[该图片提取码=ctximg:16位hex]"]
    S --> T["🤖 主 AI 调用 qq_context_image(refs, action, delivery)"]
    A["👤 头像寻址<br/>qq_avatar:* / group_avatar:*"] --> T
    T --> K{"action?"}
    K -- "inspect (先看图)" --> I["👁️ CallToolResult(ImageContent)<br/>原图直入 Vision · Core 自动接管缓存"]
    K -- "send (直发)" --> D{"delivery?"}
    D -- "inline" --> B["🖼️ 聊天气泡图片发送"]
    D -- "original_file" --> F["📦 无损原文件发送 (保真 GIF/原图)"]
```

### 传统方案 vs 刚才那张图 v0.3.0

| 维度 | 仅靠原生群聊感知 / 分散插件 | 🔎 刚才那张图 v0.3.0 |
|---|---|---|
| **普通文字回合开销** | 全量带图吃爆 Vision Token | **平时仅留简短提取码，按需才读原图** |
| **统一视觉入口** | 群图、用户头像、群头像各管各的 | **单工具 `qq_context_image` 混排寻址**，严格保序 |
| **头像隐私与隔离** | 容易落盘明文 QQ 文件名或跨群枚举 | **独立 `avatar_cache/` 内容寻址 + 三维权限矩阵 + NapCat 本群成员核验** |
| **动态图 / 原图保真** | 聊天气泡发送易被压缩 | 支持 **`original_file` 原文件无损转发**，自动识别多帧动态 GIF |
| **下载与路径安全** | 易受重定向 SSRF 或暴露宿主机目录 | **`qlogo.cn` 7 域逐跳零信任 + 8 MiB 流式限流**，零 `local_path` 暴露 |

### 统一寻址语法速查

```text
qq_context_image(
  refs     = ["ctximg:0123456789abcdef", "qq_avatar:sender", "group_avatar:current"],
  action   = "inspect" | "send",         # 看图审查 / 直接发送到当前会话
  delivery = "inline"  | "original_file" # 聊天气泡 / 无损原文件
)
```

- **群聊近期原图**：`ctximg:<16位十六进制>`（自动附在原生群聊感知图片描述旁）
- **QQ 用户头像**：`qq_avatar:sender`（发送者）/ `qq_avatar:self`（机器人自己）/ `qq_avatar:reply`（被回复者）/ `qq_avatar:at`（被 @ 成员，自动排除机器人自己）/ `qq_avatar:<QQ号>`
- **QQ 群头像**：`group_avatar:current`（当前群）/ `group_avatar:<群号>`（仅超管可跨群）

---

## 💬 你可以这样说

- “看看刚才那张带表格的图，告诉我第二列写了什么。”
- “把刚才那两张图按原文件转发回来。”
- “看看我的高清头像，顺便把群头像按原文件发出来。”
- “只转发刚才那张蓝色背景的图。”

---

## ⚙️ 配置项速查

| 配置项 | 默认值 | 作用 |
|---|---|---|
| `max_images_per_call` | `5` | 单次最多读取或发送的图片数（范围 1~20） |
| `max_capture_images_per_message` | `10` | 单条群消息最多缓存并标记的图片数（范围 1~50） |
| `max_capture_image_mb` | `32` | 单张群图缓存与模型读取上限（范围 1~128 MiB） |
| `only_expose_when_referenced` | `false` | 设为 `true` 时仅在请求含提取码或头像关键词时暴露工具；默认 `false` 保持主代理静态工具前缀稳守 KV Cache |
| `enable_qq_avatar` | `true` | 是否启用 `qq_avatar:` 与 `group_avatar:` 高清头像取回能力 |
| `retention_hours` | `168` | 群图定位记录与原图缓存保留小时数（0 表示不按时间清理） |
| `max_cache_mb` | `1024` | 群图缓存空间上限（0 表示不按空间清理） |
| `cleanup_interval_seconds` | `3600` | 缓存清理检查间隔（范围 60~86400 秒） |

---

## 📦 安装与启用

1. 在 AstrBot 插件管理中使用仓库 URL 安装：`https://github.com/zjj1280637679-ship-it/astrbot_plugin_group_context_image_locator`
2. 确认运行环境为 AstrBot `>=4.26.1`（QQ 头像功能依赖 `aiocqhttp` / OneBot v11 平台）。
3. 在 AstrBot 配置中启用原生群聊上下文感知（`group_icl_enable=true`），保存配置并重载插件即可。

---

## 🛡️ 边界、隐私与安全防线

- **双存储物理隔离**：群图缓存（`store.py` SQLite + `blobs/`）与头像缓存（`avatar.py` 独立 `avatar_cache/`，短 TTL 300s、上限 64 MiB）严格分离；磁盘仅落 SHA-256 内容寻址文件，**零明文 QQ 号或群号文件名**。
- **三维权限矩阵**：群聊普通成员仅限本群头像与经 NapCat `get_group_member_info` 核实的本群成员头像；私聊普通用户仅限 `sender`/`self`/`reply`；超管允许跨群查询。
- **逐跳 SSRF 零信任**：头像拉取强制 `allow_redirects=False` 手动最多 2 跳，每跳校验 `https` + 端口 `443` + `qlogo.cn` 7 域白名单 + 流式 `8 MiB` 硬上限 + 魔数头校验。
- **零宿主机路径暴露**：工具返回结果不包含插件内部 `local_path`，由 AstrBot 核心 `tool_image_cache` 自动接管下游文件路径。

> 📘 完整接口契约、三维权限矩阵与两轮红蓝对抗 ADR 决策记录请参阅：[TECH_SPEC.md](./TECH_SPEC.md)。
>
> 📄 本项目采用 GNU Affero General Public License v3.0 或更高版本开源，详见 [LICENSE](./LICENSE)。
