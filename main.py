from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import re
import time
import uuid
import weakref
from pathlib import Path
from typing import Any

from astrbot.api import AstrBotConfig, logger, star
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.message_components import File, Image, Plain
from astrbot.api.platform import MessageType
from astrbot.api.provider import ProviderRequest
from astrbot.api.star import StarTools
from mcp.types import CallToolResult, ImageContent, TextContent

from .avatar import (
    AvatarCache,
    AvatarError,
    AvatarFetcher,
    ResolvedAvatarTarget,
    avatar_semantic_filename,
    expand_and_authorize_avatar_ref,
    is_avatar_ref,
    text_mentions_avatar,
)
from .store import (
    IMAGE_FORMAT_UNRECOGNIZED_ERROR,
    IMAGE_TOO_LARGE_ERROR,
    ImageLocatorStore,
    ImageLookup,
    StoredImage,
)

PLUGIN_NAME = "astrbot_plugin_group_context_image_locator"
TOOL_NAME = "qq_context_image"
LEGACY_RESOLVE_TOOL_NAME = "resolve_context_images"
LEGACY_FORWARD_TOOL_NAME = "forward_context_images"
LOCATOR_RE = re.compile(r"\bctximg:[0-9a-f]{16}\b")
LOCATOR_SUFFIX_RE = re.compile(r"[0-9a-f]{16}")
CONTEXT_MARKERS_EXTRA = "_group_context_image_locator_markers"
MODEL_IMAGE_MIME_TYPES = {"image/png", "image/jpeg", "image/gif", "image/webp"}


class _LocalValidationError(ValueError):
    """A fixed, plugin-owned validation message that is safe to show and store."""


class GroupContextImageLocatorPlugin(star.Star):
    def __init__(self, context: star.Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config
        data_root = Path(StarTools.get_data_dir(PLUGIN_NAME))
        self.store = ImageLocatorStore(data_root)
        self.avatar_cache = AvatarCache(data_root / "avatar_cache")
        self.avatar_fetcher = AvatarFetcher(self.avatar_cache)
        self._locator_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = (
            weakref.WeakValueDictionary()
        )
        self._cleanup_lock = asyncio.Lock()
        self._last_cleanup = 0.0

    @filter.event_message_type(filter.EventMessageType.GROUP_MESSAGE, priority=1)
    async def stage_group_context_image_locators(
        self,
        event: AstrMessageEvent,
    ) -> None:
        """Stage adjacent locator markers before native group-context recording."""
        _clear_staged_markers(event)
        if event.get_message_type() != MessageType.GROUP_MESSAGE:
            return
        if not self._group_context_is_enabled(event):
            return

        messages = event.get_messages()
        if not isinstance(messages, list):
            return

        await self._maybe_prune()

        scope = _scope_for_event(event)
        message_id = _message_id_for_event(event)
        markers: list[Plain] = []
        image_index = 0
        staged: list[object] = []
        max_capture_images = self._bounded_int(
            self.config.get("max_capture_images_per_message", 10),
            1,
            50,
            10,
        )
        for component in tuple(messages):
            staged.append(component)
            if not isinstance(component, Image):
                continue
            if image_index >= max_capture_images:
                image_index += 1
                continue

            locator = _make_locator(scope, message_id, image_index)
            marker = Plain(text=f" [该图片提取码={locator}]")
            staged.append(marker)
            markers.append(marker)
            source = ""

            lock = self._locator_locks.get(locator)
            if lock is None:
                lock = asyncio.Lock()
                self._locator_locks[locator] = lock

            async with lock:
                existing = await asyncio.to_thread(
                    self.store.resolve_many,
                    scope,
                    [locator],
                )
                if not existing or existing[0].image is None:
                    await self._capture_component(
                        component=component,
                        scope=scope,
                        locator=locator,
                        message_id=message_id,
                        image_index=image_index,
                        source=source,
                    )
            image_index += 1

        if markers:
            messages[:] = staged
            event.set_extra(CONTEXT_MARKERS_EXTRA, markers)

    @filter.event_message_type(filter.EventMessageType.GROUP_MESSAGE, priority=-1)
    async def clear_staged_group_context_markers(
        self,
        event: AstrMessageEvent,
    ) -> None:
        """Remove staged markers after native group-context recording."""
        _clear_staged_markers(event)

    @filter.on_llm_request(priority=-1000)
    async def gate_locator_tool(
        self,
        event: AstrMessageEvent,
        req: ProviderRequest,
    ) -> None:
        """Hide locator tools when the effective request has no locator."""
        # A fail-safe for hosts or plugins that stop the normal message-handler chain
        # before the priority=-1 cleanup handler runs.
        _clear_staged_markers(event)
        if not self._config_bool("only_expose_when_referenced", False):
            return
        if _request_contains_locator(
            req, allow_avatar_keywords=self._config_bool("enable_qq_avatar", True)
        ):
            return
        if req.func_tool:
            req.func_tool.remove_tool(TOOL_NAME)
            req.func_tool.remove_tool(LEGACY_RESOLVE_TOOL_NAME)
            req.func_tool.remove_tool(LEGACY_FORWARD_TOOL_NAME)

    @filter.llm_tool(name=TOOL_NAME)
    async def qq_context_image(
        self,
        event: AstrMessageEvent,
        refs: list[str] | None = None,
        action: str = "inspect",
        delivery: str = "inline",
    ) -> CallToolResult:
        """查看或发送近期群图（ctximg:<16位hex>）及 QQ 用户/群头像。

        Args:
            refs(list[string]): 顺序填写引用：ctximg:<16位hex>、qq_avatar:sender|self|reply|at|<5-11位QQ号>、group_avatar:current|<5-12位群号>。
            action(string): "inspect"=取回原图供本轮查看（默认）；"send"=发回当前聊天。
            delivery(string): action="send" 生效。"inline"=聊天图片（默认）；"original_file"=原文件无损发送。
        """
        act = str(action or "inspect").strip().lower()
        if act in ("inspect", "resolve", "view", "look", "查看"):
            return await self.resolve_context_images(event, refs=refs)
        if act in ("send", "forward", "发送", "转发"):
            return await self.forward_context_images(event, refs=refs, delivery=delivery)
        return _error_result(f"action 只能是 inspect 或 send，收到 '{action}'。")

    async def _build_ordered_items(
        self,
        event: AstrMessageEvent,
        normalized_refs: list[str],
        max_images: int,
    ) -> tuple[list[tuple[str, Any]], bool]:
        """Build ordered list of ('ctximg', ImageLookup) and ('avatar', ResolvedAvatarTarget)."""
        scope = _scope_for_event(event)
        enable_avatar = self._config_bool("enable_qq_avatar", True)

        valid_ctx_refs = [ref for ref in normalized_refs if LOCATOR_RE.fullmatch(ref)]
        ctx_lookups = (
            await asyncio.to_thread(self.store.resolve_many, scope, valid_ctx_refs)
            if valid_ctx_refs
            else []
        )
        ctx_iter = iter(ctx_lookups)

        items: list[tuple[str, Any]] = []
        truncated = False
        for ref in normalized_refs:
            remaining = max_images - len(items)
            if remaining <= 0:
                truncated = True
                break
            if LOCATOR_RE.fullmatch(ref):
                items.append(("ctximg", next(ctx_iter)))
            elif is_avatar_ref(ref):
                if not enable_avatar:
                    items.append(
                        (
                            "avatar",
                            ResolvedAvatarTarget(
                                original_ref=ref,
                                canonical_ref=ref,
                                kind="qq_avatar" if ref.startswith("qq_avatar:") else "group_avatar",
                                target_id="",
                                verified=False,
                                error="插件配置已关闭 QQ 头像拉取功能（enable_qq_avatar=false）。",
                            ),
                        )
                    )
                    continue
                targets, was_trunc = await expand_and_authorize_avatar_ref(
                    self.context, event, ref, remaining_slots=remaining
                )
                if was_trunc:
                    truncated = True
                for t in targets:
                    if len(items) >= max_images:
                        truncated = True
                        break
                    items.append(("avatar", t))
            else:
                items.append(
                    (
                        "ctximg",
                        ImageLookup(ref, None, None, "", None, "引用格式不正确"),
                    )
                )
        return items, truncated

    async def resolve_context_images(
        self,
        event: AstrMessageEvent,
        refs: list[str] | None = None,
    ) -> CallToolResult:
        """内部取回原图/头像供本轮模型查看（供 qq_context_image 复用）。"""
        max_images = self._bounded_int(
            self.config.get("max_images_per_call", 5),
            1,
            20,
            5,
        )
        normalized_refs = _normalize_refs(refs)
        if not normalized_refs:
            return _error_result("至少需要一个图片或头像引用（ctximg:/qq_avatar:/group_avatar:）。")
        if len(normalized_refs) > max_images:
            return _error_result(
                f"一次最多读取 {max_images} 张图片；本次收到 {len(normalized_refs)} 个引用。"
            )

        scope = _scope_for_event(event)
        avatar_ttl = self._bounded_int(
            self.config.get("avatar_cache_ttl_seconds", 300),
            30,
            3600,
            300,
        )
        ordered_items, truncated = await self._build_ordered_items(
            event, normalized_refs, max_images
        )

        manifest: list[dict[str, Any]] = []
        content: list[TextContent | ImageContent] = []
        resolved_images: list[tuple[str, bytes]] = []
        image_ordinal = 0
        for item_type, item in ordered_items:
            if item_type == "avatar":
                target: ResolvedAvatarTarget = item
                if target.error:
                    manifest.append(
                        {
                            "ref": target.canonical_ref,
                            "kind": target.kind,
                            "status": "unavailable",
                            "error": target.error,
                        }
                    )
                    continue
                try:
                    cached, data = await self.avatar_fetcher.fetch(
                        target.kind,
                        target.target_id,
                        session_scope=scope,
                        ttl_seconds=avatar_ttl,
                    )
                except AvatarError as exc:
                    manifest.append(
                        {
                            "ref": target.canonical_ref,
                            "kind": target.kind,
                            "status": "unavailable",
                            "error": str(exc),
                        }
                    )
                    continue
                except Exception as exc:
                    manifest.append(
                        {
                            "ref": target.canonical_ref,
                            "kind": target.kind,
                            "status": "unavailable",
                            "error": _safe_error(exc, "拉取头像失败"),
                        }
                    )
                    continue
                resolved_images.append((cached.mime_type, data))
                image_ordinal += 1
                entry: dict[str, Any] = {
                    "ref": target.canonical_ref,
                    "kind": target.kind,
                    "status": "resolved",
                    "image_ordinal": image_ordinal,
                    "mime_type": cached.mime_type,
                    "size": cached.size,
                    "sha256": cached.blob_hash,
                    "is_animated": cached.is_animated,
                    "verified": target.verified,
                }
                manifest.append(entry)
                continue

            lookup: ImageLookup = item
            if lookup.image is None:
                manifest.append(
                    {
                        "ref": lookup.locator,
                        "status": "unavailable",
                        "error": lookup.error or "原图当前不可用",
                    }
                )
                continue
            if lookup.image.mime_type not in MODEL_IMAGE_MIME_TYPES:
                manifest.append(
                    {
                        "ref": lookup.locator,
                        "status": "unavailable",
                        "error": "该图片格式不能安全交给当前模型查看",
                    }
                )
                continue
            max_read_bytes = self._bounded_int(
                self.config.get("max_capture_image_mb", 32),
                1,
                128,
                32,
            ) * 1024 * 1024
            if lookup.image.size > max_read_bytes:
                manifest.append(
                    {
                        "ref": lookup.locator,
                        "status": "unavailable",
                        "error": "原图超过插件允许读取的单图大小",
                    }
                )
                continue
            try:
                data = await asyncio.to_thread(lookup.image.file_path.read_bytes)
            except OSError as exc:
                manifest.append(
                    {
                        "ref": lookup.locator,
                        "status": "unavailable",
                        "error": _safe_error(exc, "读取原图失败"),
                    }
                )
                continue
            if len(data) > max_read_bytes:
                manifest.append(
                    {
                        "ref": lookup.locator,
                        "status": "unavailable",
                        "error": IMAGE_TOO_LARGE_ERROR,
                    }
                )
                continue
            detected_mime_type = _detect_image_mime(data)
            if (
                detected_mime_type not in MODEL_IMAGE_MIME_TYPES
                or detected_mime_type != lookup.image.mime_type
            ):
                manifest.append(
                    {
                        "ref": lookup.locator,
                        "status": "unavailable",
                        "error": "该图片格式不能安全交给当前模型查看",
                    }
                )
                continue

            resolved_images.append((lookup.image.mime_type, data))
            image_ordinal += 1
            manifest.append(
                {
                    "ref": lookup.locator,
                    "status": "resolved",
                    "image_ordinal": image_ordinal,
                    "mime_type": lookup.image.mime_type,
                    "size": len(data),
                    "sha256": lookup.image.blob_hash,
                }
            )

        payload: dict[str, Any] = {"results": manifest}
        if truncated:
            payload["truncated"] = True
        content.append(
            TextContent(
                type="text",
                text=json.dumps(payload, ensure_ascii=False),
            )
        )
        for mime_type, data in resolved_images:
            content.append(
                ImageContent(
                    type="image",
                    data=base64.b64encode(data).decode("ascii"),
                    mimeType=mime_type,
                )
            )

        return CallToolResult(
            content=content,
            structuredContent=payload,
            isError=not resolved_images,
        )

    async def forward_context_images(
        self,
        event: AstrMessageEvent,
        refs: list[str] | None = None,
        delivery: str = "inline",
    ) -> CallToolResult:
        """内部按提取码或头像引用把图片发送到当前聊天（供 qq_context_image 复用）。"""
        mode = str(delivery or "inline").strip().lower()
        if mode not in {"inline", "original_file"}:
            return _error_result("delivery 只能是 inline 或 original_file。")
        max_images = self._bounded_int(
            self.config.get("max_images_per_call", 5), 1, 20, 5
        )
        normalized_refs = _normalize_refs(refs)
        if not normalized_refs:
            return _error_result("至少需要一个图片或头像引用（ctximg:/qq_avatar:/group_avatar:）。")
        if len(normalized_refs) > max_images:
            return _error_result(
                f"一次最多发送 {max_images} 张图片；本次收到 {len(normalized_refs)} 个引用。"
            )

        scope = _scope_for_event(event)
        avatar_ttl = self._bounded_int(
            self.config.get("avatar_cache_ttl_seconds", 300),
            30,
            3600,
            300,
        )
        ordered_items, truncated = await self._build_ordered_items(
            event, normalized_refs, max_images
        )

        manifest: list[dict[str, Any]] = []
        sent = 0
        for item_type, item in ordered_items:
            if item_type == "avatar":
                target: ResolvedAvatarTarget = item
                if target.error:
                    manifest.append(
                        {
                            "ref": target.canonical_ref,
                            "kind": target.kind,
                            "status": "unavailable",
                            "error": target.error,
                        }
                    )
                    continue
                try:
                    cached, _data = await self.avatar_fetcher.fetch(
                        target.kind,
                        target.target_id,
                        session_scope=scope,
                        ttl_seconds=avatar_ttl,
                    )
                except AvatarError as exc:
                    manifest.append(
                        {
                            "ref": target.canonical_ref,
                            "kind": target.kind,
                            "status": "unavailable",
                            "error": str(exc),
                        }
                    )
                    continue
                except Exception as exc:
                    manifest.append(
                        {
                            "ref": target.canonical_ref,
                            "kind": target.kind,
                            "status": "unavailable",
                            "error": _safe_error(exc, "拉取头像失败"),
                        }
                    )
                    continue
                try:
                    if mode == "original_file":
                        sem_name = avatar_semantic_filename(
                            target.kind, target.target_id, cached.ext
                        )
                        component = File(name=sem_name, file=str(cached.file_path))
                    else:
                        component = Image.fromFileSystem(str(cached.file_path))
                    message_id = await _send_component(event, component)
                except Exception as exc:
                    logger.error(
                        "avatar forwarding failed ref=%s",
                        target.canonical_ref,
                        exc_info=True,
                    )
                    manifest.append(
                        {
                            "ref": target.canonical_ref,
                            "kind": target.kind,
                            "status": "send_failed",
                            "error": _safe_error(exc, "发送失败"),
                        }
                    )
                    continue
                sent += 1
                manifest.append(
                    {
                        "ref": target.canonical_ref,
                        "kind": target.kind,
                        "status": "sent",
                        "delivery": mode,
                        "message_id": message_id,
                        "sha256": cached.blob_hash,
                        "is_animated": cached.is_animated,
                        "verified": target.verified,
                    }
                )
                continue

            lookup: ImageLookup = item
            if lookup.image is None:
                manifest.append(
                    {
                        "ref": lookup.locator,
                        "status": "unavailable",
                        "error": lookup.error or "原图当前不可用",
                    }
                )
                continue
            try:
                component = _delivery_component(lookup, mode)
                message_id = await _send_component(event, component)
            except Exception as exc:
                logger.error(
                    "context image forwarding failed locator=%s",
                    lookup.locator,
                    exc_info=True,
                )
                manifest.append(
                    {
                        "ref": lookup.locator,
                        "status": "send_failed",
                        "error": _safe_error(exc, "发送失败"),
                    }
                )
                continue
            sent += 1
            manifest.append(
                {
                    "ref": lookup.locator,
                    "status": "sent",
                    "delivery": mode,
                    "message_id": message_id,
                    "sha256": lookup.image.blob_hash,
                }
            )

        payload: dict[str, Any] = {"delivery": mode, "sent": sent, "results": manifest}
        if truncated:
            payload["truncated"] = True
        return CallToolResult(
            content=[TextContent(type="text", text=json.dumps(payload, ensure_ascii=False))],
            structuredContent=payload,
            isError=sent == 0,
        )

    async def _capture_component(
        self,
        *,
        component: Image,
        scope: str,
        locator: str,
        message_id: str,
        image_index: int,
        source: str,
    ) -> StoredImage | None:
        try:
            file_path = Path(await component.convert_to_file_path())
            max_bytes = self._bounded_int(
                self.config.get("max_capture_image_mb", 32),
                1,
                128,
                32,
            ) * 1024 * 1024
            size = await asyncio.to_thread(lambda: file_path.stat().st_size)
            if size > max_bytes:
                raise _LocalValidationError(IMAGE_TOO_LARGE_ERROR)
            data = await asyncio.to_thread(file_path.read_bytes)
            if len(data) > max_bytes:
                raise _LocalValidationError(IMAGE_TOO_LARGE_ERROR)
            mime_type = _detect_image_mime(data)
            if mime_type == "application/octet-stream":
                raise _LocalValidationError(IMAGE_FORMAT_UNRECOGNIZED_ERROR)
            return await asyncio.to_thread(
                self.store.put,
                scope=scope,
                locator=locator,
                message_id=message_id,
                image_index=image_index,
                source="",
                data=data,
                mime_type=mime_type,
            )
        except Exception as exc:
            error = _safe_error(exc, "图片捕获失败")
            await asyncio.to_thread(
                self.store.record_unresolved,
                scope=scope,
                locator=locator,
                message_id=message_id,
                image_index=image_index,
                source="",
                error=error,
            )
            logger.warning(
                "group context image capture failed: locator=%s error=%s",
                locator,
                error,
            )
            return None

    async def _maybe_prune(self) -> None:
        interval = self._bounded_int(
            self.config.get("cleanup_interval_seconds", 3600),
            60,
            86400,
            3600,
        )
        now = time.monotonic()
        if now - self._last_cleanup < interval or self._cleanup_lock.locked():
            return

        async with self._cleanup_lock:
            now = time.monotonic()
            if now - self._last_cleanup < interval:
                return
            retention_hours = self._bounded_int(
                self.config.get("retention_hours", 168),
                0,
                8760,
                168,
            )
            max_cache_mb = self._bounded_int(
                self.config.get("max_cache_mb", 1024),
                0,
                102400,
                1024,
            )
            try:
                result = await asyncio.to_thread(
                    self.store.prune,
                    retention_seconds=retention_hours * 3600,
                    max_bytes=max_cache_mb * 1024 * 1024,
                )
            except Exception:
                logger.warning(
                    "group context image cleanup failed; capture continues",
                    exc_info=True,
                )
                return
            self._last_cleanup = now
            if result.blobs_removed:
                logger.info(
                    "group context image cache pruned: occurrences=%s blobs=%s bytes=%s",
                    result.occurrences_removed,
                    result.blobs_removed,
                    result.bytes_removed,
                )

    def _config_bool(self, key: str, default: bool) -> bool:
        value = self.config.get(key, default)
        if isinstance(value, str):
            return value.strip().lower() not in {"0", "false", "off", "no"}
        return bool(value)

    def _group_context_is_enabled(self, event: AstrMessageEvent) -> bool:
        try:
            config = self.context.get_config(umo=event.unified_msg_origin)
            settings = config.get("provider_ltm_settings", {})
            return bool(settings.get("group_icl_enable", False))
        except Exception:
            logger.warning(
                "group context image capture skipped: group_icl_enable unavailable",
                exc_info=True,
            )
            return False

    @staticmethod
    def _bounded_int(
        value: Any,
        minimum: int,
        maximum: int,
        default: int,
    ) -> int:
        try:
            parsed = int(value)
        except (TypeError, ValueError):
            return default
        return max(minimum, min(maximum, parsed))


def _scope_for_event(event: AstrMessageEvent) -> str:
    gid = str(event.get_group_id() or "").strip()
    if gid:
        conv_key = f"g:{gid}"
    else:
        sender = str(event.get_sender_id() if hasattr(event, "get_sender_id") else "").strip()
        conv_key = f"p:{sender}"
    raw_scope = "\0".join(
        (
            str(event.get_platform_id() or event.get_platform_name()),
            str(event.get_self_id()),
            conv_key,
        )
    )
    return hashlib.sha256(raw_scope.encode("utf-8")).hexdigest()


def _message_id_for_event(event: AstrMessageEvent) -> str:
    message_id = str(getattr(event.message_obj, "message_id", "") or "").strip()
    if message_id:
        return message_id
    generated = event.get_extra("_group_context_image_locator_message_id")
    if not generated:
        generated = uuid.uuid4().hex
        event.set_extra("_group_context_image_locator_message_id", generated)
    return str(generated)


def _make_locator(scope: str, message_id: str, image_index: int) -> str:
    payload = f"{scope}\0{message_id}\0{image_index}".encode()
    digest = hashlib.blake2s(payload, digest_size=8).hexdigest()
    return f"ctximg:{digest}"


def _clear_staged_markers(event: AstrMessageEvent) -> None:
    markers = event.get_extra(CONTEXT_MARKERS_EXTRA, [])
    if not isinstance(markers, list) or not markers:
        return
    messages = event.get_messages()
    if isinstance(messages, list):
        marker_ids = {id(marker) for marker in markers}
        messages[:] = [component for component in messages if id(component) not in marker_ids]
    event.set_extra(CONTEXT_MARKERS_EXTRA, [])


def _normalize_refs(refs: list[str] | Any) -> list[str]:
    if not isinstance(refs, list):
        return []
    normalized: list[str] = []
    for value in refs:
        ref = str(value).strip().replace("：", ":").lower()
        if not ref:
            continue
        if ref.startswith("qq_avatar:"):
            target = ref[len("qq_avatar:") :].strip().lstrip("@").strip()
            ref = f"qq_avatar:{target}"
        elif ref.startswith("group_avatar:"):
            target = ref[len("group_avatar:") :].strip().lstrip("@").strip()
            ref = f"group_avatar:{target}"
        elif LOCATOR_SUFFIX_RE.fullmatch(ref):
            # Models sometimes preserve only the compact suffix shown beside an
            # image.  Both spellings denote the same locator; canonicalize once at
            # the tool boundary instead of duplicating lookup branches downstream.
            ref = f"ctximg:{ref}"
        normalized.append(ref)
    return normalized


def _request_contains_locator(
    req: ProviderRequest, *, allow_avatar_keywords: bool = False
) -> bool:
    values = [
        getattr(req, "prompt", None),
        getattr(req, "contexts", None),
        getattr(req, "extra_user_content_parts", None),
    ]
    return any(
        _value_contains_locator(value, allow_avatar_keywords=allow_avatar_keywords)
        for value in values
    )


def _value_contains_locator(
    value: Any, depth: int = 0, *, allow_avatar_keywords: bool = False
) -> bool:
    if depth > 8 or value is None:
        return False
    if isinstance(value, str):
        if LOCATOR_RE.search(value):
            return True
        return allow_avatar_keywords and text_mentions_avatar(value)
    if isinstance(value, dict):
        return any(
            _value_contains_locator(
                item, depth + 1, allow_avatar_keywords=allow_avatar_keywords
            )
            for item in value.values()
        )
    if isinstance(value, (list, tuple)):
        return any(
            _value_contains_locator(
                item, depth + 1, allow_avatar_keywords=allow_avatar_keywords
            )
            for item in value
        )
    text = getattr(value, "text", None)
    if isinstance(text, str):
        if LOCATOR_RE.search(text):
            return True
        return allow_avatar_keywords and text_mentions_avatar(text)
    content = getattr(value, "content", None)
    if content is not None and content is not value:
        return _value_contains_locator(
            content, depth + 1, allow_avatar_keywords=allow_avatar_keywords
        )
    return False


def _detect_image_mime(data: bytes) -> str:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    if data.startswith(b"BM"):
        return "image/bmp"
    return "application/octet-stream"


def _delivery_component(lookup: ImageLookup, mode: str):
    assert lookup.image is not None
    path = lookup.image.file_path
    if mode == "original_file":
        suffix = path.suffix or ".bin"
        return File(name=f"{lookup.locator.replace(':', '_')}{suffix}", file=str(path))
    return Image.fromFileSystem(str(path))


async def _send_component(event: AstrMessageEvent, component) -> str | None:
    """Send once through AstrBot's public event route."""
    chain = MessageChain(chain=[component])
    await event.send(chain)
    return None


def _safe_error(exc: Exception, fallback: str) -> str:
    if isinstance(exc, _LocalValidationError):
        return str(exc)
    if isinstance(exc, TimeoutError):
        category = "超时"
    elif isinstance(exc, OSError):
        category = "I/O"
    elif isinstance(exc, ValueError):
        category = "数据无效"
    else:
        category = "内部错误"
    return f"{fallback}（{category}）"


def _error_result(message: str) -> CallToolResult:
    payload = {"results": [], "error": message}
    return CallToolResult(
        content=[
            TextContent(
                type="text",
                text=json.dumps(payload, ensure_ascii=False),
            )
        ],
        structuredContent=payload,
        isError=True,
    )
