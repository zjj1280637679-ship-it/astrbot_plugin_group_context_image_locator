# TECH_SPEC — `astrbot_plugin_group_context_image_locator`（刚才那张图 v0.3.0）

## 1. 定位与 Non-Goals
- **核心定位**：主代理统一的聊天视觉资产入口（`qq_context_image`），按需取回群聊感知近期原图（`ctximg:<16位hex>`）以及 QQ 用户头像（`qq_avatar:*`）与群头像（`group_avatar:*`），支持多模态视觉审查（`inspect`）与聊天气泡/无损原文件发回（`send`）。
- **Non-Goals**：不做跨群历史消息搜索（归 `qq_history_detective`）；不内置昵称模糊匹配猜 QQ 号；不向 LLM 返回宿主机内部插件目录 `local_path`（由 AstrBot 核心 `tool_image_cache` 自动接管下游文件路径）；不做脆弱的 `qlogo.cn` 默认企鹅图固定哈希识别。

## 2. 对外工具、命令与 Hook 契约
- **LLM Tool（1 个，0 新增）**：`qq_context_image(refs: list[str], action="inspect"|"send", delivery="inline"|"original_file")`
  - 支持混排寻址并严格保持 `image_ordinal` 顺序：`ctximg:<16位hex>`、`qq_avatar:sender|self|reply|at|<5~11位纯数字>`、`group_avatar:current|<5~12位纯数字>`。
  - `_normalize_refs` 容错剥离偶发 `@` 与全角冒号；传昵称返回结构化自愈提示；`qq_avatar:at` 自动剔除 `self_id`（仅 `@Bot` 时引导 `qq_avatar:self`），超 `max_images_per_call` 截断并标注 `truncated: true`。
- **Hooks**：
  - `stage_group_context_image_locators(priority=1)` / `clear_staged_group_context_markers(priority=-1)`：在原生群聊感知前暂存提取码标记并随后清理；
  - `gate_locator_tool(priority=-1000)`：当 `only_expose_when_referenced=true` 时，检测到 `ctximg:` 或（启用 `enable_qq_avatar` 时）头像关键词放行工具，默认 `false` 保持主代理 6 工具静态前缀稳守 KV Cache。

## 3. 硬边界（隐私 / SSRF / 权限 / 缓存隔离）
1. **双存储严格隔离与零明文隐私不变量**：
   - `store.py`（SQLite `occurrences` + `blobs/`）：仅存群聊感知原图，强制清空 `source`，**零写入 QQ 号、群号或头像 URL**；修复 `_scope_for_event()` 私聊碰撞（私聊按 `p:<sender_id>` 隔离）。
   - `avatar.py`（独立 `avatar_cache/`）：仅落内容寻址不可变文件 `<sha256[:2]>/<sha256><ext>`（`.tmp` 原子替换防 Windows `WinError 32`，独立短 TTL 默认 `300s`，独立容量预算 `64 MiB`），**磁盘零明文 QQ/群号**；语义文件名 `qq_avatar_<id><ext>` / `group_avatar_<id><ext>` 仅在 `send(original_file)` 时瞬态构造。
2. **三维权限矩阵 + NapCat 前置校验**：
   - **群聊普通成员**：仅限 `group_avatar:current` 与经 NapCat `get_group_member_info` 核实确为本群成员的 `qq_avatar`（防跨群枚举与把群号误填 `qq_avatar` 导致的静默错脸）；
   - **私聊普通用户**：仅限 `sender`/`self`/`reply`，禁止 `group_avatar` 与盲查第三方 QQ；
   - **超管（`event.is_admin()`）**：允许跨群/任意号（前置 `get_group_info`/`get_stranger_info` 校验，无法核实时标注 `verified: false`）。
3. **SSRF 逐跳零信任与流式限流**：
   - 个人头像 `https://q1.qlogo.cn/g?b=qq&nk={uin}&s=640`（备用 `q.qlogo.cn/headimg_dl`），群头像 `https://p.qlogo.cn/gh/{gid}/{gid}/640/`（禁用退化为 40×40 的 `/0`）；
   - `allow_redirects=False` 手动最多 2 跳逐跳校验 `https` + 端口 `443` + `qlogo.cn` 7 域白名单 + 无 userinfo；`ClientTimeout(total=8, connect=4)` + 流式 `iter_chunked(65536)` 硬限 `8 MiB` + `Semaphore(4)` + per-key `asyncio.Lock` + 单会话 60s/20 次未命中频控；强制魔数校验（`PNG/JPEG/GIF/WEBP`）与纯字节多帧 GIF 识别（`is_animated`）。
4. **跨平台优雅降级**：非 QQ 平台调用头像寻址直接返回清晰不支持提示，不影响 `ctximg:` 全平台能力。

## 4. 可量化 SLO
- 越权/跨群枚举/SSRF 跨站跳转拦截率：`100%`。
- `manifest` 宿主机 `local_path` 泄露率与磁盘明文 QQ 文件名数：`0`。
- 原图与动态 GIF（`original_file`）字节保真率：`100%`。

## 5. 补丁 vs 机制 ADR 与仓归属
- **v0.3.0 两轮红蓝对抗 ADR**：
  - 独立 `avatar.py` + `avatar_cache/`（与 `store.py` SQLite 物理隔离，避免 7 天旧头像滞留与 SQLite 隐私污染）；
  - 撤销 `manifest` 返回 `local_path`，依托 AstrBot 核心 `tool_image_cache` 自动接管下游 `agent_guild`/`qq_admin_tools` 路径；
  - **Wave 2 Gate 1 反过拟合短路（`DOC-ONLY / NO-OP`）**：v0.3.0 刚完成两轮红蓝对抗且 7/7 单测双跑全绿，无 P0/P1 缺口；显式否决脆弱的默认企鹅图哈希表与无风控实证的多图强制 `sleep`，源码 0 改动，仅沉淀本规范文档。
- **仓归属与脱敏**：公开仓 `astrbot_plugin_group_context_image_locator` + 私有备份仓 `astrbot-plugins-assets`；公开仓严禁真实 QQ/群号/本机路径/密钥，排除 `data/`、`avatar_cache/`、`__pycache__`。

## 6. 测试隔离契约
- 全量单测（`test_group_context_image_locator.py` + `test_qq_avatar.py`）全 mock 网络与 NapCat、隔离 `tempfile.TemporaryDirectory()`、零真实 QQ/群号；
- 使用 AstrBot venv `-B` 连续双跑全绿（含 AST 日志规范审计），验证生产 `data/` 与 `avatar_cache/` 零污染。
