#!/usr/bin/env python3
"""Single Source of Truth for GemBridge brand marks, favicons, and MCP serverInfo.

Pure Python 3.11+ stdlib leaf module (zero `gateway.*` or third-party imports):
- Centralizes the inline UI SVG mark (`BRAND_MARK_SVG`), standalone favicon SVG
  (`FAVICON_SVG`), deterministic anti-aliased PNG/ICO synthesis (`64x64` PNG,
  22-byte PNG-in-ICO wrapper, `180x180` Apple touch icon), precomputed strong
  ETags, HTTP security headers (including SVG same-origin XSS sandboxing), and
  MCP `serverInfo` version gating (`2024-11-05` / `2025-06-18` / `2025-11-25`).
- Swapping the project's brand icon in the future only requires updating this
  module; all UI, OAuth consent/callback pages, favicon routes, and MCP
  `initialize` responses inherit the change automatically.
"""

from __future__ import annotations

import base64
import functools
import hashlib
import ipaddress
import math
import struct
from typing import Any
from urllib.parse import urlparse
import zlib

BRAND_TITLE = "GemBridge"
BRAND_WEBSITE_URL = "https://github.com/mingzi206-gh/GemBridge"

# Inline monochrome UI emblem (inherits CSS `currentColor` across light/sage/dark themes).
BRAND_MARK_SVG = (
    '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" '
    'stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
    '<path d="M4 19.5V11.5a8 8 0 0 1 16 0v8"/>'
    '<path d="M2 19.5h20"/>'
    '<path d="M9 19.5V15a3 3 0 0 1 6 0v4.5"/>'
    "</svg>"
)

# Standalone 64x64 favicon SVG: dark ink rounded badge (#18181b) with subtle dark-tab
# rim (#3f3f46) and crisp off-white (#fafafa) double-arch bridge glyph.
FAVICON_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
    '<rect x="1" y="1" width="62" height="62" rx="14" fill="#18181b" stroke="#3f3f46" stroke-width="2"/>'
    '<g fill="none" stroke="#fafafa" stroke-width="4.4" stroke-linecap="round" stroke-linejoin="round">'
    '<path d="M18 46V32a14 14 0 0 1 28 0v14"/>'
    '<path d="M14 46h36"/>'
    '<path d="M26.5 46v-8a5.5 5.5 0 0 1 11 0v8"/>'
    "</g></svg>"
)

FAVICON_SVG_BYTES: bytes = FAVICON_SVG.encode("utf-8")
FAVICON_SVG_DATA_URI: str = "data:image/svg+xml;base64," + base64.b64encode(FAVICON_SVG_BYTES).decode("ascii")

FAVICON_HTML_HEAD_TAGS = (
    '<link rel="icon" type="image/svg+xml" href="/favicon.svg">\n'
    '<link rel="icon" type="image/png" sizes="64x64" href="/favicon.png">\n'
    '<link rel="apple-touch-icon" sizes="180x180" href="/apple-touch-icon.png">'
)

FAVICON_CACHE_CONTROL = "public, max-age=86400, stale-while-revalidate=604800"
SVG_SANDBOX_CSP = "default-src 'none'; sandbox"

_PLACEHOLDER_HOSTS = ("your-host", "your-tailnet")
_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")
_BENCHMARK_NET = ipaddress.ip_network("198.18.0.0/15")

# Base geometry parameters in canonical 64x64 space (matching FAVICON_SVG).
_BG_RGB = (0x18, 0x18, 0x1B)
_RIM_RGB = (0x3F, 0x3F, 0x46)
_FG_RGB = (0xFA, 0xFA, 0xFA)


def _sd_rounded_box(px: float, py: float, half: float, radius: float) -> float:
    qx = abs(px) - (half - radius)
    qy = abs(py) - (half - radius)
    ox = max(qx, 0.0)
    oy = max(qy, 0.0)
    return math.hypot(ox, oy) + min(max(qx, qy), 0.0) - radius


def _sd_segment(px: float, py: float, ax: float, ay: float, bx: float, by: float) -> float:
    vx = bx - ax
    vy = by - ay
    wx = px - ax
    wy = py - ay
    denom = vx * vx + vy * vy
    t = 0.0 if denom <= 0.0 else max(0.0, min(1.0, (wx * vx + wy * vy) / denom))
    return math.hypot(wx - vx * t, wy - vy * t)


def _sd_upper_semicircle(px: float, py: float, cx: float, cy: float, radius: float) -> float:
    dx = px - cx
    dy = py - cy
    if dy <= 0.0:
        return abs(math.hypot(dx, dy) - radius)
    return min(math.hypot(px - (cx - radius), dy), math.hypot(px - (cx + radius), dy))


def _png_chunk(tag: bytes, payload: bytes) -> bytes:
    crc = zlib.crc32(tag)
    crc = zlib.crc32(payload, crc) & 0xFFFFFFFF
    return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", crc)


def _render_brand_png(size: int) -> bytes:
    """Deterministically rasterize FAVICON_SVG geometry into an RGBA PNG via analytic SDF AA."""
    s = int(size)
    if s < 16 or s > 512:
        raise ValueError(f"Unsupported brand PNG size: {size}")
    px_per_unit = s / 64.0
    inv_scale = 64.0 / s
    stroke_half = 2.2  # stroke-width 4.4 in 64x64 space
    rim_half = 1.0  # stroke-width 2.0 centered on rect x=1..63 (half=31, rx=14)

    bg_r, bg_g, bg_b = _BG_RGB
    rim_r, rim_g, rim_b = _RIM_RGB
    fg_r, fg_g, fg_b = _FG_RGB

    raw = bytearray()
    for iy in range(s):
        raw.append(0)  # PNG filter type 0 (None)
        uy = (iy + 0.5) * inv_scale
        cy_box = uy - 32.0
        for ix in range(s):
            ux = (ix + 0.5) * inv_scale
            d_box = _sd_rounded_box(ux - 32.0, cy_box, 31.0, 14.0)
            # Outer fill extends to rim outer edge (d_box <= rim_half).
            tile_cov = max(0.0, min(1.0, 0.5 - (d_box - rim_half) * px_per_unit))
            if tile_cov <= 0.0:
                raw.extend((0, 0, 0, 0))
                continue

            # Blend dark ink interior (#18181b) with subtle rim (#3f3f46) near border.
            rim_dist = abs(d_box) - rim_half
            rim_cov = max(0.0, min(1.0, 0.5 - rim_dist * px_per_unit))
            r = bg_r + (rim_r - bg_r) * rim_cov
            g = bg_g + (rim_g - bg_g) * rim_cov
            b = bg_b + (rim_b - bg_b) * rim_cov

            # Foreground double-arch bridge strokes (#fafafa).
            d_fg = min(
                _sd_segment(ux, uy, 18.0, 46.0, 18.0, 32.0),
                _sd_segment(ux, uy, 46.0, 46.0, 46.0, 32.0),
                _sd_upper_semicircle(ux, uy, 32.0, 32.0, 14.0),
                _sd_segment(ux, uy, 14.0, 46.0, 50.0, 46.0),
                _sd_segment(ux, uy, 26.5, 46.0, 26.5, 38.0),
                _sd_segment(ux, uy, 37.5, 46.0, 37.5, 38.0),
                _sd_upper_semicircle(ux, uy, 32.0, 38.0, 5.5),
            ) - stroke_half
            fg_cov = max(0.0, min(1.0, 0.5 - d_fg * px_per_unit))
            if fg_cov > 0.0:
                r = r + (fg_r - r) * fg_cov
                g = g + (fg_g - g) * fg_cov
                b = b + (fg_b - b) * fg_cov

            raw.append(int(round(r)))
            raw.append(int(round(g)))
            raw.append(int(round(b)))
            raw.append(int(round(tile_cov * 255.0)))

    ihdr = struct.pack(">IIBBBBB", s, s, 8, 6, 0, 0, 0)
    idat = zlib.compress(bytes(raw), level=9)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", idat)
        + _png_chunk(b"IEND", b"")
    )


def _wrap_png_as_ico(png_bytes: bytes, size: int = 64) -> bytes:
    """Wrap a PNG image in a standard 22-byte Windows/browser PNG-in-ICO container."""
    dim_byte = 0 if size >= 256 else int(size)
    icondir = struct.pack("<HHH", 0, 1, 1)
    entry = struct.pack("<BBBBHHII", dim_byte, dim_byte, 0, 0, 1, 32, len(png_bytes), 22)
    return icondir + entry + png_bytes


@functools.lru_cache(maxsize=1)
def get_favicon_png_bytes() -> bytes:
    return _render_brand_png(64)


@functools.lru_cache(maxsize=1)
def get_apple_touch_icon_png_bytes() -> bytes:
    return _render_brand_png(180)


@functools.lru_cache(maxsize=1)
def get_favicon_ico_bytes() -> bytes:
    return _wrap_png_as_ico(get_favicon_png_bytes(), size=64)


@functools.lru_cache(maxsize=1)
def get_favicon_png_data_uri() -> str:
    return "data:image/png;base64," + base64.b64encode(get_favicon_png_bytes()).decode("ascii")


def compute_strong_etag(payload: bytes) -> str:
    return f'"{hashlib.sha256(payload).hexdigest()[:16]}"'


FAVICON_SVG_ETAG: str = compute_strong_etag(FAVICON_SVG_BYTES)


@functools.lru_cache(maxsize=1)
def get_favicon_png_etag() -> str:
    return compute_strong_etag(get_favicon_png_bytes())


@functools.lru_cache(maxsize=1)
def get_favicon_ico_etag() -> str:
    return compute_strong_etag(get_favicon_ico_bytes())


@functools.lru_cache(maxsize=1)
def get_apple_touch_icon_etag() -> str:
    return compute_strong_etag(get_apple_touch_icon_png_bytes())


def _strip_weak_etag(tag: str) -> str:
    s = tag.strip()
    if len(s) >= 2 and s[:2] in ("W/", "w/"):
        s = s[2:].strip()
    return s


def etag_matches_if_none_match(etag: str, raw_header: str | None) -> bool:
    """RFC 9110 weak-comparison If-None-Match matcher."""
    if not raw_header:
        return False
    target = _strip_weak_etag(etag)
    if not target:
        return False
    for part in raw_header.split(","):
        tok = part.strip()
        if not tok:
            continue
        if tok == "*":
            return True
        if _strip_weak_etag(tok) == target:
            return True
    return False


def build_favicon_headers(*, etag: str, is_svg: bool = False) -> dict[str, str]:
    headers = {
        "Cache-Control": FAVICON_CACHE_CONTROL,
        "ETag": etag,
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY",
        "Referrer-Policy": "no-referrer",
        "Access-Control-Allow-Origin": "*",
        "Cross-Origin-Resource-Policy": "cross-origin",
    }
    if is_svg:
        headers["Content-Security-Policy"] = SVG_SANDBOX_CSP
    return headers


def validate_public_https_origin(raw_origin: str | None) -> str:
    """Return canonical `https://host[:port]` only if publicly reachable by cloud AI clients.

    Rejects non-HTTPS schemes, userinfo, subpaths, queries, fragments, template
    placeholders, loopback, mDNS `.local`, single-label intranet hostnames, and
    non-global IP literals (RFC1918, CGNAT `100.64.0.0/10`, TUN `198.18.0.0/15`,
    link-local, ULA, loopback).
    """
    raw = str(raw_origin or "").strip()
    if not raw or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        return ""
    try:
        parsed = urlparse(raw)
    except ValueError:
        return ""
    if (parsed.scheme or "").lower() != "https":
        return ""
    if parsed.username is not None or parsed.password is not None:
        return ""
    if parsed.query or parsed.fragment:
        return ""
    path = (parsed.path or "").strip()
    if path and path != "/":
        return ""
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host or any(ch.isspace() for ch in host):
        return ""
    if any(ph in host for ph in _PLACEHOLDER_HOSTS):
        return ""
    if host == "localhost" or host.endswith(".localhost") or host.endswith(".local"):
        return ""
    try:
        port = parsed.port
    except ValueError:
        return ""
    if port is not None and not (1 <= port <= 65535):
        return ""

    # IP literal validation: must be globally routable (rejects loopback/RFC1918/CGNAT/TUN/ULA).
    try:
        ip_obj = ipaddress.ip_address(host)
    except ValueError:
        ip_obj = None
    if ip_obj is not None:
        if not ip_obj.is_global:
            return ""
        if isinstance(ip_obj, ipaddress.IPv4Address) and (ip_obj in _CGNAT_NET or ip_obj in _BENCHMARK_NET):
            return ""
        host_fmt = f"[{host}]" if ":" in host else host
    else:
        if "." not in host:
            return ""
        host_fmt = host

    if port is None or port == 443:
        return f"https://{host_fmt}"
    return f"https://{host_fmt}:{port}"


def build_mcp_server_info(
    *,
    name: str,
    version: str,
    protocol_version: str,
    public_origin: str = "",
) -> dict[str, Any]:
    """Build version-gated MCP `initialize.result.serverInfo` per MCP 2025-06-18 / 2025-11-25.

    - `< 2025-06-18`: `{"name", "version"}`
    - `>= 2025-06-18`: adds `"title"`
    - `>= 2025-11-25`: adds `"websiteUrl"` and `"icons"` (SEP-973):
      - With a valid public HTTPS origin, emits `/favicon.png` (MUST-support)
        and `/favicon.svg` (SHOULD-support) WITHOUT redundant base64 `data:`
        payloads to avoid `initialize` bloat.
      - Without a public HTTPS origin (loopback / LAN / unconfigured), falls
        back to compact inline `data:` URIs (`image/png` + `image/svg+xml`).
    """
    info: dict[str, Any] = {"name": name, "version": version}
    ver = str(protocol_version or "").strip()
    if ver >= "2025-06-18":
        info["title"] = BRAND_TITLE
    if ver >= "2025-11-25":
        info["websiteUrl"] = BRAND_WEBSITE_URL
        https_origin = validate_public_https_origin(public_origin)
        if https_origin:
            info["icons"] = [
                {"src": f"{https_origin}/favicon.png", "mimeType": "image/png", "sizes": ["64x64"]},
                {"src": f"{https_origin}/favicon.svg", "mimeType": "image/svg+xml", "sizes": ["any"]},
            ]
        else:
            info["icons"] = [
                {"src": get_favicon_png_data_uri(), "mimeType": "image/png", "sizes": ["64x64"]},
                {"src": FAVICON_SVG_DATA_URI, "mimeType": "image/svg+xml", "sizes": ["any"]},
            ]
    return info
