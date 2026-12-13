#!/usr/bin/env python3
"""
Zero-dependency opt-in vision description and local offline OS OCR helper for `files_read_image`.

Design invariants:
- Strictly Python stdlib (`urllib.request`, `subprocess`, `json`, `base64`) — zero third-party SDKs.
- Disabled by default (`TASK_GATEWAY_VISION_PROVIDER=off`); zero outbound traffic unless explicitly configured.
- API keys travel only in HTTP headers (`x-goog-api-key` / `Authorization: Bearer ...`), never URL query strings.
- Redirects are disabled on outbound vision HTTP calls so credentials can never leak across origins.
- Local offline OS OCR passes the verified file path via environment variable or argv with `shell=False`.
"""

from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from typing import Any, Callable
import urllib.error
import urllib.parse
import urllib.request

from . import code_tools, config as cfg


VALID_VISION_PROVIDERS: tuple[str, ...] = ("off", "gemini", "openai", "ocr")

DEFAULT_GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
DEFAULT_GEMINI_MODEL = "gemini-2.5-flash"
DEFAULT_OPENAI_BASE_URL = "http://127.0.0.1:11434/v1"

DEFAULT_VISION_PROMPT = (
    "Describe this image accurately and concisely for a software developer. "
    "Transcribe any visible text, error messages, codes, labels, and numbers verbatim, "
    "and note key UI layout, visual shapes, and colors."
)

MAX_VISION_QUESTION_CHARS = 1000
MAX_VISION_OUTPUT_CHARS = 8000
DEFAULT_VISION_TIMEOUT_SEC = 45.0
OCR_TIMEOUT_SEC = 15.0

_MODEL_SAFE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,127}$")
_OCR_LANG_RE = re.compile(r"^[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8}){0,3}$")
_CLIXML_TAG_FALLBACK_RE = re.compile(r"#<\s*CLIXML|<[^>]+>", re.IGNORECASE)
_CJK_OCR_DOT_RE = re.compile(r"(?<=[A-Za-z0-9])\s*．\s*(?=[A-Za-z0-9])")
_CJK_OCR_COLON_RE = re.compile(r"(?<=[A-Za-z0-9])\s*：\s*(?=[A-Za-z0-9/])")
_CJK_OCR_SCHEME_SLASH_RE = re.compile(r"(?<=[A-Za-z0-9]):/\s+/\s*(?=[A-Za-z0-9])")
_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

_FALLBACK_WINDOWS_CORE_ENV_KEYS: frozenset[str] = frozenset(
    {
        "SYSTEMROOT",
        "WINDIR",
        "SYSTEMDRIVE",
        "PROGRAMDATA",
        "ALLUSERSPROFILE",
        "USERPROFILE",
        "LOCALAPPDATA",
        "APPDATA",
        "HOMEDRIVE",
        "HOMEPATH",
        "PUBLIC",
        "PROGRAMFILES",
        "PROGRAMFILES(X86)",
        "PROGRAMW6432",
        "COMMONPROGRAMFILES",
        "COMMONPROGRAMFILES(X86)",
        "COMSPEC",
        "PATH",
        "PATHEXT",
        "TEMP",
        "TMP",
    }
)

_BCP47_TO_TESSERACT: dict[str, str] = {
    "en": "eng",
    "zh": "chi_sim",
    "zh-hans": "chi_sim",
    "zh-cn": "chi_sim",
    "zh-sg": "chi_sim",
    "zh-hant": "chi_tra",
    "zh-tw": "chi_tra",
    "zh-hk": "chi_tra",
    "zh-mo": "chi_tra",
    "ja": "jpn",
    "ko": "kor",
    "fr": "fra",
    "de": "deu",
    "es": "spa",
    "pt": "por",
    "it": "ita",
    "ru": "rus",
    "ar": "ara",
    "hi": "hin",
    "nl": "nld",
    "pl": "pol",
    "tr": "tur",
    "vi": "vie",
    "th": "tha",
}

# Static PowerShell script for built-in Windows 10/11 WinRT OCR.
# Image path and optional BCP-47 language tag are passed strictly via env vars
# (GEMBRIDGE_OCR_IMG / GEMBRIDGE_OCR_LANG), never string-interpolated.
# Bypasses Windows.Storage.StorageFile via FileStream/MemoryStream -> AsRandomAccessStream
# so Windows Shell broker & %SystemDrive%\ProgramData\Microsoft\Windows\Caches are never touched.
_WINDOWS_WINRT_OCR_PS = r"""
$ProgressPreference = 'SilentlyContinue'
$ErrorActionPreference = 'Stop'
$utf8NoBom = [System.Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding = $utf8NoBom
[Console]::InputEncoding = $utf8NoBom
try {
    $imgPath = $env:GEMBRIDGE_OCR_IMG
    if (-not $imgPath -or -not (Test-Path -LiteralPath $imgPath)) {
        throw 'Image path not found'
    }
    $reqLang = [string]$env:GEMBRIDGE_OCR_LANG
    if ($null -eq $reqLang) { $reqLang = '' }
    $reqLang = $reqLang.Trim()

    Add-Type -AssemblyName System.Runtime.WindowsRuntime
    $null = [Windows.Storage.Streams.IRandomAccessStream, Windows.Storage.Streams, ContentType=WindowsRuntime]
    $null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics.Imaging, ContentType=WindowsRuntime]
    $null = [Windows.Graphics.Imaging.SoftwareBitmap, Windows.Graphics.Imaging, ContentType=WindowsRuntime]
    $null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType=WindowsRuntime]
    $null = [Windows.Media.Ocr.OcrResult, Windows.Foundation, ContentType=WindowsRuntime]
    $null = [Windows.Globalization.Language, Windows.Globalization, ContentType=WindowsRuntime]

    $asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
        $_.Name -eq 'AsTask' -and
        $_.GetParameters().Count -eq 1 -and
        $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
    })[0]
    function AwaitWinRT($WinRtTask, $ResultType) {
        $asTask = $asTaskGeneric.MakeGenericMethod($ResultType)
        $netTask = $asTask.Invoke($null, @($WinRtTask))
        $netTask.Wait(-1) | Out-Null
        $netTask.Result
    }

    # Fail-open alpha-safe dark-UI preprocessing (pure .NET System.Drawing; skips >16MP & GDI+-unsupported formats like WebP).
    $preprocessed = $false
    $memStream = $null
    try {
        Add-Type -AssemblyName System.Drawing
        $srcBmp = $null
        $flatBmp = $null
        $flatG = $null
        $dstBmp = $null
        $dstG = $null
        $ia = $null
        try {
            $srcBmp = [System.Drawing.Bitmap]::new($imgPath)
            [long]$w = $srcBmp.Width
            [long]$h = $srcBmp.Height
            if ($w -gt 0 -and $h -gt 0 -and ($w * $h) -le 16000000) {
                $stepX = [Math]::Max(1, [int][Math]::Floor($w / 16))
                $stepY = [Math]::Max(1, [int][Math]::Floor($h / 16))
                [double]$sumLuma = 0.0
                [int]$samples = 0
                $hasAlpha = $false
                for ($y = 0; $y -lt $h; $y += $stepY) {
                    for ($x = 0; $x -lt $w; $x += $stepX) {
                        $c = $srcBmp.GetPixel($x, $y)
                        if ($c.A -lt 250) { $hasAlpha = $true }
                        # Composite onto opaque white FIRST so transparent black-text PNGs measure bright (~255), never dark.
                        [double]$a = [double]$c.A / 255.0
                        [double]$r = $c.R * $a + 255.0 * (1.0 - $a)
                        [double]$g = $c.G * $a + 255.0 * (1.0 - $a)
                        [double]$b = $c.B * $a + 255.0 * (1.0 - $a)
                        $sumLuma += (0.299 * $r + 0.587 * $g + 0.114 * $b)
                        $samples++
                    }
                }
                $meanLuma = if ($samples -gt 0) { $sumLuma / $samples } else { 255.0 }
                if ($meanLuma -lt 85.0) {
                    $drawSrc = $srcBmp
                    if ($hasAlpha) {
                        $flatBmp = [System.Drawing.Bitmap]::new([int]$w, [int]$h, [System.Drawing.Imaging.PixelFormat]::Format24bppRgb)
                        $flatG = [System.Drawing.Graphics]::FromImage($flatBmp)
                        $flatG.Clear([System.Drawing.Color]::White)
                        $flatG.DrawImage($srcBmp, [System.Drawing.Rectangle]::new(0, 0, [int]$w, [int]$h), 0, 0, [int]$w, [int]$h, [System.Drawing.GraphicsUnit]::Pixel)
                        $flatG.Dispose()
                        $flatG = $null
                        $drawSrc = $flatBmp
                    }
                    $maxSide = [Math]::Max([int]$w, [int]$h)
                    $scale = 1.5
                    if ([Math]::Round($maxSide * $scale) -gt 4000) {
                        $scale = 4000.0 / [double]$maxSide
                        if ($scale -gt 1.5) { $scale = 1.5 }
                    }
                    $newW = [Math]::Max(1, [int][Math]::Round($w * $scale))
                    $newH = [Math]::Max(1, [int][Math]::Round($h * $scale))
                    if ($newW -gt 4000) { $newW = 4000 }
                    if ($newH -gt 4000) { $newH = 4000 }

                    $dstBmp = [System.Drawing.Bitmap]::new($newW, $newH, [System.Drawing.Imaging.PixelFormat]::Format24bppRgb)
                    $dstG = [System.Drawing.Graphics]::FromImage($dstBmp)
                    $dstG.InterpolationMode = [System.Drawing.Drawing2D.InterpolationMode]::HighQualityBicubic
                    [single[][]]$mat = @(
                        [single[]]@(-1,  0,  0, 0, 0),
                        [single[]]@( 0, -1,  0, 0, 0),
                        [single[]]@( 0,  0, -1, 0, 0),
                        [single[]]@( 0,  0,  0, 1, 0),
                        [single[]]@( 1,  1,  1, 0, 1)
                    )
                    $cm = [System.Drawing.Imaging.ColorMatrix]::new($mat)
                    $ia = [System.Drawing.Imaging.ImageAttributes]::new()
                    $ia.SetColorMatrix($cm)
                    $dstG.DrawImage($drawSrc, [System.Drawing.Rectangle]::new(0, 0, $newW, $newH), 0, 0, [int]$w, [int]$h, [System.Drawing.GraphicsUnit]::Pixel, $ia)
                    $dstG.Dispose()
                    $dstG = $null

                    $memStream = [System.IO.MemoryStream]::new()
                    $dstBmp.Save($memStream, [System.Drawing.Imaging.ImageFormat]::Png)
                    $memStream.Position = 0
                    $preprocessed = $true
                } elseif ($hasAlpha) {
                    # Flatten transparent PNG onto opaque white (no invert/upscale) so WinRT OcrEngine sees black text instead of black-on-black.
                    $flatBmp = [System.Drawing.Bitmap]::new([int]$w, [int]$h, [System.Drawing.Imaging.PixelFormat]::Format24bppRgb)
                    $flatG = [System.Drawing.Graphics]::FromImage($flatBmp)
                    $flatG.Clear([System.Drawing.Color]::White)
                    $flatG.DrawImage($srcBmp, [System.Drawing.Rectangle]::new(0, 0, [int]$w, [int]$h), 0, 0, [int]$w, [int]$h, [System.Drawing.GraphicsUnit]::Pixel)
                    $flatG.Dispose()
                    $flatG = $null

                    $memStream = [System.IO.MemoryStream]::new()
                    $flatBmp.Save($memStream, [System.Drawing.Imaging.ImageFormat]::Png)
                    $memStream.Position = 0
                }
            }
        } finally {
            if ($null -ne $ia) { $ia.Dispose() }
            if ($null -ne $dstG) { $dstG.Dispose() }
            if ($null -ne $dstBmp) { $dstBmp.Dispose() }
            if ($null -ne $flatG) { $flatG.Dispose() }
            if ($null -ne $flatBmp) { $flatBmp.Dispose() }
            if ($null -ne $srcBmp) { $srcBmp.Dispose() }
        }
    } catch {
        if ($null -ne $memStream) { $memStream.Dispose(); $memStream = $null }
        $preprocessed = $false
    }

    $fs = $null
    $ras = $null
    $bitmap = $null
    try {
        if ($null -ne $memStream) {
            $ras = [System.IO.WindowsRuntimeStreamExtensions]::AsRandomAccessStream($memStream)
        } else {
            $fs = [System.IO.File]::OpenRead($imgPath)
            $ras = [System.IO.WindowsRuntimeStreamExtensions]::AsRandomAccessStream($fs)
        }
        $decoder = AwaitWinRT ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($ras)) ([Windows.Graphics.Imaging.BitmapDecoder])
        $bitmap = AwaitWinRT ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])

        $availLangs = @()
        $availTags = @()
        try {
            $availLangs = @([Windows.Media.Ocr.OcrEngine]::AvailableRecognizerLanguages)
            foreach ($l in $availLangs) {
                if ($null -ne $l -and $l.LanguageTag) { $availTags += [string]$l.LanguageTag }
            }
        } catch {
            $availLangs = @()
            $availTags = @()
        }

        $engine = $null
        $warning = ''
        if ($reqLang) {
            try {
                $langObj = [Windows.Globalization.Language]::new($reqLang)
                $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($langObj)
            } catch {
                $engine = $null
            }
            if ($null -eq $engine -and $availLangs.Count -gt 0) {
                $reqLower = $reqLang.ToLowerInvariant()
                foreach ($cand in $availLangs) {
                    $ctag = [string]$cand.LanguageTag
                    if ($ctag.ToLowerInvariant() -eq $reqLower -or $ctag.ToLowerInvariant().StartsWith($reqLower + '-')) {
                        $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($cand)
                        if ($null -ne $engine) { break }
                    }
                }
            }
            if ($null -eq $engine) {
                $availStr = if ($availTags.Count -gt 0) { $availTags -join ', ' } else { 'none' }
                $warning = "Requested OCR language '$reqLang' is unavailable (installed: $availStr); fell back to default. Install via PowerShell (Admin): Add-WindowsCapability -Online -Name Language.OCR~~~$reqLang~0.0.1.0"
            }
        }
        if ($null -eq $engine) {
            $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
        }
        if ($null -eq $engine -and $availLangs.Count -gt 0) {
            $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($availLangs[0])
        }
        if ($null -eq $engine) {
            throw 'No Windows OCR language pack available'
        }

        $effLang = ''
        if ($null -ne $engine.RecognizerLanguage -and $engine.RecognizerLanguage.LanguageTag) {
            $effLang = [string]$engine.RecognizerLanguage.LanguageTag
        }
        $res = AwaitWinRT ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
        $lines = [System.Collections.Generic.List[string]]::new()
        if ($null -ne $res -and $null -ne $res.Lines) {
            foreach ($line in $res.Lines) {
                $lines.Add([string]$line.Text)
            }
        }
        $outObj = [ordered]@{
            ok = $true
            text = ($lines -join "`n")
            language = $effLang
            available_languages = @($availTags)
            warning = $warning
            preprocessed = [bool]$preprocessed
        }
        [Console]::Out.WriteLine(($outObj | ConvertTo-Json -Compress -Depth 4))
    } finally {
        if ($null -ne $bitmap) { $bitmap.Dispose() }
        if ($null -ne $ras) { $ras.Dispose() }
        if ($null -ne $fs) { $fs.Dispose() }
        if ($null -ne $memStream) { $memStream.Dispose() }
    }
} catch {
    $ex = $_.Exception
    while ($null -ne $ex -and $null -ne $ex.InnerException) {
        $ex = $ex.InnerException
    }
    $msg = if ($null -ne $ex -and $ex.Message) { [string]$ex.Message } else { ($_ | Out-String) }
    $msg = ($msg -replace '[\r\n]+', ' ').Trim()
    if (-not $msg) { $msg = 'Windows OCR failed' }
    [Console]::Error.WriteLine($msg)
    exit 1
}
""".strip()

_MACOS_VISION_OCR_SWIFT = r"""
import Foundation
import Vision
import AppKit

guard let imgPath = ProcessInfo.processInfo.environment["GEMBRIDGE_OCR_IMG"], !imgPath.isEmpty else {
    fputs("Image path missing\n", stderr)
    exit(2)
}
guard let image = NSImage(contentsOfFile: imgPath),
      let cgImage = image.cgImage(forProposedRect: nil, context: nil, hints: nil) else {
    fputs("Failed to decode image\n", stderr)
    exit(3)
}
let req = VNRecognizeTextRequest()
req.recognitionLevel = .accurate
req.usesLanguageCorrection = true
if let reqLang = ProcessInfo.processInfo.environment["GEMBRIDGE_OCR_LANG"], !reqLang.isEmpty {
    req.recognitionLanguages = [reqLang]
}
let handler = VNImageRequestHandler(cgImage: cgImage, options: [:])
try handler.perform([req])
for obs in (req.results ?? []) {
    if let top = obs.topCandidates(1).first {
        print(top.string)
    }
}
""".strip()


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse HTTP redirects so API credentials are never forwarded to another host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        raise urllib.error.HTTPError(req.full_url, code, f"Redirect blocked ({code})", headers, fp)


def normalize_vision_provider(raw: Any, *, strict: bool = False) -> str:
    val = str(raw or "").strip().lower()
    if val in ("", "off", "none", "disabled", "false", "0"):
        return "off"
    if val in ("gemini", "openai", "ocr"):
        return val
    if strict:
        raise ValueError(
            f"Invalid vision_provider: {raw!r} (expected 'off', 'gemini', 'openai', or 'ocr')"
        )
    return "off"


def validate_vision_base_url(raw: Any, *, strict: bool = False) -> str:
    val = str(raw or "").strip().rstrip("/")
    if not val:
        return ""
    if any(ch in val for ch in ("\x00", "\r", "\n", "\t", " ")):
        if strict:
            raise ValueError("vision_base_url must not contain whitespace or control characters")
        return ""
    parsed = urllib.parse.urlparse(val)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        if strict:
            raise ValueError("vision_base_url must be a valid http:// or https:// URL")
        return ""
    if parsed.username or parsed.password:
        if strict:
            raise ValueError("vision_base_url must not embed credentials in the URL; use vision_api_key instead")
        return ""
    return val


def validate_vision_model(raw: Any, *, strict: bool = False) -> str:
    val = str(raw or "").strip()
    if not val:
        return ""
    if not _MODEL_SAFE_RE.fullmatch(val):
        if strict:
            raise ValueError(
                f"Invalid vision_model: {raw!r} (allowed: letters, digits, and . _ : / @ -, max 128 chars)"
            )
        return ""
    return val


def validate_vision_api_key(raw: Any, *, strict: bool = False) -> str:
    val = str(raw or "").strip()
    if not val:
        return ""
    if any(ch in val for ch in ("\x00", "\r", "\n")) or len(val) > 512:
        if strict:
            raise ValueError("vision_api_key must be a single-line string (<= 512 chars)")
        return ""
    return val


def validate_ocr_lang(raw: Any, *, strict: bool = False) -> str:
    val = str(raw or "").strip()
    if not val:
        return ""
    if not _OCR_LANG_RE.fullmatch(val):
        if strict:
            raise ValueError(
                f"Invalid ocr_lang: {raw!r} (expected BCP-47 tag like 'en-US' or 'zh-Hans-CN')"
            )
        return ""
    return val


def _windows_ocr_env_keys() -> frozenset[str]:
    cfg_keys = getattr(cfg, "WINDOWS_CORE_ENV_KEYS", _FALLBACK_WINDOWS_CORE_ENV_KEYS)
    return frozenset(str(k).upper() for k in cfg_keys) | _FALLBACK_WINDOWS_CORE_ENV_KEYS


def _clean_ocr_stderr(raw: str) -> str:
    if not raw:
        return ""
    try:
        cleaned = code_tools.clean_terminal_output(raw)
    except Exception:
        cleaned = _CLIXML_TAG_FALLBACK_RE.sub(" ", raw)
    if "#< CLIXML" in cleaned or "#<CLIXML" in cleaned or "<Obj " in cleaned or "<Objs" in cleaned:
        cleaned = _CLIXML_TAG_FALLBACK_RE.sub(" ", cleaned)
    return " ".join(cleaned.split()).strip()


def _normalize_cjk_latin_ocr(text: str) -> str:
    if not text:
        return ""
    out = _CJK_OCR_DOT_RE.sub(".", text)
    out = _CJK_OCR_COLON_RE.sub(":", out)
    out = _CJK_OCR_SCHEME_SLASH_RE.sub("://", out)
    return out


def _map_bcp47_to_tesseract(lang: str) -> str:
    low = lang.strip().lower()
    if not low:
        return ""
    if low in _BCP47_TO_TESSERACT:
        return _BCP47_TO_TESSERACT[low]
    parts = low.split("-")
    if len(parts) >= 2:
        prefix2 = f"{parts[0]}-{parts[1]}"
        if prefix2 in _BCP47_TO_TESSERACT:
            return _BCP47_TO_TESSERACT[prefix2]
    if parts[0] in _BCP47_TO_TESSERACT:
        return _BCP47_TO_TESSERACT[parts[0]]
    if len(parts[0]) == 3 and parts[0].isalpha():
        return parts[0]
    return parts[0]


def _append_meta_warning(meta_out: dict[str, Any] | None, warning: str) -> None:
    if not isinstance(meta_out, dict):
        return
    msg = (warning or "").strip()
    if not msg:
        return
    prev = str(meta_out.get("ocr_warning") or "").strip()
    meta_out["ocr_warning"] = f"{prev}; {msg}" if prev else msg


def _cap_vision_text(text: str, limit: int = MAX_VISION_OUTPUT_CHARS) -> str:
    cleaned = (text or "").strip()
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[:limit].rstrip() + f"\n...[truncated {len(cleaned) - limit} chars]"


def _build_prompt(question: str | None) -> str:
    q = str(question or "").strip()
    if not q:
        return DEFAULT_VISION_PROMPT
    if len(q) > MAX_VISION_QUESTION_CHARS:
        q = q[:MAX_VISION_QUESTION_CHARS].rstrip()
    return (
        f"Answer the user's question about this image accurately and concisely. "
        f"Transcribe relevant visible text verbatim and do not invent details not visible in the image.\n"
        f"Question: {q}"
    )


def _post_json_no_redirect(
    url: str,
    payload: dict[str, Any],
    headers: dict[str, str],
    *,
    timeout_sec: float = DEFAULT_VISION_TIMEOUT_SEC,
    opener: Any = None,
) -> dict[str, Any]:
    raw_body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req_headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "GemBridge-Vision/1.0",
        **headers,
    }
    req = urllib.request.Request(url, data=raw_body, headers=req_headers, method="POST")
    active_opener = opener if opener is not None else urllib.request.build_opener(_NoRedirectHandler())
    try:
        with active_opener.open(req, timeout=timeout_sec) as resp:
            raw_resp = resp.read(2 * 1024 * 1024)
    except urllib.error.HTTPError as exc:
        err_detail = ""
        try:
            err_raw = exc.read(1024).decode("utf-8", errors="replace").strip()
            if err_raw:
                try:
                    err_obj = json.loads(err_raw)
                    if isinstance(err_obj, dict):
                        err_inner = err_obj.get("error")
                        if isinstance(err_inner, dict) and err_inner.get("message"):
                            err_detail = str(err_inner["message"])
                        elif isinstance(err_inner, str):
                            err_detail = err_inner
                        else:
                            err_detail = err_raw
                    else:
                        err_detail = err_raw
                except Exception:
                    err_detail = err_raw
        except Exception:
            err_detail = ""
        suffix = f": {err_detail[:240]}" if err_detail else ""
        raise RuntimeError(f"Vision API HTTP {exc.code}{suffix}") from None
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Vision API unreachable: {exc.reason}") from None
    except TimeoutError:
        raise RuntimeError(f"Vision API timed out after {int(timeout_sec)}s") from None

    try:
        parsed = json.loads(raw_resp.decode("utf-8", errors="replace"))
    except Exception as exc:
        raise RuntimeError(f"Vision API returned invalid JSON: {exc}") from None
    if not isinstance(parsed, dict):
        raise RuntimeError("Vision API returned a non-object JSON payload")
    return parsed


def _call_gemini_vision(
    *,
    mime: str,
    b64: str,
    prompt: str,
    base_url: str,
    model: str,
    api_key: str,
    timeout_sec: float = DEFAULT_VISION_TIMEOUT_SEC,
    opener: Any = None,
) -> tuple[str, str]:
    if not api_key:
        raise RuntimeError("Gemini vision requires TASK_GATEWAY_VISION_API_KEY")
    eff_base = (base_url or DEFAULT_GEMINI_BASE_URL).rstrip("/")
    eff_model = model or DEFAULT_GEMINI_MODEL
    safe_model = urllib.parse.quote(eff_model, safe=".-_:@")
    url = f"{eff_base}/models/{safe_model}:generateContent"
    payload = {
        "contents": [
            {
                "parts": [
                    {"text": prompt},
                    {"inlineData": {"mimeType": mime, "data": b64}},
                ]
            }
        ],
        "generationConfig": {"maxOutputTokens": 2048},
    }
    data = _post_json_no_redirect(
        url,
        payload,
        {"x-goog-api-key": api_key},
        timeout_sec=timeout_sec,
        opener=opener,
    )
    candidates = data.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        raise RuntimeError("Gemini API returned no candidates")
    first = candidates[0] if isinstance(candidates[0], dict) else {}
    content = first.get("content") if isinstance(first.get("content"), dict) else {}
    parts = content.get("parts") if isinstance(content.get("parts"), list) else []
    texts: list[str] = []
    for part in parts:
        if not isinstance(part, dict):
            continue
        if part.get("thought") is True:
            continue
        t = part.get("text")
        if isinstance(t, str) and t.strip():
            texts.append(t.strip())
    if not texts:
        finish = first.get("finishReason") or "empty_response"
        raise RuntimeError(f"Gemini API returned no text ({finish})")
    return "\n".join(texts), eff_model


def _call_openai_vision(
    *,
    mime: str,
    b64: str,
    prompt: str,
    base_url: str,
    model: str,
    api_key: str,
    timeout_sec: float = DEFAULT_VISION_TIMEOUT_SEC,
    opener: Any = None,
) -> tuple[str, str]:
    eff_base = (base_url or DEFAULT_OPENAI_BASE_URL).rstrip("/")
    eff_model = model.strip()
    if not eff_model:
        raise RuntimeError("OpenAI-compatible vision requires TASK_GATEWAY_VISION_MODEL (e.g. qwen2.5vl:7b or gpt-4o-mini)")
    url = eff_base if eff_base.endswith("/chat/completions") else f"{eff_base}/chat/completions"
    headers: dict[str, str] = {}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    payload = {
        "model": eff_model,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}},
                ],
            }
        ],
        "max_tokens": 2048,
    }
    data = _post_json_no_redirect(
        url,
        payload,
        headers,
        timeout_sec=timeout_sec,
        opener=opener,
    )
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices:
        raise RuntimeError("OpenAI-compatible API returned no choices")
    msg = choices[0].get("message") if isinstance(choices[0], dict) else None
    content = msg.get("content") if isinstance(msg, dict) else None
    if isinstance(content, str) and content.strip():
        return content.strip(), eff_model
    if isinstance(content, list):
        texts = [
            str(item.get("text")).strip()
            for item in content
            if isinstance(item, dict) and isinstance(item.get("text"), str) and item.get("text", "").strip()
        ]
        if texts:
            return "\n".join(texts), eff_model
    raise RuntimeError("OpenAI-compatible API returned empty content")


def run_local_os_ocr(
    image_path: Path,
    *,
    timeout_sec: float = OCR_TIMEOUT_SEC,
    subprocess_run: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    lang: str | None = None,
    meta_out: dict[str, Any] | None = None,
) -> tuple[str, str]:
    """Run built-in offline OS OCR (Windows.Media.Ocr, macOS Vision, or tesseract). Returns `(text, engine)`."""
    runner = subprocess_run or subprocess.run
    resolved = str(image_path.resolve())
    creationflags = _CREATE_NO_WINDOW if os.name == "nt" else 0

    raw_lang = str(lang).strip() if lang is not None else ""
    if not raw_lang:
        raw_lang = os.environ.get("TASK_GATEWAY_OCR_LANG", "").strip()
    eff_req_lang = ""
    if raw_lang:
        eff_req_lang = validate_ocr_lang(raw_lang, strict=False)
        if not eff_req_lang:
            _append_meta_warning(
                meta_out,
                "Invalid ocr_lang (expected BCP-47 tag like 'en-US' or 'zh-Hans-CN'); fell back to default OCR language.",
            )

    if os.name == "nt":
        ps_bin = shutil.which("powershell.exe") or shutil.which("powershell")
        if ps_bin:
            enc = base64.b64encode(_WINDOWS_WINRT_OCR_PS.encode("utf-16le")).decode("ascii")
            allowed_keys = _windows_ocr_env_keys()
            env = {k: v for k, v in os.environ.items() if k.upper() in allowed_keys}
            env["GEMBRIDGE_OCR_IMG"] = resolved
            if eff_req_lang:
                env["GEMBRIDGE_OCR_LANG"] = eff_req_lang
            try:
                proc = runner(
                    [ps_bin, "-NoProfile", "-NonInteractive", "-EncodedCommand", enc],
                    env=env,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=timeout_sec,
                    creationflags=creationflags,
                )
            except subprocess.TimeoutExpired as exc:
                tess = shutil.which("tesseract")
                if not tess:
                    raise RuntimeError(
                        f"Windows.Media.Ocr timed out after {timeout_sec:.1f}s (WinRT unavailable in headless session)"
                    ) from exc
            else:
                if proc.returncode == 0:
                    raw_out = (proc.stdout or "").strip()
                    ocr_text = raw_out
                    eff_lang_tag = ""
                    if raw_out.startswith("{") and raw_out.endswith("}"):
                        try:
                            payload = json.loads(raw_out)
                        except Exception:
                            payload = None
                        if isinstance(payload, dict) and isinstance(payload.get("text"), str):
                            ocr_text = payload["text"]
                            lang_val = payload.get("language")
                            if isinstance(lang_val, str) and lang_val.strip():
                                eff_lang_tag = lang_val.strip()
                                if isinstance(meta_out, dict):
                                    meta_out["ocr_language"] = eff_lang_tag
                            avail_raw = payload.get("available_languages")
                            if isinstance(meta_out, dict):
                                if isinstance(avail_raw, list):
                                    meta_out["ocr_available_languages"] = [
                                        str(x).strip() for x in avail_raw if str(x).strip()
                                    ]
                                elif isinstance(avail_raw, str) and avail_raw.strip():
                                    meta_out["ocr_available_languages"] = [avail_raw.strip()]
                                if isinstance(payload.get("preprocessed"), bool):
                                    meta_out["ocr_preprocessed"] = payload["preprocessed"]
                            warn_val = payload.get("warning")
                            if isinstance(warn_val, str) and warn_val.strip():
                                _append_meta_warning(meta_out, warn_val)
                    if eff_lang_tag.lower().startswith(("zh", "ja", "ko")) or "．" in ocr_text or "：" in ocr_text:
                        ocr_text = _normalize_cjk_latin_ocr(ocr_text)
                    return _cap_vision_text(ocr_text), "windows_media_ocr"
                err_msg = _clean_ocr_stderr(proc.stderr or proc.stdout or "")
                # Fall through to tesseract if installed on Windows and WinRT failed (e.g. WebP codec missing)
                tess = shutil.which("tesseract")
                if not tess:
                    raise RuntimeError(f"Windows.Media.Ocr failed: {err_msg[:220] or f'exit {proc.returncode}'}")
        else:
            tess = shutil.which("tesseract")
            if not tess:
                raise RuntimeError("Neither powershell.exe nor tesseract is available for local OCR")
        return _run_tesseract(
            tess,
            resolved,
            timeout_sec=timeout_sec,
            runner=runner,
            creationflags=creationflags,
            lang=eff_req_lang or None,
            meta_out=meta_out,
        )

    if sys.platform == "darwin":
        swift_bin = shutil.which("swift")
        if swift_bin:
            env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "TMPDIR", "LANG", "LC_ALL")}
            env["GEMBRIDGE_OCR_IMG"] = resolved
            if eff_req_lang:
                env["GEMBRIDGE_OCR_LANG"] = eff_req_lang
            proc = runner(
                [swift_bin, "-e", _MACOS_VISION_OCR_SWIFT],
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_sec,
            )
            if proc.returncode == 0:
                if isinstance(meta_out, dict) and eff_req_lang:
                    meta_out["ocr_language"] = eff_req_lang
                return _cap_vision_text(proc.stdout or ""), "apple_vision_ocr"
            tess = shutil.which("tesseract")
            if not tess:
                err_msg = _clean_ocr_stderr(proc.stderr or proc.stdout or "")
                raise RuntimeError(f"Apple Vision OCR failed: {err_msg[:220] or f'exit {proc.returncode}'}")
            return _run_tesseract(
                tess,
                resolved,
                timeout_sec=timeout_sec,
                runner=runner,
                creationflags=0,
                lang=eff_req_lang or None,
                meta_out=meta_out,
            )

    tess = shutil.which("tesseract")
    if tess:
        return _run_tesseract(
            tess,
            resolved,
            timeout_sec=timeout_sec,
            runner=runner,
            creationflags=0,
            lang=eff_req_lang or None,
            meta_out=meta_out,
        )
    raise RuntimeError("Local OCR unavailable (install tesseract on Linux, or use Windows 10/11 / macOS built-in OCR)")


def _run_tesseract(
    tess_bin: str,
    resolved_path: str,
    *,
    timeout_sec: float,
    runner: Callable[..., subprocess.CompletedProcess[str]],
    creationflags: int,
    lang: str | None = None,
    meta_out: dict[str, Any] | None = None,
) -> tuple[str, str]:
    base_argv = [tess_bin, resolved_path, "stdout", "--psm", "6"]
    tess_lang = _map_bcp47_to_tesseract(lang) if lang else ""
    argv = [*base_argv, "-l", tess_lang] if tess_lang else base_argv
    proc = runner(
        argv,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout_sec,
        creationflags=creationflags,
    )
    if proc.returncode != 0 and tess_lang:
        # Gracefully fall back to tesseract default language if requested traineddata is missing
        fallback_proc = runner(
            base_argv,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_sec,
            creationflags=creationflags,
        )
        if fallback_proc.returncode == 0:
            _append_meta_warning(
                meta_out,
                f"Requested OCR language '{lang}' (tesseract '{tess_lang}') is unavailable; fell back to tesseract default.",
            )
            return _cap_vision_text(fallback_proc.stdout or ""), "tesseract"
    if proc.returncode != 0:
        err_msg = _clean_ocr_stderr(proc.stderr or proc.stdout or "")
        raise RuntimeError(f"tesseract failed: {err_msg[:220] or f'exit {proc.returncode}'}")
    if isinstance(meta_out, dict) and tess_lang:
        meta_out["ocr_language"] = lang or tess_lang
    return _cap_vision_text(proc.stdout or ""), "tesseract"


def analyze_image_fallback(
    *,
    image_path: Path,
    mime: str,
    b64: str,
    provider: str,
    base_url: str = "",
    model: str = "",
    api_key: str = "",
    question: str | None = None,
    force_ocr: bool = False,
    ocr_lang: str | None = None,
    redact_fn: Callable[[str], str] | None = None,
    timeout_sec: float = DEFAULT_VISION_TIMEOUT_SEC,
    opener: Any = None,
    subprocess_run: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> dict[str, Any]:
    """
    Fail-open visual analysis helper returning extra metadata fields for `files_read_image`.

    Returns a dict subset of:
      - vision_provider, vision_model, vision_description (for gemini/openai)
      - ocr_engine, ocr_text, ocr_language, ocr_warning, ocr_preprocessed (for ocr / force_ocr)
      - vision_error (redacted short string on failure; never raises)
    """
    scrub = redact_fn or (lambda s: s)
    eff_provider = "ocr" if force_ocr else normalize_vision_provider(provider)
    if eff_provider == "off":
        return {}
    try:
        if eff_provider == "ocr":
            ocr_meta: dict[str, Any] = {}
            try:
                ocr_text, engine = run_local_os_ocr(
                    image_path,
                    subprocess_run=subprocess_run,
                    lang=ocr_lang,
                    meta_out=ocr_meta,
                )
            except TypeError:
                if ocr_lang is not None:
                    raise
                ocr_text, engine = run_local_os_ocr(image_path, subprocess_run=subprocess_run)
            res: dict[str, Any] = {
                "vision_provider": "ocr",
                "ocr_engine": engine,
                "ocr_text": scrub(ocr_text),
            }
            if ocr_meta.get("ocr_language"):
                res["ocr_language"] = str(ocr_meta["ocr_language"])
            if ocr_meta.get("ocr_warning"):
                res["ocr_warning"] = scrub(str(ocr_meta["ocr_warning"]))
            if ocr_meta.get("ocr_preprocessed") is True:
                res["ocr_preprocessed"] = True
            return res
        prompt = _build_prompt(question)
        if eff_provider == "gemini":
            desc, used_model = _call_gemini_vision(
                mime=mime,
                b64=b64,
                prompt=prompt,
                base_url=base_url,
                model=model,
                api_key=api_key,
                timeout_sec=timeout_sec,
                opener=opener,
            )
            return {
                "vision_provider": "gemini",
                "vision_model": used_model,
                "vision_description": scrub(_cap_vision_text(desc)),
            }
        if eff_provider == "openai":
            desc, used_model = _call_openai_vision(
                mime=mime,
                b64=b64,
                prompt=prompt,
                base_url=base_url,
                model=model,
                api_key=api_key,
                timeout_sec=timeout_sec,
                opener=opener,
            )
            return {
                "vision_provider": "openai",
                "vision_model": used_model,
                "vision_description": scrub(_cap_vision_text(desc)),
            }
    except subprocess.TimeoutExpired:
        return {"vision_provider": eff_provider, "vision_error": "Local OCR timed out"}
    except Exception as exc:
        msg = scrub(str(exc)).strip()
        if api_key and api_key in msg:
            msg = msg.replace(api_key, "[REDACTED_SECRET]")
        return {"vision_provider": eff_provider, "vision_error": msg[:280] or "Vision analysis failed"}
    return {}
