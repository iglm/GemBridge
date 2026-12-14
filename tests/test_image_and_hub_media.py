"""Unit and ASGI tests for image dimension parsing, files_read_image metadata, and MCP Hub media fallback."""

from __future__ import annotations

import asyncio
import base64
from contextlib import asynccontextmanager
import io
import json
import os
from pathlib import Path
import re
import secrets
import struct
import subprocess
import tempfile
import unittest
from unittest import mock
import urllib.error
import urllib.request
from typing import Any

from starlette.applications import Starlette

from gateway import config as cfg, file_ops, mcp_hub, task_gateway, vision_bridge


def _make_png(width: int, height: int) -> bytes:
    ihdr_data = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + struct.pack(">I", len(ihdr_data)) + b"IHDR" + ihdr_data + b"\x00\x00\x00\x00"


def _make_gif(width: int, height: int, version: bytes = b"GIF89a") -> bytes:
    return version + struct.pack("<HH", width, height) + b"\x00\x00\x00;"


def _make_jpeg(width: int, height: int, sof_marker: int = 0xC0) -> bytes:
    # SOI + APP0 + padding 0xFFs + DQT + SOFn + SOS + EOI
    app0_body = b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
    app0 = b"\xff\xe0" + struct.pack(">H", len(app0_body) + 2) + app0_body
    dqt = b"\xff\xff\xff\xdb" + struct.pack(">H", 6) + b"\x00\x01\x02\x03"
    sof_body = struct.pack(">BHHB", 8, height, width, 3) + b"\x01\x11\x00"
    sof = bytes([0xFF, sof_marker]) + struct.pack(">H", len(sof_body) + 2) + sof_body
    return b"\xff\xd8" + app0 + b"\xff\x01" + dqt + sof + b"\xff\xda\x00\x08\x01\x01\x00\x00\x3f\x00\xff\xd9"


def _make_webp_vp8(width: int, height: int, scale_bits: int = 0) -> bytes:
    # 3-byte keyframe tag (bit0=0), start code 9d 01 2a, 14-bit w/h + 2-bit scale
    payload = (
        b"\x10\x00\x00"
        + b"\x9d\x01\x2a"
        + struct.pack("<HH", (width & 0x3FFF) | ((scale_bits & 0x3) << 14), (height & 0x3FFF) | ((scale_bits & 0x3) << 14))
    )
    chunk = b"VP8 " + struct.pack("<I", len(payload)) + payload
    return b"RIFF" + struct.pack("<I", 4 + len(chunk)) + b"WEBP" + chunk


def _make_webp_vp8l(width: int, height: int) -> bytes:
    bits = ((width - 1) & 0x3FFF) | (((height - 1) & 0x3FFF) << 14) | (1 << 28)
    payload = b"\x2f" + struct.pack("<I", bits)
    chunk = b"VP8L" + struct.pack("<I", len(payload)) + payload
    return b"RIFF" + struct.pack("<I", 4 + len(chunk)) + b"WEBP" + chunk


def _make_webp_vp8x(width: int, height: int) -> bytes:
    wm1 = width - 1
    hm1 = height - 1
    payload = (
        b"\x10\x00\x00\x00"
        + bytes([wm1 & 0xFF, (wm1 >> 8) & 0xFF, (wm1 >> 16) & 0xFF])
        + bytes([hm1 & 0xFF, (hm1 >> 8) & 0xFF, (hm1 >> 16) & 0xFF])
    )
    chunk = b"VP8X" + struct.pack("<I", len(payload)) + payload
    return b"RIFF" + struct.pack("<I", 4 + len(chunk)) + b"WEBP" + chunk


async def _asgi_post_json(
    app: Starlette,
    path: str,
    payload: dict[str, Any],
    headers: dict[str, str] | None = None,
    port: int = 18787,
) -> tuple[int, dict[str, str], bytes]:
    body = json.dumps(payload).encode("utf-8")
    raw_headers = [
        (b"host", f"127.0.0.1:{port}".encode("ascii")),
        (b"content-type", b"application/json"),
        (b"content-length", str(len(body)).encode("ascii")),
    ]
    for k, v in (headers or {}).items():
        raw_headers.append((k.lower().encode("latin-1"), v.encode("latin-1")))
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "headers": raw_headers,
        "client": ("127.0.0.1", 54321),
        "server": ("127.0.0.1", port),
    }
    sent = False
    resp_done = asyncio.Event()

    async def receive() -> dict[str, Any]:
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        await resp_done.wait()
        return {"type": "http.disconnect"}

    status = 500
    resp_headers: dict[str, str] = {}
    chunks: list[bytes] = []

    async def send(msg: dict[str, Any]) -> None:
        nonlocal status
        if msg["type"] == "http.response.start":
            status = int(msg["status"])
            for hk, hv in msg.get("headers", []):
                resp_headers[hk.decode("latin-1").lower()] = hv.decode("latin-1")
        elif msg["type"] == "http.response.body":
            chunks.append(msg.get("body", b""))
            if not msg.get("more_body", False):
                resp_done.set()

    await app(scope, receive, send)
    return status, resp_headers, b"".join(chunks)


@asynccontextmanager
async def _asgi_lifespan(app: Starlette):
    in_q: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    out_q: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    scope = {"type": "lifespan", "asgi": {"version": "3.0", "spec_version": "2.0"}}
    task = asyncio.create_task(app(scope, in_q.get, out_q.put))
    try:
        await in_q.put({"type": "lifespan.startup"})
        started = await asyncio.wait_for(out_q.get(), timeout=10.0)
        if started.get("type") != "lifespan.startup.complete":
            raise RuntimeError(f"Unexpected lifespan startup event: {started!r}")
        yield
    finally:
        await in_q.put({"type": "lifespan.shutdown"})
        stopped = await asyncio.wait_for(out_q.get(), timeout=10.0)
        await asyncio.wait_for(task, timeout=10.0)
        if stopped.get("type") != "lifespan.shutdown.complete":
            raise RuntimeError(f"Unexpected lifespan shutdown event: {stopped!r}")


class TestImageDimensionsAndHubMedia(unittest.TestCase):
    def test_parse_image_dimensions_all_four_formats(self) -> None:
        # PNG (1x1 real + synthetic)
        real_1x1_png = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
        )
        self.assertEqual(file_ops._parse_image_dimensions("image/png", real_1x1_png), (1, 1))
        self.assertEqual(file_ops._parse_image_dimensions("image/png", _make_png(1920, 1080)), (1920, 1080))

        # GIF87a and GIF89a
        self.assertEqual(file_ops._parse_image_dimensions("image/gif", _make_gif(320, 240, b"GIF87a")), (320, 240))
        self.assertEqual(file_ops._parse_image_dimensions("image/gif", _make_gif(800, 600, b"GIF89a")), (800, 600))

        # JPEG baseline SOF0 and progressive SOF2
        self.assertEqual(file_ops._parse_image_dimensions("image/jpeg", _make_jpeg(1280, 720, 0xC0)), (1280, 720))
        self.assertEqual(file_ops._parse_image_dimensions("image/jpeg", _make_jpeg(640, 480, 0xC2)), (640, 480))

        # WebP VP8 (with scale bits set), VP8L, and VP8X (>16384 canvas)
        self.assertEqual(file_ops._parse_image_dimensions("image/webp", _make_webp_vp8(1024, 768, scale_bits=3)), (1024, 768))
        self.assertEqual(file_ops._parse_image_dimensions("image/webp", _make_webp_vp8l(512, 384)), (512, 384))
        self.assertEqual(file_ops._parse_image_dimensions("image/webp", _make_webp_vp8x(20000, 12000)), (20000, 12000))

        # Real repository PNG asset sanity check if present
        repo_png = Path(__file__).resolve().parent.parent / "assets" / "console-overview-dark.png"
        if repo_png.is_file():
            w, h = file_ops._parse_image_dimensions("image/png", repo_png.read_bytes())
            self.assertIsInstance(w, int)
            self.assertIsInstance(h, int)
            assert w is not None and h is not None
            self.assertGreater(w, 100)
            self.assertGreater(h, 100)

    def test_parse_image_dimensions_fail_open_on_malformed_bytes(self) -> None:
        bad_cases = [
            ("image/png", b""),
            ("image/png", b"\x89PNG\r\n\x1a\n"),  # truncated before IHDR
            ("image/png", b"\x89PNG\r\n\x1a\n\x00\x00\x00\x0dXXXX" + struct.pack(">II", 10, 10)),
            ("image/png", _make_png(0, 10)),
            ("image/gif", b"GIF89a"),  # truncated before screen descriptor
            ("image/gif", _make_gif(0, 10)),
            ("image/jpeg", b"\xff\xd8\xff"),  # truncated header
            ("image/jpeg", b"\xff\xd8\xff\xd9"),  # EOI only
            ("image/jpeg", b"\xff\xd8\xff\xda\x00\x00"),  # SOS before SOF
            ("image/jpeg", b"\xff\xd8\xff\xe0\x00\x01"),  # invalid seg_len < 2
            ("image/jpeg", b"\xff\xd8\xff\xc0\x00\x04\x08\x00"),  # truncated SOF
            ("image/webp", b"RIFF\x04\x00\x00\x00WEBP"),  # no chunk
            ("image/webp", b"RIFF\x0c\x00\x00\x00WEBPVP8 \x00\x00\x00\x00"),  # truncated VP8
            ("image/webp", b"RIFF\x16\x00\x00\x00WEBPVP8 \x0a\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00"),  # bad sync
            ("image/webp", b"RIFF\x12\x00\x00\x00WEBPVP8L\x05\x00\x00\x00\x00\x00\x00\x00\x00"),  # bad 0x2f sig
            ("image/webp", b"RIFF\x12\x00\x00\x00WEBPVP8X\x04\x00\x00\x00\x00\x00\x00\x00"),  # truncated VP8X
            ("image/bmp", b"BM\x00\x00"),  # unsupported mime
        ]
        for mime, raw in bad_cases:
            with self.subTest(mime=mime, raw_len=len(raw)):
                self.assertEqual(file_ops._parse_image_dimensions(mime, raw), (None, None))

    def test_mcp_and_rest_files_read_image_metadata_and_fail_open(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gb_img_meta_") as td:
            root = Path(td)
            ws = root / "ws"
            home = root / "home"
            ws.mkdir()
            home.mkdir()

            ok_png = _make_png(640, 360)
            trunc_png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 6  # passes magic-byte check, fails IHDR parse
            (ws / "sample.png").write_bytes(ok_png)
            (ws / "trunc.png").write_bytes(trunc_png)

            token = secrets.token_hex(24)
            app = task_gateway.create_app(
                home_dir=home,
                env_overrides={
                    "TASK_GATEWAY_TOKEN": token,
                    "TASK_GATEWAY_WORKSPACE_ROOT": str(ws),
                    "TASK_GATEWAY_SECURITY_PROFILE": "readonly",
                    "TASK_GATEWAY_PORT": "18787",
                    "TASK_GATEWAY_ALLOW_DESKTOP_HANDOFF": "0",
                    "TASK_GATEWAY_ALLOW_SETUP_UI": "0",
                    "TASK_GATEWAY_TRUSTED_PROXY_HOPS": "1",
                },
            )
            auth_hdr = {"Authorization": f"Bearer {token}"}

            async def _exercise() -> None:
                async with _asgi_lifespan(app):
                    # 1. REST endpoint includes width/height on valid PNG
                    st, _h, body = await _asgi_post_json(
                        app, "/v1/files/read_image", {"path": "sample.png"}, headers=auth_hdr
                    )
                    self.assertEqual(st, 200)
                    rest_data = json.loads(body.decode("utf-8"))
                    self.assertTrue(rest_data["ok"])
                    self.assertEqual(rest_data["width"], 640)
                    self.assertEqual(rest_data["height"], 360)
                    self.assertEqual(base64.b64decode(rest_data["data_base64"]), ok_png)

                    # 2. REST endpoint fails open (200 OK without width/height) on header-only PNG
                    st_t, _ht, body_t = await _asgi_post_json(
                        app, "/v1/files/read_image", {"path": "trunc.png"}, headers=auth_hdr
                    )
                    self.assertEqual(st_t, 200)
                    trunc_data = json.loads(body_t.decode("utf-8"))
                    self.assertTrue(trunc_data["ok"])
                    self.assertNotIn("width", trunc_data)
                    self.assertNotIn("height", trunc_data)

                    # 3. MCP initialize + tools/call files_read_image on valid PNG
                    st_i, h_i, _ = await _asgi_post_json(
                        app,
                        "/mcp",
                        {
                            "jsonrpc": "2.0",
                            "id": 1,
                            "method": "initialize",
                            "params": {"protocolVersion": "2025-11-25"},
                        },
                        headers=auth_hdr,
                    )
                    self.assertEqual(st_i, 200)
                    sid = h_i.get("mcp-session-id", "")
                    self.assertTrue(sid)
                    mcp_hdr = {**auth_hdr, "Mcp-Session-Id": sid}

                    st_m, _hm, body_m = await _asgi_post_json(
                        app,
                        "/mcp",
                        {
                            "jsonrpc": "2.0",
                            "id": 2,
                            "method": "tools/call",
                            "params": {"name": "files_read_image", "arguments": {"path": "sample.png"}},
                        },
                        headers=mcp_hdr,
                    )
                    self.assertEqual(st_m, 200)
                    res = json.loads(body_m.decode("utf-8"))["result"]
                    self.assertFalse(res.get("isError"))
                    content = res["content"]
                    self.assertEqual(len(content), 2)
                    self.assertEqual(content[0]["type"], "text")
                    self.assertNotIn("data_base64", content[0]["text"])
                    meta = json.loads(content[0]["text"])
                    self.assertEqual(meta["width"], 640)
                    self.assertEqual(meta["height"], 360)
                    self.assertIn("ImageContent", meta["note"])
                    self.assertIn("Gemini Web", meta["note"])
                    self.assertEqual(content[1]["type"], "image")
                    self.assertEqual(content[1]["mimeType"], "image/png")
                    self.assertEqual(base64.b64decode(content[1]["data"]), ok_png)

                    # 4. MCP files_read_image on truncated-IHDR PNG fails open (still returns 2 blocks, no width/height)
                    st_mt, _hmt, body_mt = await _asgi_post_json(
                        app,
                        "/mcp",
                        {
                            "jsonrpc": "2.0",
                            "id": 3,
                            "method": "tools/call",
                            "params": {"name": "files_read_image", "arguments": {"path": "trunc.png"}},
                        },
                        headers=mcp_hdr,
                    )
                    self.assertEqual(st_mt, 200)
                    res_t = json.loads(body_mt.decode("utf-8"))["result"]
                    self.assertFalse(res_t.get("isError"))
                    meta_t = json.loads(res_t["content"][0]["text"])
                    self.assertNotIn("width", meta_t)
                    self.assertNotIn("height", meta_t)
                    self.assertIn("note", meta_t)
                    self.assertEqual(res_t["content"][1]["type"], "image")

            asyncio.run(_exercise())

    def test_mcp_hub_sanitize_prepends_text_note_for_media_only_results(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gb_hub_media_") as td:
            hub = mcp_hub.McpHub(home_dir=Path(td))
            b64_png = base64.b64encode(_make_png(120, 80)).decode("ascii")

            # 1. Pure image result -> prepends compact TextContent metadata note before ImageContent
            res_img = hub._sanitize_tool_result(
                {"content": [{"type": "image", "mimeType": "image/png", "data": b64_png}], "isError": False},
                extra_secrets=[],
            )
            self.assertEqual(len(res_img["content"]), 2)
            self.assertEqual(res_img["content"][0]["type"], "text")
            note_txt = res_img["content"][0]["text"]
            self.assertIn("[GemBridge Hub]", note_txt)
            self.assertIn("image/png", note_txt)
            self.assertIn("Gemini Web", note_txt)
            self.assertEqual(res_img["content"][1]["type"], "image")
            self.assertEqual(res_img["content"][1]["data"], b64_png)

            # 2. Mixed text + image result -> untouched (no duplicate note inserted)
            res_mixed = hub._sanitize_tool_result(
                {
                    "content": [
                        {"type": "text", "text": "Captured viewport screenshot."},
                        {"type": "image", "mimeType": "image/png", "data": b64_png},
                    ],
                    "isError": False,
                },
                extra_secrets=[],
            )
            self.assertEqual(len(res_mixed["content"]), 2)
            self.assertEqual(res_mixed["content"][0]["text"], "Captured viewport screenshot.")
            self.assertEqual(res_mixed["content"][1]["type"], "image")

            # 3. Oversized media omitted into a text block -> no extra fallback note prepended
            huge_b64 = "A" * ((mcp_hub.MAX_MEDIA_PAYLOAD_BYTES * 4 // 3) + 128)
            res_big = hub._sanitize_tool_result(
                {"content": [{"type": "image", "mimeType": "image/png", "data": huge_b64}], "isError": False},
                extra_secrets=[],
            )
            self.assertEqual(len(res_big["content"]), 1)
            self.assertEqual(res_big["content"][0]["type"], "text")
            self.assertIn("OMITTED image payload", res_big["content"][0]["text"])

    def test_vision_bridge_validators_gemini_openai_redirect_and_redaction(self) -> None:
        # 1. Strict validators reject bad inputs
        with self.assertRaises(ValueError):
            vision_bridge.normalize_vision_provider("anthropic", strict=True)
        with self.assertRaises(ValueError):
            vision_bridge.validate_vision_base_url("ftp://example.com", strict=True)
        with self.assertRaises(ValueError):
            vision_bridge.validate_vision_base_url("https://user:pass@example.com/v1", strict=True)
        with self.assertRaises(ValueError):
            vision_bridge.validate_vision_model("bad model with spaces", strict=True)
        with self.assertRaises(ValueError):
            vision_bridge.validate_vision_api_key("line1\nline2", strict=True)

        # 2. _NoRedirectHandler blocks redirects so keys never leak across hosts
        handler = vision_bridge._NoRedirectHandler()
        dummy_req = urllib.request.Request("https://generativelanguage.googleapis.com/v1beta/models/x:generateContent")
        with self.assertRaises(urllib.error.HTTPError):
            handler.redirect_request(dummy_req, io.BytesIO(b""), 302, "Found", {}, "https://evil.example/")

        # 3. Gemini REST call sends x-goog-api-key header (not query param) and skips thought parts
        fake_gem_key = "AIza" + "SyDummyVisionKeyForTest12345"
        captured_reqs: list[Any] = []

        class _FakeResp:
            def __init__(self, payload: dict[str, Any]) -> None:
                self._raw = json.dumps(payload).encode("utf-8")

            def read(self, _n: int = -1) -> bytes:
                return self._raw

            def __enter__(self) -> _FakeResp:
                return self

            def __exit__(self, *_a: Any) -> None:
                return None

        class _FakeOpener:
            def __init__(self, payload: dict[str, Any]) -> None:
                self._payload = payload

            def open(self, req: Any, timeout: float = 0) -> _FakeResp:
                captured_reqs.append(req)
                return _FakeResp(self._payload)

        gem_opener = _FakeOpener(
            {
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {"text": "internal hidden thought", "thought": True},
                                {"text": "CODE: 948271 above a blue circle and red square."},
                            ]
                        }
                    }
                ]
            }
        )
        b64_png = base64.b64encode(_make_png(320, 180)).decode("ascii")
        res_gem = vision_bridge.analyze_image_fallback(
            image_path=Path("sample.png"),
            mime="image/png",
            b64=b64_png,
            provider="gemini",
            model="gemini-2.5-flash",
            api_key=fake_gem_key,
            question="Read the code and shapes",
            opener=gem_opener,
        )
        self.assertEqual(res_gem["vision_provider"], "gemini")
        self.assertEqual(res_gem["vision_model"], "gemini-2.5-flash")
        self.assertIn("CODE: 948271", res_gem["vision_description"])
        self.assertNotIn("internal hidden thought", res_gem["vision_description"])
        self.assertEqual(len(captured_reqs), 1)
        self.assertNotIn(fake_gem_key, captured_reqs[0].full_url)
        self.assertEqual(captured_reqs[0].get_header("X-goog-api-key"), fake_gem_key)

        # 4. OpenAI-compatible (Ollama/LM Studio) works with empty API key (no Authorization header)
        captured_reqs.clear()
        oai_opener = _FakeOpener(
            {
                "choices": [
                    {
                        "message": {
                            "content": [{"type": "text", "text": "Dark dashboard with green status dot."}]
                        }
                    }
                ]
            }
        )
        res_oai = vision_bridge.analyze_image_fallback(
            image_path=Path("sample.png"),
            mime="image/png",
            b64=b64_png,
            provider="openai",
            base_url="http://127.0.0.1:11434/v1",
            model="qwen2.5vl:7b",
            api_key="",
            opener=oai_opener,
        )
        self.assertEqual(res_oai["vision_provider"], "openai")
        self.assertEqual(res_oai["vision_model"], "qwen2.5vl:7b")
        self.assertIn("Dark dashboard", res_oai["vision_description"])
        self.assertIsNone(captured_reqs[0].get_header("Authorization"))
        self.assertTrue(captured_reqs[0].full_url.endswith("/v1/chat/completions"))

        # 5. Upstream error echoing API key is fail-open and redacted
        class _ErrOpener:
            def open(self, req: Any, timeout: float = 0) -> Any:
                raise urllib.error.HTTPError(
                    req.full_url,
                    401,
                    "Unauthorized",
                    {},
                    io.BytesIO(f'{{"error":{{"message":"Bad key {fake_gem_key}"}}}}'.encode("utf-8")),
                )

        res_err = vision_bridge.analyze_image_fallback(
            image_path=Path("sample.png"),
            mime="image/png",
            b64=b64_png,
            provider="gemini",
            api_key=fake_gem_key,
            opener=_ErrOpener(),
        )
        self.assertIn("vision_error", res_err)
        self.assertNotIn(fake_gem_key, res_err["vision_error"])
        self.assertIn("[REDACTED_SECRET]", res_err["vision_error"])

    def test_mcp_files_read_image_vision_ocr_and_ui_config_secret_isolation(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gb_vis_e2e_") as td:
            root = Path(td)
            ws = root / "ws"
            home = root / "home"
            ws.mkdir()
            home.mkdir()
            (ws / "ui.png").write_bytes(_make_png(400, 200))

            token = secrets.token_hex(24)
            fake_key = "AIza" + "SySecretKeyNeverEchoed99999"
            app = task_gateway.create_app(
                home_dir=home,
                env_overrides={
                    "TASK_GATEWAY_TOKEN": token,
                    "TASK_GATEWAY_WORKSPACE_ROOT": str(ws),
                    "TASK_GATEWAY_SECURITY_PROFILE": "readonly",
                    "TASK_GATEWAY_PORT": "18787",
                    "TASK_GATEWAY_ALLOW_DESKTOP_HANDOFF": "0",
                    "TASK_GATEWAY_ALLOW_SETUP_UI": "0",
                    "TASK_GATEWAY_TRUSTED_PROXY_HOPS": "1",
                },
            )
            auth_hdr = {"Authorization": f"Bearer {token}"}

            async def _exercise() -> None:
                async with _asgi_lifespan(app):
                    # Extract UI CSRF token from /ui
                    st_ui, _h_ui, raw_ui = await _asgi_post_json_or_get(app, "GET", "/ui")
                    self.assertEqual(st_ui, 200)
                    m_csrf = re.search(r'const\s+UI_CSRF\s*=\s*("[^"]+")', raw_ui.decode("utf-8"))
                    assert m_csrf is not None
                    csrf = json.loads(m_csrf.group(1))
                    ui_hdr = {
                        "Origin": "http://127.0.0.1:18787",
                        "X-GemBridge-UI-CSRF": csrf,
                    }

                    # 1. Configure Gemini vision via /_local/api/config -> key saved, never echoed
                    st_cfg, _hc, body_cfg = await _asgi_post_json(
                        app,
                        "/_local/api/config",
                        {
                            "vision_provider": "gemini",
                            "vision_model": "gemini-2.5-flash",
                            "vision_api_key": fake_key,
                            "vision_auto": True,
                        },
                        headers=ui_hdr,
                    )
                    self.assertEqual(st_cfg, 200, body_cfg)
                    self.assertNotIn(fake_key, body_cfg.decode("utf-8"))
                    cfg_obj = json.loads(body_cfg.decode("utf-8"))
                    self.assertEqual(cfg_obj["vision_provider"], "gemini")
                    self.assertTrue(cfg_obj["vision_has_api_key"])

                    # Updating model with blank api_key preserves saved key
                    st_cfg2, _hc2, body_cfg2 = await _asgi_post_json(
                        app,
                        "/_local/api/config",
                        {"vision_model": "gemini-2.5-flash-lite", "vision_api_key": ""},
                        headers=ui_hdr,
                    )
                    self.assertEqual(st_cfg2, 200)
                    self.assertTrue(json.loads(body_cfg2.decode("utf-8"))["vision_has_api_key"])

                    # Overview never echoes raw key
                    st_ov, _hov, raw_ov = await _asgi_post_json_or_get(app, "GET", "/_local/api/overview")
                    self.assertEqual(st_ov, 200)
                    self.assertNotIn(fake_key, raw_ov.decode("utf-8"))
                    ov = json.loads(raw_ov.decode("utf-8"))
                    self.assertEqual(ov["vision_provider"], "gemini")
                    self.assertEqual(ov["vision_model"], "gemini-2.5-flash-lite")
                    self.assertTrue(ov["vision_has_api_key"])

                    # 2. Initialize MCP session & test files_read_image with mocked vision fallback
                    st_i, h_i, _ = await _asgi_post_json(
                        app,
                        "/mcp",
                        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}},
                        headers=auth_hdr,
                    )
                    self.assertEqual(st_i, 200)
                    mcp_hdr = {**auth_hdr, "Mcp-Session-Id": h_i["mcp-session-id"]}

                    with mock.patch.object(
                        vision_bridge,
                        "_call_gemini_vision",
                        return_value=("CODE: TEST-42 on white canvas with green triangle.", "gemini-2.5-flash-lite"),
                    ):
                        st_m, _hm, body_m = await _asgi_post_json(
                            app,
                            "/mcp",
                            {
                                "jsonrpc": "2.0",
                                "id": 2,
                                "method": "tools/call",
                                "params": {
                                    "name": "files_read_image",
                                    "arguments": {"path": "ui.png", "question": "What code and shape?"},
                                },
                            },
                            headers=mcp_hdr,
                        )
                    self.assertEqual(st_m, 200)
                    res = json.loads(body_m.decode("utf-8"))["result"]
                    self.assertFalse(res.get("isError"))
                    self.assertNotIn("data_base64", res["content"][0]["text"])
                    meta = json.loads(res["content"][0]["text"])
                    self.assertEqual(meta["width"], 400)
                    self.assertEqual(meta["height"], 200)
                    self.assertEqual(meta["vision_provider"], "gemini")
                    self.assertIn("CODE: TEST-42", meta["vision_description"])
                    self.assertIn("vision_description", meta["note"])
                    self.assertEqual(res["content"][1]["type"], "image")

                    # 3. Clear key and switch provider back to off; verify ocr=true still works on demand
                    st_clr, _hclr, body_clr = await _asgi_post_json(
                        app,
                        "/_local/api/config",
                        {"vision_provider": "off", "vision_clear_api_key": True},
                        headers=ui_hdr,
                    )
                    self.assertEqual(st_clr, 200)
                    self.assertFalse(json.loads(body_clr.decode("utf-8"))["vision_has_api_key"])
                    self.assertNotIn("TASK_GATEWAY_VISION_API_KEY", cfg.parse_env_file(home / "gateway.env"))

                    with mock.patch.object(
                        vision_bridge,
                        "run_local_os_ocr",
                        return_value=("ERROR 503 Gateway Timeout", "windows_media_ocr"),
                    ):
                        st_ocr, _hocr, body_ocr = await _asgi_post_json(
                            app,
                            "/mcp",
                            {
                                "jsonrpc": "2.0",
                                "id": 3,
                                "method": "tools/call",
                                "params": {"name": "files_read_image", "arguments": {"path": "ui.png", "ocr": True}},
                            },
                            headers=mcp_hdr,
                        )
                    self.assertEqual(st_ocr, 200)
                    ocr_meta = json.loads(json.loads(body_ocr.decode("utf-8"))["result"]["content"][0]["text"])
                    self.assertEqual(ocr_meta["vision_provider"], "ocr")
                    self.assertEqual(ocr_meta["ocr_engine"], "windows_media_ocr")
                    self.assertIn("ERROR 503", ocr_meta["ocr_text"])
                    self.assertIn("ocr_text", ocr_meta["note"])

                    # 4. Full MCP -> dispatch -> route -> vision_bridge ocr_lang + ocr_language/ocr_warning roundtrip
                    def _fake_lang_ocr(
                        _p: Path,
                        *,
                        lang: str | None = None,
                        meta_out: dict[str, Any] | None = None,
                    ) -> tuple[str, str]:
                        if isinstance(meta_out, dict):
                            meta_out["ocr_language"] = "zh-Hans-CN"
                            meta_out["ocr_warning"] = (
                                f"Requested OCR language '{lang}' is unavailable; "
                                f"Add-WindowsCapability -Online -Name Language.OCR~~~{lang}~0.0.1.0"
                            )
                        return ("FALLBACK OCR OK", "windows_media_ocr")

                    with mock.patch.object(vision_bridge, "run_local_os_ocr", side_effect=_fake_lang_ocr):
                        st_ol, _hol, body_ol = await _asgi_post_json(
                            app,
                            "/mcp",
                            {
                                "jsonrpc": "2.0",
                                "id": 4,
                                "method": "tools/call",
                                "params": {
                                    "name": "files_read_image",
                                    "arguments": {"path": "ui.png", "ocr": True, "ocr_lang": "xx-ZZ"},
                                },
                            },
                            headers=mcp_hdr,
                        )
                    self.assertEqual(st_ol, 200)
                    ol_meta = json.loads(json.loads(body_ol.decode("utf-8"))["result"]["content"][0]["text"])
                    self.assertEqual(ol_meta["ocr_text"], "FALLBACK OCR OK")
                    self.assertEqual(ol_meta["ocr_language"], "zh-Hans-CN")
                    self.assertIn("xx-ZZ", ol_meta["ocr_warning"])
                    self.assertIn("Add-WindowsCapability", ol_meta["ocr_warning"])

            asyncio.run(_exercise())

    def test_ocr_env_clixml_sanitization_lang_validation_and_tuple_contract(self) -> None:
        # 1. Strict & non-strict BCP-47 validation
        self.assertEqual(vision_bridge.validate_ocr_lang("en-US", strict=True), "en-US")
        self.assertEqual(vision_bridge.validate_ocr_lang("zh-Hans-CN", strict=True), "zh-Hans-CN")
        self.assertEqual(vision_bridge.validate_ocr_lang("ja", strict=True), "ja")
        for bad_tag in ("not_a_tag!!!", "en; calc.exe", "../etc/passwd", "en US", "1234-US"):
            with self.assertRaises(ValueError):
                vision_bridge.validate_ocr_lang(bad_tag, strict=True)
            self.assertEqual(vision_bridge.validate_ocr_lang(bad_tag, strict=False), "")

        # 2. Windows PowerShell script bypasses Windows.Storage.StorageFile and suppresses CLIXML progress
        ps_src = vision_bridge._WINDOWS_WINRT_OCR_PS
        self.assertNotIn("StorageFile", ps_src)
        self.assertNotIn("GetFileFromPathAsync", ps_src)
        self.assertIn("AsRandomAccessStream", ps_src)
        self.assertIn("$ProgressPreference = 'SilentlyContinue'", ps_src)

        # 3. Defense-in-depth CLIXML cleaner strips XML progress noise while keeping error text
        clixml_err = (
            "#< CLIXML\n"
            '<Objs Version="1.1.0.1" xmlns="http://schemas.microsoft.com/powershell/2004/04">'
            '<Obj S="progress" RefId="0"><MS><S N="AV">Preparing modules for first use.</S></MS></Obj>'
            '<S S="Error">Corrupt image header_x000D__x000A_</S></Objs>'
        )
        cleaned_err = vision_bridge._clean_ocr_stderr(clixml_err)
        self.assertIn("Corrupt image header", cleaned_err)
        self.assertNotIn("#< CLIXML", cleaned_err)
        self.assertNotIn('<Obj S="progress">', cleaned_err)
        self.assertNotIn("Preparing modules", cleaned_err)

        # 4. Windows branch passes SYSTEMDRIVE & PROGRAMDATA, preserves 2-tuple contract,
        # sanitizes invalid BCP-47 lang, and parses both structured JSON and plain-text stdout
        with tempfile.TemporaryDirectory(prefix="gb_ocr_mock_") as td:
            img = Path(td) / "mock.png"
            img.write_bytes(_make_png(64, 64))
            captured: list[dict[str, Any]] = []

            def _fake_which(cmd: str) -> str | None:
                if cmd in ("powershell.exe", "powershell"):
                    return "C:\\Windows\\System32\\WindowsPowerShell\\v1.0\\powershell.exe"
                return None

            def _fake_run_json(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
                captured.append({"argv": argv, "env": dict(kwargs.get("env") or {})})
                payload = {
                    "ok": True,
                    "text": "GemBridge\n127 ． 0 ． 0 ． 1 ： 18793",
                    "language": "zh-Hans-CN",
                    "available_languages": ["zh-Hans-CN"],
                    "warning": "Requested OCR language 'en-US' is unavailable; Add-WindowsCapability -Online -Name Language.OCR~~~en-US~0.0.1.0",
                    "preprocessed": True,
                }
                return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(payload), stderr="")

            fake_env = {
                "SYSTEMROOT": "C:\\Windows",
                "SYSTEMDRIVE": "C:",
                "PROGRAMDATA": "C:\\ProgramData",
                "ALLUSERSPROFILE": "C:\\ProgramData",
                "USERPROFILE": "C:\\Users\\tester",
                "PATH": "C:\\Windows\\System32",
                "UNRELATED_SECRET": "must_not_leak",
            }
            with (
                mock.patch.object(vision_bridge.os, "name", "nt"),
                mock.patch.dict(os.environ, fake_env, clear=True),
                mock.patch.object(vision_bridge.shutil, "which", side_effect=_fake_which),
            ):
                meta: dict[str, Any] = {}
                res = vision_bridge.run_local_os_ocr(img, subprocess_run=_fake_run_json, lang="en-US", meta_out=meta)
                self.assertIsInstance(res, tuple)
                self.assertEqual(len(res), 2)
                txt, engine = res
                self.assertEqual(engine, "windows_media_ocr")
                self.assertIn("GemBridge", txt)
                self.assertIn("127.0.0.1:18793", txt)
                self.assertEqual(meta["ocr_language"], "zh-Hans-CN")
                self.assertEqual(meta["ocr_available_languages"], ["zh-Hans-CN"])
                self.assertTrue(meta["ocr_preprocessed"])
                self.assertIn("Add-WindowsCapability", meta["ocr_warning"])
                sub_env = captured[-1]["env"]
                self.assertEqual(sub_env.get("SYSTEMDRIVE"), "C:")
                self.assertEqual(sub_env.get("PROGRAMDATA"), "C:\\ProgramData")
                self.assertEqual(sub_env.get("GEMBRIDGE_OCR_LANG"), "en-US")
                self.assertNotIn("UNRELATED_SECRET", sub_env)

                # Invalid BCP-47 string is NEVER forwarded to subprocess env; populates ocr_warning
                captured.clear()
                meta_bad: dict[str, Any] = {}
                def _fake_run_plain(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
                    captured.append({"argv": argv, "env": dict(kwargs.get("env") or {})})
                    return subprocess.CompletedProcess(argv, 0, stdout="PLAIN TEXT OK\n", stderr="")

                txt_plain, eng_plain = vision_bridge.run_local_os_ocr(
                    img, subprocess_run=_fake_run_plain, lang="bad;tag!", meta_out=meta_bad
                )
                self.assertEqual((txt_plain, eng_plain), ("PLAIN TEXT OK", "windows_media_ocr"))
                self.assertNotIn("GEMBRIDGE_OCR_LANG", captured[-1]["env"])
                self.assertIn("Invalid ocr_lang", meta_bad.get("ocr_warning", ""))

                # TASK_GATEWAY_OCR_LANG env default is used when lang is omitted
                captured.clear()
                with mock.patch.dict(os.environ, {"TASK_GATEWAY_OCR_LANG": "ja-JP"}):
                    vision_bridge.run_local_os_ocr(img, subprocess_run=_fake_run_plain)
                self.assertEqual(captured[-1]["env"].get("GEMBRIDGE_OCR_LANG"), "ja-JP")

                # Mock CLIXML stderr on non-zero exit produces clean RuntimeError
                def _fake_run_clixml_err(argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
                    return subprocess.CompletedProcess(argv, 1, stdout="", stderr=clixml_err)

                with self.assertRaises(RuntimeError) as cm:
                    vision_bridge.run_local_os_ocr(img, subprocess_run=_fake_run_clixml_err)
                self.assertIn("Corrupt image header", str(cm.exception))
                self.assertNotIn("#< CLIXML", str(cm.exception))
                self.assertNotIn("<Obj", str(cm.exception))

            # 5. Tesseract fallback when requested language pack is missing
            tess_calls: list[list[str]] = []
            def _fake_tess(argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
                tess_calls.append(list(argv))
                if "-l" in argv:
                    return subprocess.CompletedProcess(argv, 1, stdout="", stderr="Error opening data file xx.traineddata")
                return subprocess.CompletedProcess(argv, 0, stdout="FALLBACK TESS OK\n", stderr="")

            tess_meta: dict[str, Any] = {}
            t_txt, t_eng = vision_bridge._run_tesseract(
                "tesseract", str(img), timeout_sec=5.0, runner=_fake_tess, creationflags=0, lang="xx-ZZ", meta_out=tess_meta
            )
            self.assertEqual((t_txt, t_eng), ("FALLBACK TESS OK", "tesseract"))
            self.assertEqual(len(tess_calls), 2)
            self.assertIn("-l", tess_calls[0])
            self.assertNotIn("-l", tess_calls[1])
            self.assertIn("xx-ZZ", tess_meta.get("ocr_warning", ""))

    def test_mcp_files_read_image_schema_and_dispatch_forward_ocr_lang_and_meta(self) -> None:
        from gateway.mcp import dispatch as mcp_dispatch, schemas as mcp_schemas

        img_schema = next(t for t in mcp_schemas.MCP_TOOL_DEFINITIONS if t["name"] == "files_read_image")
        props = img_schema["inputSchema"]["properties"]
        self.assertIn("ocr_lang", props)
        self.assertEqual(props["ocr_lang"]["type"], "string")

        # Verify dispatch forwards ocr_lang in json_body and preserves ocr_language/ocr_warning/ocr_preprocessed
        captured_calls: list[dict[str, Any]] = []

        async def _fake_dispatch_internal(rt: Any, orig_req: Any, handler_key: str, method: str, path: str, **kw: Any):
            captured_calls.append({"handler_key": handler_key, "method": method, "path": path, **kw})
            return (
                200,
                {
                    "ok": True,
                    "path": "shot.png",
                    "mime_type": "image/png",
                    "bytes": 64,
                    "width": 320,
                    "height": 180,
                    "data_base64": base64.b64encode(_make_png(320, 180)).decode("ascii"),
                    "vision_provider": "ocr",
                    "ocr_engine": "windows_media_ocr",
                    "ocr_text": "GemBridge 127.0.0.1",
                    "ocr_language": "zh-Hans-CN",
                    "ocr_warning": "Requested OCR language 'en-US' is unavailable",
                    "ocr_preprocessed": True,
                },
            )

        fake_rt = mock.MagicMock()
        fake_rt.handlers = {"files_read_image": object()}
        fake_rt.capability_state.return_value = {
            "allow_shell": False,
            "allow_desktop_handoff": False,
            "writes_paused": False,
            "builtin_memory_enabled": True,
            "disabled_toolsets": [],
            "security_profile": "readonly",
        }
        fake_rt.mcp_hub = None
        fake_req = mock.MagicMock()
        fake_req.state = mock.MagicMock(mcp_endpoint_path="/mcp", oauth_profile=None)

        with mock.patch.object(mcp_dispatch, "dispatch_internal", side_effect=_fake_dispatch_internal):
            res = asyncio.run(
                mcp_dispatch.call_mcp_tool(
                    fake_rt,
                    fake_req,
                    "files_read_image",
                    {"path": "shot.png", "ocr": True, "ocr_lang": "en-US"},
                )
            )
        self.assertFalse(res.get("isError"))
        self.assertEqual(len(captured_calls), 1)
        self.assertEqual(captured_calls[0]["json_body"].get("ocr_lang"), "en-US")
        meta = json.loads(res["content"][0]["text"])
        self.assertEqual(meta["ocr_language"], "zh-Hans-CN")
        self.assertIn("unavailable", meta["ocr_warning"])
        self.assertTrue(meta["ocr_preprocessed"])
        self.assertEqual(res["content"][1]["type"], "image")

    @unittest.skipUnless(os.name == "nt", "Windows.Media.Ocr smoke test is Windows-only")
    def test_windows_native_ocr_real_asset_smoke(self) -> None:
        repo_png = Path(__file__).resolve().parent.parent / "assets" / "console-overview-dark.png"
        if not repo_png.is_file():
            self.skipTest("Sample asset not present")
        orig_cwd = os.getcwd()
        with tempfile.TemporaryDirectory(prefix="gb_ocr_cwd_") as td:
            td_path = Path(td)
            os.chdir(td_path)
            try:
                meta: dict[str, Any] = {}
                try:
                    res = vision_bridge.run_local_os_ocr(repo_png, meta_out=meta)
                except RuntimeError as exc:
                    msg_low = str(exc).lower()
                    if "language pack" in msg_low or "winrt" in msg_low or "timed out" in msg_low:
                        self.skipTest(f"Windows OCR unavailable in runner: {exc}")
                    raise
                self.assertIsInstance(res, tuple)
                self.assertEqual(len(res), 2)
                txt, engine = res
                self.assertEqual(engine, "windows_media_ocr")
                self.assertTrue(meta.get("ocr_preprocessed"), f"Expected dark-UI auto-enhance, meta={meta!r}")
                self.assertTrue(meta.get("ocr_language"), f"Expected ocr_language in meta={meta!r}")
                self.assertIsInstance(meta.get("ocr_available_languages"), list)
                for expected_tok in ("GemBridge", "Gateway ready", "28 tools", "MCP Hub"):
                    self.assertIn(expected_tok, txt, f"Missing {expected_tok!r} in OCR output:\n{txt[:600]}")
                # Must NEVER create literal %SystemDrive% directory in CWD
                self.assertFalse((td_path / "%SystemDrive%").exists())
                self.assertEqual(list(td_path.iterdir()), [])
            finally:
                os.chdir(orig_cwd)

    @unittest.skipUnless(os.name == "nt", "Windows.Media.Ocr real-image tests are Windows-only")
    def test_windows_native_ocr_corrupt_transparent_and_lang_fallback(self) -> None:
        ps_bin = os.environ.get("WINDIR", "C:\\Windows") + "\\System32\\WindowsPowerShell\\v1.0\\powershell.exe"
        with tempfile.TemporaryDirectory(prefix="gb_ocr_real_") as td:
            td_path = Path(td)
            # (a) Corrupt PNG produces clean non-CLIXML RuntimeError
            corrupt_png = td_path / "corrupt.png"
            corrupt_png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16)
            real_which = vision_bridge.shutil.which
            with mock.patch.object(
                vision_bridge.shutil,
                "which",
                side_effect=lambda cmd: None if cmd == "tesseract" else real_which(cmd),
            ):
                with self.assertRaises(RuntimeError) as cm_bad:
                    vision_bridge.run_local_os_ocr(corrupt_png)
            bad_msg = str(cm_bad.exception)
            self.assertNotIn("#< CLIXML", bad_msg)
            self.assertNotIn('<Obj S="progress">', bad_msg)
            self.assertNotIn("<Objs", bad_msg)
            self.assertTrue(bad_msg.strip())

            # (c) Transparent PNG with black text is NOT inverted/erased
            trans_png = td_path / "trans_black.png"
            mk_ps = (
                "Add-Type -AssemblyName System.Drawing; "
                "$bmp = [System.Drawing.Bitmap]::new(420, 120, [System.Drawing.Imaging.PixelFormat]::Format32bppArgb); "
                "$g = [System.Drawing.Graphics]::FromImage($bmp); "
                "$g.Clear([System.Drawing.Color]::Transparent); "
                "$font = [System.Drawing.Font]::new('Arial', 28, [System.Drawing.FontStyle]::Bold); "
                "$g.DrawString('ALPHA 90210', $font, [System.Drawing.Brushes]::Black, 20, 30); "
                "$bmp.Save($env:GB_TEST_OUT, [System.Drawing.Imaging.ImageFormat]::Png); "
                "$font.Dispose(); $g.Dispose(); $bmp.Dispose()"
            )
            mk_env = dict(os.environ, GB_TEST_OUT=str(trans_png))
            subprocess.run([ps_bin, "-NoProfile", "-NonInteractive", "-Command", mk_ps], env=mk_env, check=True, timeout=15)

            trans_meta: dict[str, Any] = {}
            try:
                trans_txt, trans_eng = vision_bridge.run_local_os_ocr(trans_png, meta_out=trans_meta)
            except RuntimeError as exc:
                msg_low = str(exc).lower()
                if "language pack" in msg_low or "winrt" in msg_low or "timed out" in msg_low:
                    self.skipTest(f"Windows OCR unavailable in runner: {exc}")
                raise
            self.assertEqual(trans_eng, "windows_media_ocr")
            self.assertIs(trans_meta.get("ocr_preprocessed"), False)
            self.assertIn("ALPHA", trans_txt)
            self.assertIn("90210", trans_txt)

            # (e) Unavailable BCP-47 lang gracefully falls back with install hint; invalid BCP-47 sanitized safely
            fb_meta: dict[str, Any] = {}
            fb_txt, fb_eng = vision_bridge.run_local_os_ocr(trans_png, lang="xx-ZZ", meta_out=fb_meta)
            self.assertEqual(fb_eng, "windows_media_ocr")
            self.assertIn("ALPHA", fb_txt)
            self.assertIn("xx-ZZ", fb_meta.get("ocr_warning", ""))
            self.assertIn("Add-WindowsCapability -Online -Name Language.OCR~~~xx-ZZ~0.0.1.0", fb_meta.get("ocr_warning", ""))

            inv_meta: dict[str, Any] = {}
            inv_txt, inv_eng = vision_bridge.run_local_os_ocr(trans_png, lang="bad;tag!", meta_out=inv_meta)
            self.assertEqual(inv_eng, "windows_media_ocr")
            self.assertIn("ALPHA", inv_txt)
            self.assertIn("Invalid ocr_lang", inv_meta.get("ocr_warning", ""))


async def _asgi_post_json_or_get(
    app: Starlette,
    method: str,
    path: str,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    raw_headers = [(b"host", b"127.0.0.1:18787")]
    for k, v in (headers or {}).items():
        raw_headers.append((k.lower().encode("latin-1"), v.encode("latin-1")))
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method.upper(),
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "headers": raw_headers,
        "client": ("127.0.0.1", 54321),
        "server": ("127.0.0.1", 18787),
    }
    sent = False
    resp_done = asyncio.Event()

    async def receive() -> dict[str, Any]:
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await resp_done.wait()
        return {"type": "http.disconnect"}

    status = 500
    resp_headers: dict[str, str] = {}
    chunks: list[bytes] = []

    async def send(msg: dict[str, Any]) -> None:
        nonlocal status
        if msg["type"] == "http.response.start":
            status = int(msg["status"])
            for hk, hv in msg.get("headers", []):
                resp_headers[hk.decode("latin-1").lower()] = hv.decode("latin-1")
        elif msg["type"] == "http.response.body":
            chunks.append(msg.get("body", b""))
            if not msg.get("more_body", False):
                resp_done.set()

    await app(scope, receive, send)
    return status, resp_headers, b"".join(chunks)


if __name__ == "__main__":
    unittest.main()
