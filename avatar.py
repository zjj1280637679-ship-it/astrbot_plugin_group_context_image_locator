from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import re
import threading
import time
from typing import Any
from urllib.parse import urljoin, urlsplit
import uuid
import weakref

import aiohttp
from astrbot.api import logger

ALLOWED_AVATAR_HOSTS = frozenset(
    {
        "q1.qlogo.cn",
        "q2.qlogo.cn",
        "q3.qlogo.cn",
        "q4.qlogo.cn",
        "q.qlogo.cn",
        "p.qlogo.cn",
        "thirdqq.qlogo.cn",
    }
)
MIME_TO_EXT: dict[str, str] = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/gif": ".gif",
    "image/webp": ".webp",
}
MAX_AVATAR_BYTES = 8 * 1024 * 1024
DEFAULT_AVATAR_CACHE_MAX_BYTES = 64 * 1024 * 1024
MAX_REDIRECTS = 2
RATE_LIMIT_WINDOW_SECONDS = 60.0
RATE_LIMIT_MAX_MISSES = 20

QQ_UID_RE = re.compile(r"^[1-9]\d{4,10}$")
QQ_GID_RE = re.compile(r"^[1-9]\d{4,11}$")
AVATAR_REF_PREFIXES = ("qq_avatar:", "group_avatar:")
AVATAR_KEYWORD_RE = re.compile(r"(?:qq_avatar:|group_avatar:|头像|\bavatar\b)", re.I)


class AvatarError(RuntimeError):
    """Base plugin-owned error for avatar resolution and fetching."""


class AvatarSecurityError(AvatarError):
    """Raised when a URL, redirect, or content fails SSRF/format checks."""


class AvatarRateLimitError(AvatarError):
    """Raised when a session exceeds uncached avatar download quota."""


@dataclass(frozen=True)
class CachedAvatar:
    blob_hash: str
    file_path: Path
    mime_type: str
    ext: str
    size: int
    is_animated: bool
    expires_at: float


@dataclass(frozen=True)
class ResolvedAvatarTarget:
    original_ref: str
    canonical_ref: str
    kind: str  # "qq_avatar" | "group_avatar"
    target_id: str
    verified: bool = True
    error: str = ""


def detect_avatar_mime(data: bytes) -> str:
    """Strictly verify magic bytes for PNG / JPEG / GIF / WEBP only."""
    if not data:
        return ""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(data) >= 12 and data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    return ""


def is_animated_gif(data: bytes) -> bool:
    """Pure-byte multi-frame GIF detector (no Pillow dependency, bounded & malformed-safe)."""
    if len(data) < 14 or not data.startswith((b"GIF87a", b"GIF89a")):
        return False
    pos = 13
    packed = data[10]
    if packed & 0x80:
        gct_size = 3 * (1 << ((packed & 0x07) + 1))
        pos += gct_size

    frames = 0
    n = len(data)
    while pos < n:
        sentinel = data[pos]
        pos += 1
        if sentinel == 0x3B:  # Trailer
            break
        if sentinel == 0x2C:  # Image Descriptor
            frames += 1
            if frames >= 2:
                return True
            if pos + 9 > n:
                break
            lct_packed = data[pos + 8]
            pos += 9
            if lct_packed & 0x80:
                pos += 3 * (1 << ((lct_packed & 0x07) + 1))
            if pos >= n:
                break
            pos += 1  # LZW minimum code size
            while pos < n:
                block_len = data[pos]
                pos += 1
                if block_len == 0:
                    break
                pos += block_len
        elif sentinel == 0x21:  # Extension block
            if pos >= n:
                break
            pos += 1  # Extension label
            while pos < n:
                block_len = data[pos]
                pos += 1
                if block_len == 0:
                    break
                pos += block_len
        else:
            break
    return frames >= 2


def validate_avatar_url(url: str) -> str:
    """Zero-trust SSRF guard: HTTPS + port 443 + qlogo.cn host whitelist only."""
    parsed = urlsplit(str(url or "").strip())
    if parsed.scheme.lower() != "https":
        raise AvatarSecurityError("仅允许通过 HTTPS 拉取 QQ 头像。")
    if parsed.username is not None or parsed.password is not None:
        raise AvatarSecurityError("头像 URL 包含非法凭据字段。")
    try:
        port = parsed.port
    except ValueError as exc:
        raise AvatarSecurityError("头像 URL 端口非法。") from exc
    if port not in (None, 443):
        raise AvatarSecurityError("头像 URL 仅允许 443 端口。")
    host = (parsed.hostname or "").lower().rstrip(".")
    if host not in ALLOWED_AVATAR_HOSTS:
        raise AvatarSecurityError("头像 URL 域名不在允许的 qlogo.cn 白名单内。")
    return parsed.geturl()


def is_avatar_ref(ref: str) -> bool:
    return ref.startswith(AVATAR_REF_PREFIXES)


def text_mentions_avatar(text: str) -> bool:
    return bool(AVATAR_KEYWORD_RE.search(text))


def is_qq_platform(event: Any) -> bool:
    """Check whether the event originates from a QQ / OneBot (aiocqhttp / NapCat) platform."""
    for getter in ("get_platform_name", "get_platform_id"):
        fn = getattr(event, getter, None)
        if callable(fn):
            try:
                val = str(fn() or "").lower()
                if any(k in val for k in ("aiocqhttp", "napcat", "qq", "onebot")):
                    return True
            except Exception:
                pass
    umo = str(getattr(event, "unified_msg_origin", "") or "").lower()
    if any(k in umo for k in ("aiocqhttp", "napcat", "qq")):
        return True
    bot = getattr(event, "bot", None)
    return bot is not None and hasattr(bot, "call_action")


def avatar_semantic_filename(kind: str, target_id: str, ext: str) -> str:
    """Transient filename for original_file delivery ONLY (never written to disk)."""
    safe_ext = ext if ext.startswith(".") else f".{ext}"
    prefix = "group_avatar" if kind == "group_avatar" else "qq_avatar"
    return f"{prefix}_{target_id}{safe_ext}"


class AvatarCache:
    """Content-addressed immutable blob cache on disk (zero plaintext QQ/group IDs on disk)."""

    def __init__(
        self,
        cache_dir: Path,
        *,
        max_bytes: int = DEFAULT_AVATAR_CACHE_MAX_BYTES,
    ) -> None:
        self.cache_dir = Path(cache_dir)
        self.max_bytes = max(1024 * 1024, int(max_bytes))
        self._lock = threading.RLock()
        self._entries: dict[str, CachedAvatar] = {}

    @staticmethod
    def _mem_key(kind: str, target_id: str) -> str:
        return hashlib.sha256(f"{kind}:{target_id}".encode("utf-8")).hexdigest()

    def get(
        self,
        kind: str,
        target_id: str,
        *,
        now: float | None = None,
    ) -> CachedAvatar | None:
        ts = time.monotonic() if now is None else now
        mkey = self._mem_key(kind, target_id)
        with self._lock:
            entry = self._entries.get(mkey)
            if entry is None:
                return None
            if ts >= entry.expires_at or not entry.file_path.is_file():
                self._entries.pop(mkey, None)
                return None
            return entry

    def put(
        self,
        kind: str,
        target_id: str,
        data: bytes,
        mime_type: str,
        *,
        ttl_seconds: int = 300,
        now: float | None = None,
    ) -> CachedAvatar:
        ext = MIME_TO_EXT.get(mime_type)
        if not ext:
            raise AvatarSecurityError("头像格式不受支持。")
        blob_hash = hashlib.sha256(data).hexdigest()
        subdir = self.cache_dir / blob_hash[:2]
        blob_path = subdir / f"{blob_hash}{ext}"
        animated = mime_type == "image/gif" and is_animated_gif(data)
        ts = time.monotonic() if now is None else now
        expires_at = ts + max(1, int(ttl_seconds))

        with self._lock:
            subdir.mkdir(parents=True, exist_ok=True)
            if not blob_path.is_file():
                tmp_path = subdir / f".{blob_hash}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp"
                try:
                    tmp_path.write_bytes(data)
                    os.replace(tmp_path, blob_path)
                finally:
                    if tmp_path.exists():
                        try:
                            tmp_path.unlink()
                        except OSError:
                            pass
            entry = CachedAvatar(
                blob_hash=blob_hash,
                file_path=blob_path,
                mime_type=mime_type,
                ext=ext,
                size=len(data),
                is_animated=animated,
                expires_at=expires_at,
            )
            self._entries[self._mem_key(kind, target_id)] = entry
            self._enforce_disk_budget_unlocked(keep_path=blob_path)
            return entry

    def _enforce_disk_budget_unlocked(self, *, keep_path: Path) -> None:
        if not self.cache_dir.is_dir():
            return
        files: list[tuple[float, int, Path]] = []
        total = 0
        try:
            for p in self.cache_dir.rglob("*"):
                if not p.is_file() or p.suffix == ".tmp":
                    continue
                st = p.stat()
                total += st.st_size
                files.append((st.st_mtime, st.st_size, p))
        except OSError:
            return
        if total <= self.max_bytes:
            return
        files.sort(key=lambda item: item[0])
        for _mtime, sz, p in files:
            if total <= self.max_bytes:
                break
            if p == keep_path:
                continue
            try:
                p.unlink()
                total -= sz
            except OSError:
                continue


class AvatarFetcher:
    """Zero-trust QQ user/group avatar fetcher with per-key dedup and session rate limiting."""

    def __init__(
        self,
        cache: AvatarCache,
        *,
        max_concurrency: int = 4,
        session_factory: Any = None,
    ) -> None:
        self.cache = cache
        self._sem = asyncio.Semaphore(max(1, int(max_concurrency)))
        self._key_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = (
            weakref.WeakValueDictionary()
        )
        self._rate_buckets: dict[str, deque[float]] = {}
        self._session_factory = session_factory

    def _get_key_lock(self, key: str) -> asyncio.Lock:
        lock = self._key_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._key_locks[key] = lock
        return lock

    def _check_and_record_rate_limit(self, session_scope: str) -> None:
        now = time.monotonic()
        bucket = self._rate_buckets.setdefault(session_scope, deque())
        while bucket and (now - bucket[0]) > RATE_LIMIT_WINDOW_SECONDS:
            bucket.popleft()
        if len(bucket) >= RATE_LIMIT_MAX_MISSES:
            raise AvatarRateLimitError(
                "当前会话拉取未缓存头像过于频繁，请稍后再试。"
            )
        bucket.append(now)

    @staticmethod
    def candidate_urls(kind: str, target_id: str) -> list[str]:
        if kind == "group_avatar":
            return [f"https://p.qlogo.cn/gh/{target_id}/{target_id}/640/"]
        return [
            f"https://q1.qlogo.cn/g?b=qq&nk={target_id}&s=640",
            f"https://q.qlogo.cn/headimg_dl?dst_uin={target_id}&spec=640",
        ]

    async def fetch(
        self,
        kind: str,
        target_id: str,
        *,
        session_scope: str,
        ttl_seconds: int = 300,
    ) -> tuple[CachedAvatar, bytes]:
        cached = self.cache.get(kind, target_id)
        if cached is not None:
            try:
                data = await asyncio.to_thread(cached.file_path.read_bytes)
                return cached, data
            except OSError:
                pass

        dedup_key = hashlib.sha256(f"{kind}:{target_id}".encode("utf-8")).hexdigest()
        lock = self._get_key_lock(dedup_key)
        async with lock:
            cached = self.cache.get(kind, target_id)
            if cached is not None:
                try:
                    data = await asyncio.to_thread(cached.file_path.read_bytes)
                    return cached, data
                except OSError:
                    pass

            self._check_and_record_rate_limit(session_scope)
            urls = self.candidate_urls(kind, target_id)
            last_err: Exception | None = None
            async with self._sem:
                for url in urls:
                    try:
                        data = await self._download_url(url)
                        mime_type = detect_avatar_mime(data)
                        if not mime_type:
                            raise AvatarSecurityError("下载内容不是有效的 PNG/JPEG/GIF/WEBP 图片。")
                        entry = await asyncio.to_thread(
                            self.cache.put,
                            kind,
                            target_id,
                            data,
                            mime_type,
                            ttl_seconds=ttl_seconds,
                        )
                        return entry, data
                    except Exception as exc:
                        last_err = exc
                        continue
            if isinstance(last_err, AvatarError):
                raise last_err
            raise AvatarError("拉取头像失败，请稍后重试。") from last_err

    async def _download_url(self, initial_url: str) -> bytes:
        cur_url = validate_avatar_url(initial_url)
        timeout = aiohttp.ClientTimeout(total=8, connect=4)
        factory = self._session_factory or (lambda: aiohttp.ClientSession(timeout=timeout))
        async with factory() as session:
            for hop in range(MAX_REDIRECTS + 1):
                cur_url = validate_avatar_url(cur_url)
                async with session.get(cur_url, allow_redirects=False) as resp:
                    status = int(resp.status)
                    if status in (301, 302, 303, 307, 308):
                        if hop >= MAX_REDIRECTS:
                            raise AvatarSecurityError("头像跳转次数过多，已拦截。")
                        loc = str(resp.headers.get("Location", "") or "").strip()
                        if not loc:
                            raise AvatarSecurityError("头像重定向缺少目标地址。")
                        cur_url = validate_avatar_url(urljoin(cur_url, loc))
                        continue
                    if status != 200:
                        raise AvatarError(f"头像服务返回异常状态（HTTP {status}）。")
                    cl_raw = resp.headers.get("Content-Length")
                    if cl_raw is not None:
                        try:
                            if int(cl_raw) > MAX_AVATAR_BYTES:
                                raise AvatarSecurityError("头像文件超过 8 MiB 安全上限。")
                        except ValueError:
                            pass
                    chunks: list[bytes] = []
                    total = 0
                    async for chunk in resp.content.iter_chunked(65536):
                        if not chunk:
                            continue
                        total += len(chunk)
                        if total > MAX_AVATAR_BYTES:
                            raise AvatarSecurityError("头像文件超过 8 MiB 安全上限。")
                        chunks.append(chunk)
                    return b"".join(chunks)
        raise AvatarSecurityError("头像跳转次数过多，已拦截。")


def _extract_astrbot_admin_ids(context: Any) -> set[str]:
    admins: set[str] = set()
    try:
        cfg = context.get_config() if hasattr(context, "get_config") else None
        if isinstance(cfg, dict):
            for item in cfg.get("admins_id", []) or []:
                s = str(item).strip()
                if s:
                    admins.add(s)
    except Exception:
        pass
    return admins


def _is_super_admin(context: Any, event: Any) -> bool:
    try:
        if hasattr(event, "is_admin") and event.is_admin():
            return True
    except Exception:
        pass
    sender = str(event.get_sender_id() if hasattr(event, "get_sender_id") else "").strip()
    return bool(sender and sender in _extract_astrbot_admin_ids(context))


def _resolve_bot_client(context: Any, event: Any) -> Any:
    bot = getattr(event, "bot", None)
    if bot is not None and hasattr(bot, "call_action"):
        return bot
    pm = getattr(context, "platform_manager", None)
    if pm is not None:
        for plat in getattr(pm, "platform_insts", None) or []:
            client = (
                plat.get_client()
                if hasattr(plat, "get_client")
                else getattr(plat, "bot", None)
            )
            if client is not None and hasattr(client, "call_action"):
                return client
    return None


async def _resolve_self_id(event: Any, bot: Any) -> str:
    sid = str(event.get_self_id() if hasattr(event, "get_self_id") else "").strip()
    if sid and sid.isdigit():
        return sid
    if bot is not None and hasattr(bot, "call_action"):
        try:
            info = await bot.call_action("get_login_info")
            uid = str((info or {}).get("user_id", "") or "").strip()
            if uid and uid.isdigit():
                return uid
        except Exception:
            pass
    return sid


async def _resolve_reply_sender_id(event: Any, bot: Any) -> str:
    messages = event.get_messages() if hasattr(event, "get_messages") else []
    if not isinstance(messages, list):
        return ""
    for comp in messages:
        if type(comp).__name__.lower() != "reply":
            continue
        for attr in ("sender_id", "qq", "user_id"):
            val = str(getattr(comp, attr, "") or "").strip()
            if QQ_UID_RE.fullmatch(val):
                return val
        reply_id = str(getattr(comp, "id", "") or "").strip()
        if reply_id and bot is not None and hasattr(bot, "call_action"):
            try:
                msg_id: Any = int(reply_id) if reply_id.isdigit() else reply_id
                res = await bot.call_action("get_msg", message_id=msg_id)
                if isinstance(res, dict):
                    sender_obj = res.get("sender") if isinstance(res.get("sender"), dict) else {}
                    for cand in (sender_obj.get("user_id"), res.get("user_id")):
                        val = str(cand or "").strip()
                        if QQ_UID_RE.fullmatch(val):
                            return val
            except Exception as exc:
                logger.warning("avatar reply get_msg fallback failed: %s", type(exc).__name__)
    return ""


def _extract_at_user_ids(event: Any) -> list[str]:
    messages = event.get_messages() if hasattr(event, "get_messages") else []
    if not isinstance(messages, list):
        return []
    result: list[str] = []
    seen: set[str] = set()
    for comp in messages:
        if type(comp).__name__.lower() != "at":
            continue
        qq = str(getattr(comp, "qq", "") or "").strip()
        if QQ_UID_RE.fullmatch(qq) and qq not in seen:
            seen.add(qq)
            result.append(qq)
    return result


async def _napcat_verify_group_member(bot: Any, group_id: str, user_id: str) -> bool:
    if bot is None or not hasattr(bot, "call_action"):
        return False
    try:
        res = await bot.call_action(
            "get_group_member_info",
            group_id=int(group_id) if group_id.isdigit() else group_id,
            user_id=int(user_id) if user_id.isdigit() else user_id,
            no_cache=False,
        )
        return isinstance(res, dict) and str(res.get("user_id", "") or "").strip() == str(user_id)
    except Exception:
        return False


async def _napcat_verify_group_exists(bot: Any, group_id: str) -> bool | None:
    """Return True if verified, False if explicitly not found, None if unverifiable."""
    if bot is None or not hasattr(bot, "call_action"):
        return None
    try:
        res = await bot.call_action(
            "get_group_info",
            group_id=int(group_id) if group_id.isdigit() else group_id,
            no_cache=False,
        )
        if isinstance(res, dict) and str(res.get("group_id", "") or "").strip() == str(group_id):
            return True
        return None
    except Exception:
        return None


async def _napcat_verify_stranger_exists(bot: Any, user_id: str) -> bool | None:
    """Return True if verified, False if explicitly invalid, None if unverifiable."""
    if bot is None or not hasattr(bot, "call_action"):
        return None
    try:
        res = await bot.call_action(
            "get_stranger_info",
            user_id=int(user_id) if user_id.isdigit() else user_id,
            no_cache=False,
        )
        if isinstance(res, dict) and str(res.get("user_id", "") or "").strip() == str(user_id):
            return True
        return None
    except Exception:
        return None


async def expand_and_authorize_avatar_ref(
    context: Any,
    event: Any,
    ref: str,
    *,
    remaining_slots: int,
) -> tuple[list[ResolvedAvatarTarget], bool]:
    """Expand a single qq_avatar:* or group_avatar:* ref into authorized concrete targets.

    Returns (targets, truncated).
    """
    if not is_qq_platform(event):
        return (
            [
                ResolvedAvatarTarget(
                    original_ref=ref,
                    canonical_ref=ref,
                    kind="qq_avatar" if ref.startswith("qq_avatar:") else "group_avatar",
                    target_id="",
                    verified=False,
                    error="当前平台不是 QQ（aiocqhttp/NapCat），不支持拉取 QQ/群头像。",
                )
            ],
            False,
        )

    bot = _resolve_bot_client(context, event)
    is_super = _is_super_admin(context, event)
    group_id = str(event.get_group_id() if hasattr(event, "get_group_id") else "").strip()
    sender_id = str(event.get_sender_id() if hasattr(event, "get_sender_id") else "").strip()
    self_id = await _resolve_self_id(event, bot)

    if ref.startswith("group_avatar:"):
        target = ref[len("group_avatar:") :].strip()
        if target == "current":
            if not group_id:
                return (
                    [
                        ResolvedAvatarTarget(
                            original_ref=ref,
                            canonical_ref=ref,
                            kind="group_avatar",
                            target_id="",
                            verified=False,
                            error="当前为私聊，没有当前群聊；如需查看群头像请在群聊中使用或由超管指定群号。",
                        )
                    ],
                    False,
                )
            gid = group_id
        elif QQ_GID_RE.fullmatch(target):
            gid = target
        else:
            return (
                [
                    ResolvedAvatarTarget(
                        original_ref=ref,
                        canonical_ref=ref,
                        kind="group_avatar",
                        target_id="",
                        verified=False,
                        error="group_avatar 格式不正确：请使用 group_avatar:current 或 5~12 位纯数字群号（不能传群名）。",
                    )
                ],
                False,
            )

        if not is_super:
            if not group_id:
                return (
                    [
                        ResolvedAvatarTarget(
                            original_ref=ref,
                            canonical_ref=f"group_avatar:{gid}",
                            kind="group_avatar",
                            target_id=gid,
                            verified=False,
                            error="私聊普通用户不支持查询群头像。",
                        )
                    ],
                    False,
                )
            if gid != group_id:
                return (
                    [
                        ResolvedAvatarTarget(
                            original_ref=ref,
                            canonical_ref=f"group_avatar:{gid}",
                            kind="group_avatar",
                            target_id=gid,
                            verified=False,
                            error="普通群成员仅允许查看当前群的群头像，禁止跨群查询。",
                        )
                    ],
                    False,
                )
            return (
                [
                    ResolvedAvatarTarget(
                        original_ref=ref,
                        canonical_ref=f"group_avatar:{gid}",
                        kind="group_avatar",
                        target_id=gid,
                        verified=True,
                    )
                ],
                False,
            )

        # Super admin: verify group existence via NapCat; external groups may be unverifiable
        if gid == group_id:
            verified = True
        else:
            v = await _napcat_verify_group_exists(bot, gid)
            verified = bool(v)
        return (
            [
                ResolvedAvatarTarget(
                    original_ref=ref,
                    canonical_ref=f"group_avatar:{gid}",
                    kind="group_avatar",
                    target_id=gid,
                    verified=verified,
                )
            ],
            False,
        )

    # qq_avatar:*
    target = ref[len("qq_avatar:") :].strip()
    truncated = False
    is_reply_anchor = False
    uids: list[str] = []

    if target == "sender":
        if not QQ_UID_RE.fullmatch(sender_id):
            return (
                [
                    ResolvedAvatarTarget(
                        original_ref=ref,
                        canonical_ref=ref,
                        kind="qq_avatar",
                        target_id="",
                        verified=False,
                        error="无法解析当前发言者的有效 QQ 号。",
                    )
                ],
                False,
            )
        uids = [sender_id]
    elif target == "self":
        if not QQ_UID_RE.fullmatch(self_id):
            return (
                [
                    ResolvedAvatarTarget(
                        original_ref=ref,
                        canonical_ref=ref,
                        kind="qq_avatar",
                        target_id="",
                        verified=False,
                        error="无法解析机器人自身的有效 QQ 号。",
                    )
                ],
                False,
            )
        uids = [self_id]
    elif target == "reply":
        reply_uid = await _resolve_reply_sender_id(event, bot)
        if not reply_uid:
            return (
                [
                    ResolvedAvatarTarget(
                        original_ref=ref,
                        canonical_ref=ref,
                        kind="qq_avatar",
                        target_id="",
                        verified=False,
                        error="当前消息未引用其他消息，或无法从引用消息中解析发送者 QQ 号。",
                    )
                ],
                False,
            )
        is_reply_anchor = True
        uids = [reply_uid]
    elif target == "at":
        raw_ats = _extract_at_user_ids(event)
        if not raw_ats:
            return (
                [
                    ResolvedAvatarTarget(
                        original_ref=ref,
                        canonical_ref=ref,
                        kind="qq_avatar",
                        target_id="",
                        verified=False,
                        error="当前消息未 @ 任何成员；请改用 qq_avatar:sender、qq_avatar:reply 或直接指定 QQ 号。",
                    )
                ],
                False,
            )
        filtered = [u for u in raw_ats if u != self_id]
        if not filtered:
            return (
                [
                    ResolvedAvatarTarget(
                        original_ref=ref,
                        canonical_ref=ref,
                        kind="qq_avatar",
                        target_id="",
                        verified=False,
                        error="当前消息仅 @ 了机器人自身；如需查看机器人头像，请改用 qq_avatar:self。",
                    )
                ],
                False,
            )
        if remaining_slots > 0 and len(filtered) > remaining_slots:
            filtered = filtered[:remaining_slots]
            truncated = True
        uids = filtered
    elif QQ_UID_RE.fullmatch(target):
        uids = [target]
    else:
        return (
            [
                ResolvedAvatarTarget(
                    original_ref=ref,
                    canonical_ref=ref,
                    kind="qq_avatar",
                    target_id="",
                    verified=False,
                    error="qq_avatar 格式不正确：请使用 qq_avatar:sender|self|reply|at 或 5~11 位纯数字 QQ 号（不能传昵称）。",
                )
            ],
            False,
        )

    out: list[ResolvedAvatarTarget] = []
    for uid in uids:
        canon = f"qq_avatar:{uid}"
        if is_super:
            if uid in (sender_id, self_id) or (group_id and await _napcat_verify_group_member(bot, group_id, uid)):
                verified = True
            else:
                verified = bool(await _napcat_verify_stranger_exists(bot, uid))
            out.append(
                ResolvedAvatarTarget(
                    original_ref=ref,
                    canonical_ref=canon,
                    kind="qq_avatar",
                    target_id=uid,
                    verified=verified,
                )
            )
            continue

        # Non-super-admin
        if not group_id:
            # Private chat: only sender, self, or reply anchor allowed
            if uid in (sender_id, self_id) or is_reply_anchor:
                out.append(
                    ResolvedAvatarTarget(
                        original_ref=ref,
                        canonical_ref=canon,
                        kind="qq_avatar",
                        target_id=uid,
                        verified=True,
                    )
                )
            else:
                out.append(
                    ResolvedAvatarTarget(
                        original_ref=ref,
                        canonical_ref=canon,
                        kind="qq_avatar",
                        target_id=uid,
                        verified=False,
                        error="私聊普通用户仅允许查看自己、机器人或被引用消息的头像，禁止盲查第三方 QQ。",
                    )
                )
        else:
            # Group chat: only self/sender or verified member of current group
            if uid in (sender_id, self_id):
                out.append(
                    ResolvedAvatarTarget(
                        original_ref=ref,
                        canonical_ref=canon,
                        kind="qq_avatar",
                        target_id=uid,
                        verified=True,
                    )
                )
            else:
                is_member = await _napcat_verify_group_member(bot, group_id, uid)
                if is_member:
                    out.append(
                        ResolvedAvatarTarget(
                            original_ref=ref,
                            canonical_ref=canon,
                            kind="qq_avatar",
                            target_id=uid,
                            verified=True,
                        )
                    )
                else:
                    out.append(
                        ResolvedAvatarTarget(
                            original_ref=ref,
                            canonical_ref=canon,
                            kind="qq_avatar",
                            target_id=uid,
                            verified=False,
                            error="普通群成员仅允许查看本群成员的头像，禁止查询非本群 QQ。",
                        )
                    )
    return out, truncated
