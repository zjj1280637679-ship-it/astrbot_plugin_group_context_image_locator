from __future__ import annotations

import asyncio
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
from typing import Any
import unittest

PLUGIN_DIR = Path(__file__).resolve().parent
PLUGINS_PARENT = PLUGIN_DIR.parent
ASTRBOT_CORE = PLUGIN_DIR.parents[2]
for p in (str(ASTRBOT_CORE), str(PLUGINS_PARENT)):
    if p not in sys.path:
        sys.path.insert(0, p)

from astrbot_plugin_group_context_image_locator.avatar import (  # noqa: E402
    AvatarCache,
    AvatarFetcher,
    AvatarRateLimitError,
    AvatarSecurityError,
    MAX_AVATAR_BYTES,
    RATE_LIMIT_MAX_MISSES,
    detect_avatar_mime,
    is_animated_gif,
    validate_avatar_url,
)
from astrbot_plugin_group_context_image_locator.main import (  # noqa: E402
    GroupContextImageLocatorPlugin,
    TOOL_NAME,
    _normalize_refs,
    _scope_for_event,
)
from astrbot_plugin_group_context_image_locator.store import ImageLocatorStore  # noqa: E402

SAMPLE_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
SAMPLE_JPG = b"\xff\xd8\xff\xe0" + b"\x00" * 32
# Minimal 1-frame static GIF89a
STATIC_GIF = (
    b"GIF89a"
    b"\x01\x00\x01\x00\x00\x00\x00"  # LSD (no GCT)
    b"\x2c\x00\x00\x00\x00\x01\x00\x01\x00\x00"  # Frame 1
    b"\x02\x02\x4c\x01\x00"  # LZW data
    b"\x3b"  # Trailer
)
# Minimal 2-frame animated GIF89a
ANIMATED_GIF = (
    b"GIF89a"
    b"\x01\x00\x01\x00\x00\x00\x00"
    b"\x2c\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02\x4c\x01\x00"
    b"\x2c\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02\x4c\x01\x00"
    b"\x3b"
)


class FakeStreamContent:
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks

    async def iter_chunked(self, _size: int):
        for c in self._chunks:
            yield c


class FakeHTTPResponse:
    def __init__(
        self,
        status: int = 200,
        body: bytes | list[bytes] = SAMPLE_PNG,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.status = status
        self.headers = headers or {}
        chunks = body if isinstance(body, list) else [body]
        self.content = FakeStreamContent(chunks)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_a):
        return False


class FakeHTTPSession:
    def __init__(self, handler) -> None:
        self._handler = handler

    def get(self, url: str, *, allow_redirects: bool = False):
        assert allow_redirects is False, "allow_redirects MUST be False"
        return self._handler(url)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_a):
        return False


class FakeBot:
    def __init__(
        self,
        *,
        group_members: set[tuple[str, str]] | None = None,
        known_groups: set[str] | None = None,
        known_strangers: set[str] | None = None,
        msgs: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        self.group_members = group_members or set()
        self.known_groups = known_groups or set()
        self.known_strangers = known_strangers or set()
        self.msgs = msgs or {}
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def call_action(self, action: str, **kwargs: Any) -> Any:
        self.calls.append((action, kwargs))
        if action == "get_group_member_info":
            gid = str(kwargs.get("group_id", ""))
            uid = str(kwargs.get("user_id", ""))
            if (gid, uid) in self.group_members:
                return {"group_id": gid, "user_id": uid, "role": "member"}
            raise RuntimeError("member not found")
        if action == "get_group_info":
            gid = str(kwargs.get("group_id", ""))
            if gid in self.known_groups:
                return {"group_id": gid, "group_name": "TestGroup"}
            raise RuntimeError("group not found")
        if action == "get_stranger_info":
            uid = str(kwargs.get("user_id", ""))
            if uid in self.known_strangers:
                return {"user_id": uid, "nickname": "TestUser"}
            raise RuntimeError("stranger not found")
        if action == "get_msg":
            mid = str(kwargs.get("message_id", ""))
            return self.msgs.get(mid, {})
        if action == "get_login_info":
            return {"user_id": 900001}
        return {}


class FakeAt:
    def __init__(self, qq: str) -> None:
        self.qq = qq


FakeAt.__name__ = "At"


class FakeReply:
    def __init__(self, *, sender_id: str = "", id: str = "") -> None:
        self.sender_id = sender_id
        self.id = id


FakeReply.__name__ = "Reply"


class FakeEvent:
    def __init__(
        self,
        *,
        platform: str = "aiocqhttp",
        self_id: str = "900001",
        group_id: str = "500001",
        sender_id: str = "100001",
        is_admin: bool = False,
        messages: list[Any] | None = None,
        bot: FakeBot | None = None,
    ) -> None:
        self._platform = platform
        self._self_id = self_id
        self._group_id = group_id
        self._sender_id = sender_id
        self._is_admin = is_admin
        self._messages = messages or []
        self.bot = bot
        self.unified_msg_origin = (
            f"{platform}:GroupMessage:{group_id}"
            if group_id
            else f"{platform}:FriendMessage:{sender_id}"
        )
        self.sent_chains: list[Any] = []
        self._extras: dict[str, Any] = {}

    def get_platform_id(self) -> str:
        return self._platform

    def get_platform_name(self) -> str:
        return self._platform

    def get_self_id(self) -> str:
        return self._self_id

    def get_group_id(self) -> str:
        return self._group_id

    def get_sender_id(self) -> str:
        return self._sender_id

    def is_admin(self) -> bool:
        return self._is_admin

    def get_messages(self) -> list[Any]:
        return self._messages

    def get_extra(self, key: str, default=None):
        return self._extras.get(key, default)

    def set_extra(self, key: str, value: Any) -> None:
        self._extras[key] = value

    async def send(self, chain: Any) -> None:
        self.sent_chains.append(chain)


class FakeContext:
    def __init__(self, admins: list[str] | None = None) -> None:
        self._admins = admins or ["999999"]
        self.platform_manager = SimpleNamespace(platform_insts=[])

    def get_config(self, **_kwargs: Any) -> dict[str, Any]:
        return {"admins_id": self._admins}


def _make_plugin(
    td: Path,
    *,
    http_handler=None,
    config: dict[str, Any] | None = None,
    admins: list[str] | None = None,
) -> GroupContextImageLocatorPlugin:
    ctx = FakeContext(admins=admins)
    cfg = {
        "max_images_per_call": 5,
        "enable_qq_avatar": True,
        "avatar_cache_ttl_seconds": 300,
        **(config or {}),
    }
    plugin = GroupContextImageLocatorPlugin.__new__(GroupContextImageLocatorPlugin)
    plugin.context = ctx
    plugin.config = cfg
    plugin.store = ImageLocatorStore(td)
    plugin.avatar_cache = AvatarCache(td / "avatar_cache")
    factory = (lambda: FakeHTTPSession(http_handler)) if http_handler else None
    plugin.avatar_fetcher = AvatarFetcher(plugin.avatar_cache, session_factory=factory)
    plugin._cleanup_lock = asyncio.Lock()
    plugin._last_cleanup = 0.0
    return plugin


class TestQQAvatarExtension(unittest.IsolatedAsyncioTestCase):
    async def test_01_semantic_anchors_and_mixed_ctximg_order(self) -> None:
        """Group 1: sender/self/reply(+get_msg)/at(strip self, @Bot only, truncate)/current + mixed order + no local_path."""
        self.assertEqual(
            _normalize_refs([" qq_avatar：@100001 ", "GROUP_AVATAR：current", "abcdef0123456789"]),
            ["qq_avatar:100001", "group_avatar:current", "ctximg:abcdef0123456789"],
        )

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            bot = FakeBot(
                group_members={
                    ("500001", "100001"),
                    ("500001", "200002"),
                    ("500001", "200003"),
                    ("500001", "200004"),
                    ("500001", "200005"),
                },
                msgs={"m_777": {"sender": {"user_id": 200002}}},
            )
            plugin = _make_plugin(
                Path(td),
                http_handler=lambda url: FakeHTTPResponse(200, SAMPLE_JPG if "p.qlogo.cn" in url else SAMPLE_PNG),
                config={"max_images_per_call": 3},
            )
            ev = FakeEvent(
                group_id="500001",
                sender_id="100001",
                bot=bot,
                messages=[FakeReply(id="m_777")],
            )
            # Put one ctximg in store
            scope = _scope_for_event(ev)
            plugin.store.put(
                scope=scope,
                locator="ctximg:0123456789abcdef",
                message_id="m1",
                image_index=0,
                source="",
                data=SAMPLE_PNG,
                mime_type="image/png",
            )

            # Mixed order: ctximg -> qq_avatar:reply (via get_msg fallback) -> group_avatar:current
            res = await plugin.qq_context_image(
                ev,
                refs=["ctximg:0123456789abcdef", "qq_avatar:reply", "group_avatar:current"],
                action="inspect",
            )
            self.assertFalse(res.isError)
            manifest = res.structuredContent["results"]
            self.assertEqual(
                [r["ref"] for r in manifest],
                ["ctximg:0123456789abcdef", "qq_avatar:200002", "group_avatar:500001"],
            )
            self.assertEqual([r["image_ordinal"] for r in manifest], [1, 2, 3])
            for r in manifest:
                self.assertNotIn("local_path", r)

            # @Bot only -> self-healing hint to use qq_avatar:self
            ev_only_bot = FakeEvent(group_id="500001", sender_id="100001", self_id="900001", bot=bot, messages=[FakeAt("900001")])
            res_bot = await plugin.qq_context_image(ev_only_bot, refs=["qq_avatar:at"], action="inspect")
            self.assertTrue(res_bot.isError)
            self.assertIn("qq_avatar:self", res_bot.structuredContent["results"][0]["error"])

            # @multiple (includes self_id + 4 others) with max_images_per_call=3 -> strips self_id and truncates with flag
            ev_many = FakeEvent(
                group_id="500001",
                sender_id="100001",
                self_id="900001",
                bot=bot,
                messages=[FakeAt("900001"), FakeAt("200002"), FakeAt("200003"), FakeAt("200004"), FakeAt("200005")],
            )
            res_many = await plugin.qq_context_image(ev_many, refs=["qq_avatar:at"], action="inspect")
            self.assertFalse(res_many.isError)
            self.assertTrue(res_many.structuredContent.get("truncated"))
            self.assertEqual(
                [r["ref"] for r in res_many.structuredContent["results"]],
                ["qq_avatar:200002", "qq_avatar:200003", "qq_avatar:200004"],
            )

            # Nickname instead of QQ digits -> structured self-healing error
            res_nick = await plugin.qq_context_image(ev, refs=["qq_avatar:张三"], action="inspect")
            self.assertTrue(res_nick.isError)
            self.assertIn("不能传昵称", res_nick.structuredContent["results"][0]["error"])

    async def test_02_permission_matrix_and_private_scope_isolation(self) -> None:
        """Group 2: group normal, private normal (+ scope isolation), super admin cross-group."""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            bot = FakeBot(
                group_members={("500001", "100001"), ("500001", "200002")},
                known_groups={"500001"},
                known_strangers={"777777"},
            )
            plugin = _make_plugin(
                Path(td),
                http_handler=lambda _u: FakeHTTPResponse(200, SAMPLE_PNG),
                admins=["999999"],
            )

            # Private scope collision fix check
            ev_p1 = FakeEvent(group_id="", sender_id="100001", bot=bot)
            ev_p2 = FakeEvent(group_id="", sender_id="200002", bot=bot)
            self.assertNotEqual(_scope_for_event(ev_p1), _scope_for_event(ev_p2))

            # Private normal user: sender/self allowed, group_avatar & third-party QQ blocked
            res_p_ok = await plugin.qq_context_image(ev_p1, refs=["qq_avatar:sender", "qq_avatar:self"])
            self.assertFalse(res_p_ok.isError)
            res_p_deny = await plugin.qq_context_image(ev_p1, refs=["group_avatar:500001", "qq_avatar:777777"])
            self.assertTrue(res_p_deny.isError)
            self.assertEqual([r["status"] for r in res_p_deny.structuredContent["results"]], ["unavailable", "unavailable"])

            # Group normal user: external group & non-member blocked; group member allowed
            ev_g = FakeEvent(group_id="500001", sender_id="100001", bot=bot)
            res_g_deny = await plugin.qq_context_image(ev_g, refs=["group_avatar:600002", "qq_avatar:777777"])
            self.assertTrue(res_g_deny.isError)
            res_g_ok = await plugin.qq_context_image(ev_g, refs=["qq_avatar:200002", "group_avatar:current"])
            self.assertFalse(res_g_ok.isError)

            # Super admin: cross-group allowed; verified=True for known stranger, verified=False for unknown external group
            ev_admin = FakeEvent(group_id="500001", sender_id="999999", is_admin=True, bot=bot)
            res_adm = await plugin.qq_context_image(ev_admin, refs=["qq_avatar:777777", "group_avatar:600002"])
            self.assertFalse(res_adm.isError)
            r0, r1 = res_adm.structuredContent["results"]
            self.assertTrue(r0["verified"])
            self.assertFalse(r1["verified"])

    async def test_03_ssrf_size_magic_rate_limit_and_dedup(self) -> None:
        """Group 3: SSRF whitelist/redirect/HTTPS, >8MiB abort, HTML masquerade, rate limit, per-key dedup."""
        # URL validator checks
        validate_avatar_url("https://q1.qlogo.cn/g?b=qq&nk=100001&s=640")
        for bad in (
            "http://q1.qlogo.cn/g?b=qq&nk=100001&s=640",
            "https://q1.qlogo.cn:8443/g?b=qq&nk=100001&s=640",
            "https://evil.example.com/avatar.png",
            "https://127.0.0.1/avatar.png",
            "https://user:pass@q1.qlogo.cn/a.png",
        ):
            with self.assertRaises(AvatarSecurityError):
                validate_avatar_url(bad)

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            # 1) 302 redirect to non-whitelist host blocked
            cache = AvatarCache(Path(td) / "c1")
            fetcher_redir = AvatarFetcher(
                cache,
                session_factory=lambda: FakeHTTPSession(
                    lambda _u: FakeHTTPResponse(302, b"", headers={"Location": "https://evil.example.com/x.png"})
                ),
            )
            with self.assertRaises(AvatarSecurityError):
                await fetcher_redir.fetch("qq_avatar", "100001", session_scope="s1")

            # 2) Streaming > 8 MiB aborted
            big_chunks = [b"\x89PNG\r\n\x1a\n" + b"A" * (1024 * 1024)] * 9
            fetcher_big = AvatarFetcher(
                cache,
                session_factory=lambda: FakeHTTPSession(lambda _u: FakeHTTPResponse(200, big_chunks)),
            )
            with self.assertRaises(AvatarSecurityError):
                await fetcher_big.fetch("qq_avatar", "100002", session_scope="s2")

            # 3) HTML masquerading as image blocked
            fetcher_html = AvatarFetcher(
                cache,
                session_factory=lambda: FakeHTTPSession(lambda _u: FakeHTTPResponse(200, b"<html>not an image</html>")),
            )
            with self.assertRaises(AvatarSecurityError):
                await fetcher_html.fetch("qq_avatar", "100003", session_scope="s3")

            # 4) Per-key concurrent dedup: 5 concurrent fetches -> 1 HTTP call
            call_count = 0

            def counting_handler(_u: str):
                nonlocal call_count
                call_count += 1
                return FakeHTTPResponse(200, SAMPLE_PNG)

            fetcher_dedup = AvatarFetcher(
                AvatarCache(Path(td) / "c2"),
                session_factory=lambda: FakeHTTPSession(counting_handler),
            )
            await asyncio.gather(
                *[fetcher_dedup.fetch("qq_avatar", "100009", session_scope="s_dedup") for _ in range(5)]
            )
            self.assertEqual(call_count, 1)

            # 5) Session rate limit (max 20 misses per 60s)
            fetcher_rl = AvatarFetcher(
                AvatarCache(Path(td) / "c3"),
                session_factory=lambda: FakeHTTPSession(lambda _u: FakeHTTPResponse(200, SAMPLE_PNG)),
            )
            for i in range(RATE_LIMIT_MAX_MISSES):
                await fetcher_rl.fetch("qq_avatar", str(300000 + i), session_scope="s_rl")
            with self.assertRaises(AvatarRateLimitError):
                await fetcher_rl.fetch("qq_avatar", "399999", session_scope="s_rl")

    async def test_04_cache_ttl_zero_plaintext_gif_delivery_and_non_qq(self) -> None:
        """Group 4: TTL expiry, zero plaintext QQ on disk, animated GIF, original_file name, non-QQ, gate & zero SQLite."""
        self.assertFalse(is_animated_gif(STATIC_GIF))
        self.assertTrue(is_animated_gif(ANIMATED_GIF))
        self.assertEqual(detect_avatar_mime(ANIMATED_GIF), "image/gif")

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            td_path = Path(td)
            # TTL expiration refresh check
            cache = AvatarCache(td_path / "ttl_cache")
            e1 = cache.put("qq_avatar", "100001", SAMPLE_PNG, "image/png", ttl_seconds=30, now=100.0)
            self.assertIsNotNone(cache.get("qq_avatar", "100001", now=120.0))
            self.assertIsNone(cache.get("qq_avatar", "100001", now=131.0))
            # Zero plaintext QQ ID anywhere in avatar_cache filenames
            all_names = [str(p.relative_to(td_path / "ttl_cache")) for p in (td_path / "ttl_cache").rglob("*")]
            self.assertFalse(any("100001" in n for n in all_names))
            self.assertTrue(e1.file_path.name.endswith(".png"))

            # Animated GIF inspect + send(original_file) transient semantic filename
            bot = FakeBot(group_members={("500001", "100001")})
            plugin = _make_plugin(
                td_path / "plug",
                http_handler=lambda url: FakeHTTPResponse(200, ANIMATED_GIF if "nk=" in url else SAMPLE_PNG),
            )
            ev = FakeEvent(group_id="500001", sender_id="100001", bot=bot)
            res_ins = await plugin.qq_context_image(ev, refs=["qq_avatar:sender"], action="inspect")
            self.assertFalse(res_ins.isError)
            self.assertTrue(res_ins.structuredContent["results"][0]["is_animated"])
            self.assertEqual(res_ins.structuredContent["results"][0]["mime_type"], "image/gif")

            res_send = await plugin.qq_context_image(
                ev, refs=["qq_avatar:sender", "group_avatar:current"], action="send", delivery="original_file"
            )
            self.assertFalse(res_send.isError)
            self.assertEqual(res_send.structuredContent["sent"], 2)
            sent_names = [c.chain[0].name for c in ev.sent_chains]
            self.assertEqual(sent_names, ["qq_avatar_100001.gif", "group_avatar_500001.png"])

            # Verify ZERO writes to store.py SQLite!
            sqlite_res = plugin.store.resolve_many(_scope_for_event(ev), ["qq_avatar:100001"])
            self.assertIsNone(sqlite_res[0].image)

            # Non-QQ platform graceful degradation
            ev_tg = FakeEvent(platform="telegram", group_id="500001", sender_id="100001", bot=None)
            res_tg = await plugin.qq_context_image(ev_tg, refs=["qq_avatar:sender"], action="inspect")
            self.assertTrue(res_tg.isError)
            self.assertIn("不是 QQ", res_tg.structuredContent["results"][0]["error"])

            # gate_locator_tool allows avatar keywords when only_expose_when_referenced=True
            plugin.config["only_expose_when_referenced"] = True
            removed: list[str] = []
            req_av = SimpleNamespace(
                prompt="帮我看看群头像长啥样",
                contexts=[],
                extra_user_content_parts=[],
                func_tool=SimpleNamespace(remove_tool=removed.append),
            )
            await plugin.gate_locator_tool(ev, req_av)
            self.assertEqual(removed, [])

            req_plain = SimpleNamespace(
                prompt="今天天气不错",
                contexts=[],
                extra_user_content_parts=[],
                func_tool=SimpleNamespace(remove_tool=removed.append),
            )
            await plugin.gate_locator_tool(ev, req_plain)
            self.assertIn(TOOL_NAME, removed)


if __name__ == "__main__":
    unittest.main(verbosity=2)
