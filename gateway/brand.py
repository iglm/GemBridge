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

# Inline Porcelain Hardware UI emblem (zero <defs> IDs so hidden login-gate + visible
# sidebar copies never hit cross-SVG display:none gradient ID collisions).
BRAND_MARK_SVG = (
    '<svg width="26" height="26" viewBox="0 0 64 64" fill="none" aria-hidden="true">'
    '<path d="M20 2H44C56.4 2 62 7.6 62 20V44C62 56.4 56.4 62 44 62H20C7.6 62 2 56.4 2 44V20C2 7.6 7.6 2 20 2Z" '
    'fill="#F6F7FA" stroke="#C5D0DF" stroke-width="1.4"/>'
    '<path d="M14 21C14 17.1 17.1 14 21 14H38.5C39.3 14 40 14.7 40 15.5V20C40 20.8 39.3 21.5 38.5 21.5H25L21.5 25V38.5'
    'C21.5 39.3 20.8 40 20 40H15.5C14.7 40 14 39.3 14 38.5V21Z" fill="#111318"/>'
    '<path d="M50 43C50 46.9 46.9 50 43 50H25.5C24.7 50 24 49.3 24 48.5V44C24 43.2 24.7 42.5 25.5 42.5H39L42.5 39V25.5'
    'C42.5 24.7 43.2 24 44 24H48.5C49.3 24 50 24.7 50 25.5V43Z" fill="#111318"/>'
    '<path d="M26.4 32 32 26.4 37.6 32 32 37.6Z" fill="#111318"/>'
    '<circle cx="46.2" cy="17.8" r="2.9" fill="#FF4D1A"/>'
    "</svg>"
)

# Standalone 64x64 favicon SVG: Porcelain Hardware (matte white ceramic squircle,
# obsidian twin bridge brackets + central gem diamond, signal-orange LED dot).
FAVICON_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64" fill="none">'
    "<defs>"
    '<linearGradient id="t6" x2="0" y2="1"><stop stop-color="#fff"/><stop offset=".5" stop-color="#F6F7FA"/><stop offset="1" stop-color="#E7ECF2"/></linearGradient>'
    '<linearGradient id="r6" x2="0" y2="1"><stop stop-color="#D3DCE7"/><stop offset="1" stop-color="#B3C0D2"/></linearGradient>'
    '<linearGradient id="i6" x2="0" y2=".65"><stop stop-color="#fff" stop-opacity=".95"/><stop offset="1" stop-color="#fff" stop-opacity="0"/></linearGradient>'
    '<linearGradient id="j6" x2="0" y2="1"><stop stop-color="#242833"/><stop offset=".45" stop-color="#111318"/><stop offset="1" stop-color="#090A0D"/></linearGradient>'
    '<linearGradient id="o6" x2="0" y2="1"><stop stop-color="#FF6330"/><stop offset=".5" stop-color="#FF4D1A"/><stop offset="1" stop-color="#D93608"/></linearGradient>'
    "</defs>"
    '<path d="M20 2H44C56.4 2 62 7.6 62 20V44C62 56.4 56.4 62 44 62H20C7.6 62 2 56.4 2 44V20C2 7.6 7.6 2 20 2Z" fill="url(#t6)" stroke="url(#r6)" stroke-width="1.1"/>'
    '<path d="M20.5 3.4H43.5C55.1 3.4 60.6 8.9 60.6 20.5V43.5C60.6 55.1 55.1 60.6 43.5 60.6H20.5C8.9 60.6 3.4 55.1 3.4 43.5V20.5C3.4 8.9 8.9 3.4 20.5 3.4Z" stroke="url(#i6)"/>'
    '<path d="M14 21C14 17.1 17.1 14 21 14H38.5C39.3 14 40 14.7 40 15.5V20C40 20.8 39.3 21.5 38.5 21.5H25L21.5 25V38.5C21.5 39.3 20.8 40 20 40H15.5C14.7 40 14 39.3 14 38.5V21Z" fill="url(#j6)"/>'
    '<path d="M50 43C50 46.9 46.9 50 43 50H25.5C24.7 50 24 49.3 24 48.5V44C24 43.2 24.7 42.5 25.5 42.5H39L42.5 39V25.5C42.5 24.7 43.2 24 44 24H48.5C49.3 24 50 24.7 50 25.5V43Z" fill="url(#j6)"/>'
    '<path d="M26.4 32 32 26.4 37.6 32 32 37.6Z" fill="url(#j6)"/>'
    '<path d="M20.5 14.7H38.5" stroke="#fff" opacity=".2" stroke-width=".85" stroke-linecap="round"/>'
    '<circle cx="46.2" cy="17.8" r="2.9" fill="url(#o6)"/>'
    "</svg>"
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

# Base geometry parameters in canonical 64x64 space (matching Porcelain Hardware FAVICON_SVG).
_TILE_TOP_RGB = (0xFF, 0xFF, 0xFF)
_TILE_BOT_RGB = (0xE7, 0xEC, 0xF2)
_RIM_TOP_RGB = (0xD3, 0xDC, 0xE7)
_RIM_BOT_RGB = (0xB3, 0xC0, 0xD2)
_INK_TOP_RGB = (0x24, 0x28, 0x33)
_INK_BOT_RGB = (0x09, 0x0A, 0x0D)
_DOT_TOP_RGB = (0xFF, 0x63, 0x30)
_DOT_BOT_RGB = (0xD9, 0x36, 0x08)


def _lerp_rgb(
    c0: tuple[int, int, int], c1: tuple[int, int, int], t: float
) -> tuple[float, float, float]:
    clamped = 0.0 if t < 0.0 else (1.0 if t > 1.0 else t)
    return (
        c0[0] + (c1[0] - c0[0]) * clamped,
        c0[1] + (c1[1] - c0[1]) * clamped,
        c0[2] + (c1[2] - c0[2]) * clamped,
    )


def _sd_rect(px: float, py: float, x0: float, y0: float, x1: float, y1: float, radius: float) -> float:
    cx = 0.5 * (x0 + x1)
    cy = 0.5 * (y0 + y1)
    hx = 0.5 * (x1 - x0)
    hy = 0.5 * (y1 - y0)
    qx = abs(px - cx) - (hx - radius)
    qy = abs(py - cy) - (hy - radius)
    return math.hypot(max(qx, 0.0), max(qy, 0.0)) + min(max(qx, qy), 0.0) - radius


def _sd_rounded_box(px: float, py: float, half: float, radius: float) -> float:
    qx = abs(px) - (half - radius)
    qy = abs(py) - (half - radius)
    ox = max(qx, 0.0)
    oy = max(qy, 0.0)
    return math.hypot(ox, oy) + min(max(qx, qy), 0.0) - radius


def _sd_porcelain_l_bracket(px: float, py: float) -> float:
    """Signed distance to upper-left Porcelain Hardware bracket (14..40, thickness 7.5, outer r=7, chamfered inner corner)."""
    # Outer square 14..40 with outer rounded corner r=7 on top-left and small r=1.5 on bar tips
    d_top = _sd_rect(px, py, 14.0, 14.0, 40.0, 21.5, 1.5)
    d_left = _sd_rect(px, py, 14.0, 14.0, 21.5, 40.0, 1.5)
    d_union = min(d_top, d_left)
    # Round ONLY the outer top-left corner (14,14) to radius 7.0, keeping bar ends crisp r=1.5
    d_outer_r7 = _sd_rect(px, py, 14.0, 14.0, 54.0, 54.0, 7.0)
    d_shaped = max(d_union, d_outer_r7)
    # Add subtle inner bevel triangle (21.5,21.5)-(25,21.5)-(21.5,25) via half-plane intersection
    d_bevel_box = _sd_rect(px, py, 20.0, 20.0, 25.0, 25.0, 0.0)
    d_diag = ((px - 21.5) + (py - 21.5) - 3.5) / math.sqrt(2.0)
    d_inner_bevel = max(d_bevel_box, d_diag)
    return min(d_shaped, d_inner_bevel)


def _png_chunk(tag: bytes, payload: bytes) -> bytes:
    crc = zlib.crc32(tag)
    crc = zlib.crc32(payload, crc) & 0xFFFFFFFF
    return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", crc)


def _render_brand_png(size: int) -> bytes:
    """Deterministically rasterize Porcelain Hardware FAVICON_SVG into an RGBA PNG via analytic SDF AA."""
    s = int(size)
    if s < 16 or s > 512:
        raise ValueError(f"Unsupported brand PNG size: {size}")
    px_per_unit = s / 64.0
    inv_scale = 64.0 / s
    rim_half = 0.6

    raw = bytearray()
    for iy in range(s):
        raw.append(0)  # PNG filter type 0 (None)
        uy = (iy + 0.5) * inv_scale
        t_y = (uy - 2.0) / 60.0
        tile_r, tile_g, tile_b = _lerp_rgb(_TILE_TOP_RGB, _TILE_BOT_RGB, t_y)
        rim_r, rim_g, rim_b = _lerp_rgb(_RIM_TOP_RGB, _RIM_BOT_RGB, t_y)
        t_ink = (uy - 14.0) / 36.0
        ink_r, ink_g, ink_b = _lerp_rgb(_INK_TOP_RGB, _INK_BOT_RGB, t_ink)
        t_dot = (uy - 14.9) / 5.8
        dot_r, dot_g, dot_b = _lerp_rgb(_DOT_TOP_RGB, _DOT_BOT_RGB, t_dot)
        cy_box = uy - 32.0

        for ix in range(s):
            ux = (ix + 0.5) * inv_scale
            d_box = _sd_rounded_box(ux - 32.0, cy_box, 30.0, 14.5)
            tile_cov = max(0.0, min(1.0, 0.5 - (d_box - rim_half) * px_per_unit))
            if tile_cov <= 0.0:
                raw.extend((0, 0, 0, 0))
                continue

            # Porcelain tile surface + metallic rim
            rim_dist = abs(d_box) - rim_half
            rim_cov = max(0.0, min(1.0, 0.5 - rim_dist * px_per_unit))
            r = tile_r + (rim_r - tile_r) * rim_cov
            g = tile_g + (rim_g - tile_g) * rim_cov
            b = tile_b + (rim_b - tile_b) * rim_cov

            # Obsidian twin brackets (upper-left + 180-deg rotated lower-right) + center diamond gem
            d_l1 = _sd_porcelain_l_bracket(ux, uy)
            d_l2 = _sd_porcelain_l_bracket(64.0 - ux, 64.0 - uy)
            d_gem = (abs(ux - 32.0) + abs(uy - 32.0) - 5.6) / math.sqrt(2.0)
            d_ink = min(d_l1, d_l2, d_gem)
            ink_cov = max(0.0, min(1.0, 0.5 - d_ink * px_per_unit))
            if ink_cov > 0.0:
                r = r + (ink_r - r) * ink_cov
                g = g + (ink_g - g) * ink_cov
                b = b + (ink_b - b) * ink_cov

            # Signal-orange LED dot at (46.2, 17.8), radius 2.9
            d_dot = math.hypot(ux - 46.2, uy - 17.8) - 2.9
            dot_cov = max(0.0, min(1.0, 0.5 - d_dot * px_per_unit))
            if dot_cov > 0.0:
                r = r + (dot_r - r) * dot_cov
                g = g + (dot_g - g) * dot_cov
                b = b + (dot_b - b) * dot_cov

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
