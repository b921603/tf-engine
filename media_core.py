#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""media_core.py — Canonical cross-repo upstream media HTTP, auth & parsing core.

Shared byte-identically across routines (podcast/media_core.py), tf-engine
(media_core.py), htf-engine (media_core.py), and newly scaffolded engines.
Guarded by B1 (patrol raw blob comparison) and B2 (shared-sync-gate).

Design invariants:
  - Zero mutable global session state inside MediaClient (thread-safe).
  - Never retries HTTP 500 on write/create endpoints (uploadprivatemedia is
    async-create; blind retries create duplicates).
  - Never reuses authenticated sessions for third-party notification endpoints.
  - Superset-compatible parse_edit_page() and anti-spoofing is_processing_box().
"""
from __future__ import annotations

import html
import io
import json
import os
import re
import threading
import time
import unicodedata
from typing import Callable, Iterable, Mapping

import requests

PLATFORM_PROFILES: dict[str, dict[str, str]] = {
    "en": {
        "lang": "en",
        "base": "https://my.eudic.net",
        "login_host": "https://dict.eudic.net",
        "login_url": "https://dict.eudic.net/Account/Login?returnUrl=http://my.eudic.net/Account/Login",
        "return_url": "http://my.eudic.net/Account/Login",
        "cookie_domain": ".eudic.net",
        "cookie_name": "EudicWebSession",
        "default_desc": "精選英語原聲節目，適合日常精聽與複習。",
    },
    "es": {
        "lang": "es",
        "base": "https://my.esdict.cn",
        "login_host": "https://www.esdict.cn",
        "login_url": "https://www.esdict.cn/Account/Login?returnUrl=https://my.esdict.cn/Account/Login",
        "return_url": "https://my.esdict.cn/Account/Login",
        "cookie_domain": ".esdict.cn",
        "cookie_name": "EudicWebSession",
        "default_desc": "精選西語原聲節目，適合日常精聽與複習。",
    },
}


def get_platform_profile(lang: str = "en") -> dict[str, str]:
    """Return platform profile dict for lang ('en' | 'es')."""
    k = (lang or "en").strip().lower()
    if k not in PLATFORM_PROFILES:
        raise ValueError(f"unsupported platform lang: {lang!r}")
    return dict(PLATFORM_PROFILES[k])


BASE = PLATFORM_PROFILES["en"]["base"]
LOGIN_HOST = PLATFORM_PROFILES["en"]["login_host"]
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
WAF_GAP = 2.4
GAP_READ = 0.8
SLOT_BUSY = ("处理程序", "资源处理", "资源进程", "还在处理")
MAX_THUMB_BYTES = 1_990_000  # strictly < 2_000_000 (2 MB) and < 2_097_152 (2 MiB)
THUMB_TOO_LARGE_TOKENS = ("不能超过", "不能超過", "切割后上传", "切割後上傳")
BANNED_DESC_RE = re.compile(
    r"(RSS|同步|AI ?字幕|AI ?逐字稿|逐字稿|搬运|搬運|"
    r"uploadprivatemedia|needAISubtitle|官方同步)",
    re.I,
)

_RL_TITLE_TAG_RE = re.compile(
    r'<([a-zA-Z0-9]+)[^>]*class="[^"]*rl-title[^"]*"[^>]*>.*?</\1>',
    re.S,
)
_PROC_TAG_RE = re.compile(
    r'<([a-zA-Z0-9]+)[^>]*>[^<]*(正在处理|处理完成|处理失败)[^<]*</\1>'
)
_BADGE_RE = re.compile(
    r'<span[^>]*class="[^"]*(?:badge|label|state|status)[^"]*"[^>]*>([^<]+)<'
)


class AuthError(Exception):
    """Session cookie expired or redirected to login."""


class SlotBusyError(Exception):
    """Remote account 5-slot processing pool is full."""


class ChannelWriteGuardError(PermissionError):
    """Refused write to a protected or unmanaged channel/group ID."""


def parse_channel_id_set(raw) -> set[str]:
    """Parse channel/group IDs from comma/whitespace/semicolon strings, JSON, or iterables."""
    out: set[str] = set()
    if raw is None:
        return out
    if isinstance(raw, (set, frozenset, list, tuple)):
        for item in raw:
            if isinstance(item, dict):
                for k in ("cid", "gid", "id", "uuid", "channel_id", "Id"):
                    v = str(item.get(k) or "").strip().lower()
                    if v:
                        out.add(v)
            else:
                v = str(item or "").strip().lower()
                if v:
                    out.add(v)
        return out
    if isinstance(raw, dict):
        for k in ("channel_ids", "managed_ids", "protected_ids", "ids", "channels", "groups"):
            sub = raw.get(k)
            if isinstance(sub, dict):
                for ck in sub.keys():
                    v = str(ck or "").strip().lower()
                    if v and not v.startswith("_"):
                        out.add(v)
            elif isinstance(sub, (list, set, tuple)):
                out |= parse_channel_id_set(sub)
        return out
    s = str(raw).strip()
    if not s:
        return out
    if s[0] in "[{":
        try:
            return parse_channel_id_set(json.loads(s))
        except Exception:
            pass
    for tok in re.split(r"[\s,;]+", s):
        t = tok.strip().strip('"').strip("'").lower()
        if t:
            out.add(t)
    return out


def load_managed_channel_ids(path: str | None = None, *, extra: Iterable[str] | None = None,
                             env: Mapping[str, str] | None = None) -> set[str]:
    """Load managed channel/group allowlist from state/managed_channels.json + env MANAGED_CHANNEL_IDS."""
    src = os.environ if env is None else env
    out = parse_channel_id_set(src.get("MANAGED_CHANNEL_IDS", ""))
    if path and os.path.isfile(path):
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            out |= parse_channel_id_set(data)
        except Exception:
            pass
    if extra is not None:
        out |= parse_channel_id_set(list(extra))
    return out


def assert_writable_channel(
    cid: str,
    managed_ids=None,
    protected_ids=None,
    *,
    action: str = "write",
    env: Mapping[str, str] | None = None,
) -> str:
    """Hard write guard: refuses empty IDs, any PROTECTED_CHANNEL_IDS hit, or non-managed IDs.

    Never echoes protected channel IDs in error messages to prevent stdout/log leakage.
    """
    cid_norm = str(cid or "").strip().lower()
    if not cid_norm:
        raise ChannelWriteGuardError(f"REFUSED {action}: empty channel id")
    src = os.environ if env is None else env
    if protected_ids is None:
        prot_set = parse_channel_id_set(src.get("PROTECTED_CHANNEL_IDS", ""))
    else:
        prot_set = parse_channel_id_set(protected_ids)
    if cid_norm in prot_set:
        raise ChannelWriteGuardError(f"REFUSED {action}: target channel is in PROTECTED_CHANNEL_IDS")
    if managed_ids is not None:
        mgmt_set = parse_channel_id_set(managed_ids)
        if cid_norm not in mgmt_set:
            raise ChannelWriteGuardError(
                f"REFUSED {action}: target channel is not in managed_channels allowlist"
            )
    return cid_norm


def norm_text(s: str) -> str:
    """Normalize media title/name for comparison (Unicode-safe for EN/ES/CJK)."""
    nfc = unicodedata.normalize("NFC", html.unescape(s or "")).lower()
    return re.sub(r"[\W_]+", "", nfc, flags=re.UNICODE)


def ascii_slug_fold(s: str) -> str:
    """NFKD diacritic-stripping ASCII fold for safe slugs/filenames (e.g. 'Español con Juan' -> 'espanol_con_juan')."""
    nfkd = unicodedata.normalize("NFKD", s or "")
    stripped = "".join(ch for ch in nfkd if not unicodedata.combining(ch))
    return re.sub(r"[^a-z0-9]+", "_", stripped.lower()).strip("_")


def is_processing_box(box_html: str) -> bool:
    """Detect whether a GetPrivateMedias dragBox item is currently '正在处理'.

    Checks explicit status badge spans first and strips rl-title elements/title
    attributes so episode titles mentioning 正在处理/处理完成 cannot spoof state.
    """
    b = box_html or ""
    for m_badge in _BADGE_RE.finditer(b):
        txt = html.unescape(m_badge.group(1)).strip()
        if "正在处理" in txt:
            return True
        if "处理完成" in txt or "处理失败" in txt or "失败" in txt:
            return False
    cleaned = _RL_TITLE_TAG_RE.sub("", b)
    cleaned = re.sub(r'title="[^"]*"', "", cleaned)
    m_tag = _PROC_TAG_RE.search(cleaned)
    if m_tag:
        return m_tag.group(2) == "正在处理"
    return "正在处理" in cleaned


def parse_edit_page(text: str) -> dict:
    """Superset-compatible parser for /Ting/upload edit page HTML.

    Populates keys used by both tfs/htf engines (intros, thumb_fid) and
    face-maint/patrol helpers (intros_html, thumb_data_src, thumb_fileid).
    """
    t = text or ""
    out = {}
    m = (
        re.search(r'class="[^"]*media_name[^"]*"[^>]*value="([^"]*)"', t)
        or re.search(r'id="media_name"[^>]*value="([^"]*)"', t)
        or re.search(r'name="title"[^>]*value="([^"]*)"', t)
    )
    out["title"] = html.unescape(m.group(1)) if m else ""

    m = re.search(r'<textarea[^>]*id="media_textarea"[^>]*>(.*?)</textarea>', t, re.S)
    lrc = m.group(1) if m else ""
    lrc = (
        lrc.replace("&#xD;", "\r")
        .replace("&#xA;", "\n")
        .replace("&#13;", "\r")
        .replace("&#10;", "\n")
    )
    out["lrc"] = html.unescape(lrc)

    m = re.search(
        r'class="[^"]*add_channel_textarea_last[^"]*"[^>]*>(.*?)</textarea>',
        t,
        re.S,
    )
    out["desc"] = html.unescape(m.group(1)).strip() if m else ""

    m = re.search(r'class="ueditor_text[^"]*"[^>]*>(.*?)</div>', t, re.S)
    intros = m.group(1).strip() if m else ""
    out["intros"] = intros
    out["intros_html"] = intros

    m = re.search(r'class="channel_img_img_last"[^>]*data-src="([^"]*)"', t)
    if not m:
        m = re.search(r'class="channel_img_img_last"[^>]*src="([^"]*)"', t)
    out["thumb_data_src"] = m.group(1) if m else ""

    m = re.search(r'class="[^"]*text_add_img_last[^"]*"[^>]*data-fileid="([^"]*)"', t)
    if not m:
        m = re.search(r'data-fileid="([^"]+)"[^>]*class="[^"]*text_add_img_last', t)
    if not m:
        m = re.search(r'text_add_img_last"[^>]*data-fileid="([^"]*)"', t)
    tfid = m.group(1) if m else ""
    out["thumb_fid"] = tfid
    out["thumb_fileid"] = tfid
    return out


def parse_media_boxes(html_text: str) -> list[dict]:
    """Parse GetPrivateMedias HTML page into structured media item dicts."""
    out = []
    for box in re.split(r'<div class="dragBox">', html_text or "")[1:]:
        tm = re.search(r'rl-title"[^>]*title="([^"]*)"', box)
        mid = re.search(r'media_id"[^>]*data="([^"]+)"', box)
        if not (tm and mid):
            continue
        z = re.search(r'class="img-zlg"[^>]*src="([^"]*)"', box)
        img_src = z.group(1) if z else ""
        bare = (
            ("no-cover" in box)
            or ("default.png" in box)
            or ("media_default.png" in img_src)
        )
        out.append(
            {
                "title": html.unescape(tm.group(1)),
                "mid": mid.group(1),
                "bare": bare,
                "processing": is_processing_box(box),
            }
        )
    return out


def parse_banned_response(val) -> bool:
    """Interpret IsBannedWords response (bare bool OR JSON dict {success: false})."""
    if isinstance(val, bool):
        return val
    if isinstance(val, dict):
        return val.get("success") is False
    return False


def clean_public_text(raw: str, fallback: str = "", max_len: int = 280, lang: str = "en") -> str:
    """Sanitize public channel/group text: strip HTML/CDATA/URLs and banned tokens."""
    s = raw or ""
    s = re.sub(r"<!\[CDATA\[(.*?)\]\]>", r"\1", s, flags=re.S)
    for _ in range(2):
        unesc = html.unescape(s)
        if unesc == s:
            break
        s = unesc
    s = re.sub(r"<[^>]+>", " ", s)
    s = html.unescape(s)
    s = re.sub(r"https?://\S+", "", s)
    s = BANNED_DESC_RE.sub("", s)
    s = re.sub(r"\s+", " ", s)
    s = re.sub(r"\s+([,.!?;:])", r"\1", s).strip(" \t\r\n-|•·")
    if max_len and len(s) > max_len:
        cut = s[:max_len].rsplit(" ", 1)[0].strip()
        s = (cut if len(cut) >= max_len // 2 else s[:max_len].strip()).rstrip(",;:") + "…"
    if len(s) < 8 or BANNED_DESC_RE.search(s):
        fb = BANNED_DESC_RE.sub("", fallback or "").strip()
        default_desc = PLATFORM_PROFILES.get((lang or "en").strip().lower(), PLATFORM_PROFILES["en"])["default_desc"]
        return fb or default_desc
    return s


def compress_cover(img_bytes: bytes, max_dim: int = 500, max_kb: int = 180) -> bytes:
    """Compress cover image to JPEG <= max_dim px and <= max_kb KB when Pillow is available."""
    if not img_bytes:
        return b""
    try:
        from PIL import Image

        im = Image.open(io.BytesIO(img_bytes)).convert("RGB")
        target_dim = max(300, int(max_dim))
        if max(im.size) > target_dim:
            im.thumbnail((target_dim, target_dim), Image.LANCZOS)
        limit = max(32, int(max_kb)) * 1024
        best = b""
        for quality in (86, 78, 70, 62, 52):
            buf = io.BytesIO()
            im.save(buf, "JPEG", quality=quality, optimize=True)
            best = buf.getvalue()
            if len(best) <= limit:
                return best
        return best or img_bytes
    except Exception:
        return img_bytes


def fit_thumb_bytes(img_bytes: bytes, max_bytes: int = MAX_THUMB_BYTES) -> bytes:
    """Ensure thumbnail image bytes fit strictly under max_bytes (default 1.99 MB < 2M).

    - Pass-through unchanged when already <= max_bytes (zero quality loss).
    - When > max_bytes, uses Pillow to encode JPEG maximizing visual quality just
      below max_bytes via binary search on quality, falling back to gentle 0.85x
      dimension scaling only if acceptable JPEG quality still exceeds max_bytes.
    - Gracefully returns original bytes if Pillow is unavailable or decode fails.
    """
    if not img_bytes or len(img_bytes) <= max_bytes:
        return img_bytes
    try:
        from PIL import Image, ImageFile

        if getattr(ImageFile, "MAXBLOCK", 0) < 4 * 1024 * 1024:
            ImageFile.MAXBLOCK = 4 * 1024 * 1024

        im = Image.open(io.BytesIO(img_bytes))
        if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
            rgba = im.convert("RGBA")
            bg = Image.new("RGB", rgba.size, (255, 255, 255))
            bg.paste(rgba, mask=rgba.split()[-1])
            im = bg
        elif im.mode != "RGB":
            im = im.convert("RGB")

        def _encode(img, q: int, subsampling: int | None = None) -> bytes:
            kw = {"quality": q, "optimize": True}
            if subsampling is not None:
                kw["subsampling"] = subsampling
            try:
                buf = io.BytesIO()
                img.save(buf, "JPEG", **kw)
                return buf.getvalue()
            except OSError:
                kw["optimize"] = False
                buf = io.BytesIO()
                img.save(buf, "JPEG", **kw)
                return buf.getvalue()

        work = im
        smallest = b""
        for step in range(10):
            # Prefer full crispness at current resolution if it already fits
            for sub in (0, None):
                b95 = _encode(work, 95, subsampling=sub)
                if len(b95) <= max_bytes:
                    return b95
            min_q = 75 if step < 4 else 55
            bmin = _encode(work, min_q)
            if not smallest or len(bmin) < len(smallest):
                smallest = bmin
            if len(bmin) <= max_bytes:
                lo, hi = min_q, 94
                best = bmin
                while lo <= hi:
                    mid = (lo + hi) // 2
                    cand = _encode(work, mid)
                    if len(cand) <= max_bytes:
                        best = cand
                        lo = mid + 1
                    else:
                        hi = mid - 1
                return best
            w, h = work.size
            nw, nh = max(256, int(w * 0.85)), max(256, int(h * 0.85))
            if (nw, nh) == (w, h):
                break
            work = im.resize((nw, nh), Image.LANCZOS)

        # Last-resort quality ramp at smallest resolution
        for q in (45, 35, 25):
            cand = _encode(work, q)
            if len(cand) <= max_bytes:
                return cand
            if not smallest or len(cand) < len(smallest):
                smallest = cand
        return smallest or img_bytes
    except Exception:
        return img_bytes


def prepare_thumb_upload(
    filename: str,
    payload: bytes,
    mime: str,
    max_bytes: int = MAX_THUMB_BYTES,
) -> tuple[str, bytes, str]:
    """Compress oversized thumbnail payloads and align JPEG filename/mime when re-encoded."""
    out = fit_thumb_bytes(payload, max_bytes=max_bytes)
    if out is not payload and out[:2] == b"\xff\xd8":
        fn = filename or "cover.jpg"
        if not fn.lower().endswith((".jpg", ".jpeg")):
            stem = fn.rsplit(".", 1)[0] if "." in fn else fn
            fn = f"{stem}.jpg"
        return fn, out, "image/jpeg"
    return filename, out, mime


def build_upload_media_payload(
    cid: str,
    title: str,
    thumb_fid: str,
    media_fid: str,
    desc: str,
    *,
    ai_sub: bool = True,
    acct_is_vip: bool = True,
    media_id: str = "",
    lrc: str = "",
    intros: str = "",
    edit_mode: bool = False,
) -> dict:
    """Build verified /ting/uploadprivatemedia form payload.

    - Create mode: VIP + ai_sub sets needMachineTranslation='true'; omits dead
      allowMachineTranslation key.
    - Edit mode: preserves existing lrc/intros, disables needAISubtitle by default
      unless ai_sub=True is explicitly requested.
    """
    if edit_mode:
        return {
            "id": media_id,
            "title": title,
            "channelId": cid,
            "thumb": thumb_fid or "",
            "lrc": lrc or "",
            "needProcessLrc": "false",
            "needKeepformat": "false",
            "reformatParagraph": "false",
            "splitLongSentence": "true",
            "needMachineTranslation": "true" if (ai_sub and acct_is_vip) else "false",
            "needAISubtitle": "true" if ai_sub else "false",
            "description": (desc or "")[:3000],
            "mediatype": "0",
            "intros": intros or "",
            "istiming": "false",
            "timing": "",
            "html": "",
            "insertImage": "true",
            "mdChapterId": "",
        }
    return {
        "id": media_id or "",
        "title": title,
        "channelId": cid,
        "thumb": thumb_fid or "",
        "media": media_fid or "",
        "voice": "",
        "textAudioMode": "standard",
        "podcastVoices": "",
        "podcastSpeakers": "",
        "lrc": lrc or "",
        "needProcessLrc": "false",
        "needKeepformat": "false",
        "reformatParagraph": "true",
        "splitLongSentence": "true",
        "needMachineTranslation": "true" if (ai_sub and acct_is_vip) else "false",
        "needAISubtitle": "true" if ai_sub else "false",
        "description": (desc or "")[:3000],
        "mediatype": "0",
        "intros": intros or "",
        "istiming": "false",
        "timing": "",
        "html": "",
        "insertImage": "false",
        "mdChapterId": "",
    }


def req_with_session(
    session_getter: Callable[[], requests.Session],
    method: str,
    url: str,
    *,
    data=None,
    files=None,
    headers=None,
    timeout=60,
    tries: int = 6,
    auth_check: bool = True,
    gap_write: float = WAF_GAP,
    gap_read: float = GAP_READ,
    last_req: list | None = None,
    req_lock: threading.Lock | None = None,
    sleep_fn: Callable[[float], None] | None = None,
    log_fn: Callable[[str], None] | None = None,
    reset_pool_fn: Callable | None = None,
    retry_exc_hook: Callable | None = None,
    auth_exc_cls=AuthError,
):
    """Canonical rate-gated HTTP request with WAF backoff & auth detection.

    NEVER retries HTTP 500 (async-create endpoints would create duplicates).
    """
    sleeper = sleep_fn or time.sleep
    eff_timeout = float(timeout[1]) if isinstance(timeout, tuple) else timeout
    gap = gap_read if str(method).upper() == "GET" else gap_write
    kw = {}
    if headers:
        kw["headers"] = headers
    if files:
        kw["files"] = files

    for k in range(tries):
        wait = 0.0
        if last_req is not None:
            if req_lock is not None:
                with req_lock:
                    now = time.time()
                    wait = last_req[0] + gap - now
                    last_req[0] = (now + wait + 0.15) if wait > 0 else now
            else:
                now = time.time()
                wait = last_req[0] + gap - now
                if wait > 0:
                    sleeper(wait + 0.15)
                last_req[0] = time.time()
                wait = 0.0
        if wait > 0:
            sleeper(wait + 0.15)

        ses = session_getter()
        try:
            r = ses.request(method, url, data=data, timeout=eff_timeout, **kw)
            if auth_check and r.status_code in (302, 401):
                raise auth_exc_cls(f"HTTP {r.status_code} — cookie expired?")
            txt = r.text if not files else (r.text or "")
            if (
                auth_check
                and r.status_code == 200
                and "EudicWebSession" in (txt or "")[:4000]
                and "uploadprivatemedia" not in url
            ):
                raise auth_exc_cls("redirected to login — cookie expired?")
            if r.status_code in (429, 502, 503, 504):
                if k < tries - 1:
                    if log_fn:
                        log_fn(f"  http retry {k}: HTTP {r.status_code} {url.split('/')[-1][:40]}")
                    sleeper(min(4 + 5 * k, 25))
                    continue
                raise IOError(f"HTTP {r.status_code}")
            return r
        except auth_exc_cls:
            raise
        except Exception as ex:
            if reset_pool_fn is not None:
                is_conn = isinstance(
                    ex, (requests.exceptions.SSLError, requests.exceptions.ConnectionError)
                )
                if is_conn or (retry_exc_hook and retry_exc_hook(ex)):
                    reset_pool_fn(ses)
            if log_fn:
                log_fn(f"  http retry{k}: {type(ex).__name__} {str(ex)[:70]}")
            if k == tries - 1:
                raise
            sleeper(min(4 + 5 * k, 25))
    raise RuntimeError(f"http exhausted: {url[:80]}")


def req_json_with(
    req_fn: Callable,
    method: str,
    url: str,
    *,
    data=None,
    files=None,
    headers=None,
    timeout=60,
    tries: int = 6,
    auth_check: bool = True,
    expect_key: str | None = None,
    sleep_fn: Callable[[float], None] | None = None,
    log_fn: Callable[[str], None] | None = None,
    auth_exc_cls=AuthError,
):
    """JSON wrapper over req_fn: retries empty/null body, JSONDecodeError, missing key, or non-200."""
    sleeper = sleep_fn or time.sleep
    last_err = None
    for i in range(tries):
        try:
            r = req_fn(
                method,
                url,
                data=data,
                files=files,
                headers=headers,
                timeout=timeout,
                tries=1,
                auth_check=auth_check,
            )
            body = (r.text or "").strip()
            if r.status_code != 200:
                raise RuntimeError(f"HTTP {r.status_code}: {body[:80]}")
            if not body:
                raise ValueError("empty response body")
            res = json.loads(body)
            if res is None:
                raise ValueError("null JSON response")
            if expect_key and (not isinstance(res, dict) or res.get(expect_key) is None):
                raise ValueError(f"missing JSON key {expect_key!r}: {body[:80]}")
            return res
        except auth_exc_cls:
            raise
        except Exception as e:
            last_err = e
            if i == tries - 1:
                raise
            if log_fn:
                log_fn(f"  json retry {i}: {type(e).__name__} {str(e)[:70]}")
            sleeper(min(4 + 5 * i, 25))
    raise last_err or RuntimeError("unreachable")


def login_password(
    user: str,
    password: str,
    *,
    base: str | None = None,
    login_host: str | None = None,
    return_url: str | None = None,
    cookie_domain: str | None = None,
    cookie_name: str | None = None,
    lang: str = "en",
    timeout: int = 45,
) -> str:
    """Authenticate with username/password on a fresh Session; returns verified Cookie header."""
    if not user or not password:
        raise AuthError("missing login credentials")
    profile = get_platform_profile(lang)
    eff_login_host = (login_host or profile["login_host"]).rstrip("/")
    eff_return_url = return_url or profile["return_url"]
    eff_cookie_dom = (cookie_domain or profile["cookie_domain"]).lstrip(".").lower()
    eff_cookie_name = cookie_name or profile["cookie_name"]
    s = requests.Session()
    try:
        s.headers.update({**UA, "Referer": f"{eff_login_host}/account/login"})
        s.get(
            f"{eff_login_host}/account/login",
            params={"returnUrl": eff_return_url},
            timeout=timeout,
        )
        s.post(
            f"{eff_login_host}/Account/Login",
            params={"returnUrl": eff_return_url},
            data={
                "UserName": user,
                "Password": password,
                "returnUrl": eff_return_url,
                "RememberMe": "true",
            },
            timeout=timeout,
            allow_redirects=True,
        )
        ck = {
            c.name: c.value
            for c in s.cookies
            if (c.domain or "").lower().endswith(eff_cookie_dom)
            and c.name not in ("__cf_bm", "cf_clearance", "__cf_chl")
        }
        raw = "; ".join(f"{k}={v}" for k, v in sorted(ck.items()))
        if eff_cookie_name not in raw:
            raise RuntimeError("login did not yield session cookie")
        return raw
    finally:
        try:
            s.close()
        except Exception:
            pass


class MediaClient:
    """Thread-safe upstream media API client with isolated Session and serialized relogin."""

    def __init__(
        self,
        *,
        base: str | None = None,
        login_host: str | None = None,
        cookie: str = "",
        user: str = "",
        password: str = "",
        gap_write: float = WAF_GAP,
        gap_read: float = GAP_READ,
        lang: str = "en",
        log_fn: Callable[[str], None] | None = None,
        on_cookie_refreshed: Callable[[str], None] | None = None,
        managed_ids=None,
        protected_ids=None,
    ):
        self.profile = get_platform_profile(lang)
        self.lang = self.profile["lang"]
        self.base = (base or self.profile["base"]).rstrip("/")
        self.login_host = (login_host or self.profile["login_host"]).rstrip("/")
        self.user = user
        self.password = password
        self.gap_write = gap_write
        self.gap_read = gap_read
        self.log = log_fn or (lambda m: None)
        self.on_cookie_refreshed = on_cookie_refreshed
        self.managed_ids = managed_ids
        self.protected_ids = protected_ids
        self._req_lock = threading.Lock()
        self._relogin_lock = threading.Lock()
        self._last_req = [0.0]
        self._ses_gen = [0]
        self._tls = threading.local()
        self.ses = requests.Session()
        self.ses.headers.update(
            {
                **UA,
                "X-Requested-With": "XMLHttpRequest",
                "Referer": f"{self.base}/ting/index",
                "Origin": self.base,
            }
        )
        if cookie:
            self.set_cookie(cookie)

    def set_cookie(self, cookie: str) -> None:
        self.ses.headers["Cookie"] = (cookie or "").strip()
        self._ses_gen[0] += 1

    def get_cookie(self) -> str:
        return self.ses.headers.get("Cookie", "")

    def _get_session(self) -> requests.Session:
        if threading.current_thread() is threading.main_thread():
            return self.ses
        if not isinstance(self.ses, requests.Session):
            return self.ses
        if getattr(self.ses.request, "__self__", None) is not self.ses:
            return self.ses
        gen = self._ses_gen[0]
        wses = getattr(self._tls, "ses", None)
        if wses is None or getattr(self._tls, "gen", -1) != gen:
            if wses is not None:
                try:
                    wses.close()
                except Exception:
                    pass
            wses = requests.Session()
            wses.headers.update(dict(self.ses.headers))
            try:
                wses.cookies.update(self.ses.cookies)
            except Exception:
                pass
            self._tls.ses = wses
            self._tls.gen = gen
        return wses

    def _reset_pool(self, ses) -> None:
        if not isinstance(ses, requests.Session):
            return
        try:
            ses.close()
        except Exception:
            pass
        if ses is not self.ses and getattr(self._tls, "ses", None) is ses:
            self._tls.ses = None

    def req(
        self,
        method: str,
        url: str,
        *,
        data=None,
        files=None,
        headers=None,
        timeout=60,
        tries: int = 6,
        auth_check: bool = True,
    ):
        full_url = url if url.startswith("http") else f"{self.base}/{url.lstrip('/')}"
        return req_with_session(
            self._get_session,
            method,
            full_url,
            data=data,
            files=files,
            headers=headers,
            timeout=timeout,
            tries=tries,
            auth_check=auth_check,
            gap_write=self.gap_write,
            gap_read=self.gap_read,
            last_req=self._last_req,
            req_lock=self._req_lock,
            log_fn=self.log,
            reset_pool_fn=self._reset_pool,
            auth_exc_cls=AuthError,
        )

    def req_json(
        self,
        method: str,
        url: str,
        *,
        data=None,
        files=None,
        headers=None,
        timeout=60,
        tries: int = 6,
        auth_check: bool = True,
        expect_key: str | None = None,
    ):
        return req_json_with(
            self.req,
            method,
            url,
            data=data,
            files=files,
            headers=headers,
            timeout=timeout,
            tries=tries,
            auth_check=auth_check,
            expect_key=expect_key,
            log_fn=self.log,
            auth_exc_cls=AuthError,
        )

    def login(self, user: str = "", password: str = "", cookie: str = "",
              force_password: bool = False) -> str:
        """Verify existing cookie or execute serialized password login."""
        with self._relogin_lock:
            u = user or self.user
            p = password or self.password
            if u:
                self.user = u
            if p:
                self.password = p
            raw_ck = "" if force_password else (cookie or self.get_cookie())
            if raw_ck:
                self.set_cookie(raw_ck)
                try:
                    j = self.req_json(
                        "GET",
                        f"{self.base}/ting/GetPrivateChannels",
                        timeout=45,
                        tries=2,
                        expect_key="channelList",
                    )
                    if isinstance(j, dict) and "channelList" in j:
                        return raw_ck
                except Exception:
                    self.log("cookie verify failed -> password login")
            new_ck = login_password(
                self.user,
                self.password,
                base=self.base,
                login_host=self.login_host,
                lang=self.lang,
            )
            self.set_cookie(new_ck)
            j = self.req_json(
                "GET",
                f"{self.base}/ting/GetPrivateChannels",
                timeout=45,
                tries=3,
                expect_key="channelList",
            )
            if not isinstance(j, dict) or "channelList" not in j:
                raise RuntimeError("cookie verify failed after password login")
            if self.on_cookie_refreshed:
                try:
                    self.on_cookie_refreshed(new_ck)
                except Exception:
                    pass
            return new_ck

    def is_banned_words(self, text: str, channel_id: str = "") -> bool:
        try:
            res = self.req_json(
                "POST",
                f"{self.base}/ting/IsBannedWords",
                data={"name": text, "channelId": channel_id},
                timeout=30,
                tries=3,
            )
            return parse_banned_response(res)
        except AuthError:
            raise
        except Exception:
            return False

    def upload_ting_file(self, kind: str, filename: str, payload: bytes, mime: str,
                         *, timeout: int | None = None, tries: int | None = None) -> str | None:
        big = kind != "thumb"
        if not big and payload:
            orig_len = len(payload)
            filename, payload, mime = prepare_thumb_upload(filename, payload, mime)
            if len(payload) < orig_len:
                self.log(f"  thumb compress: {orig_len // 1024}KB -> {len(payload) // 1024}KB")
        eff_timeout = timeout if timeout is not None else (900 if big else 180)
        eff_tries = tries if tries is not None else (2 if big else 6)
        files = {"file": (filename, payload, mime)}
        for i in range(eff_tries):
            busy = False
            try:
                r = self.req(
                    "POST",
                    f"{self.base}/ting/UploadTingFile?type={kind}",
                    files=files,
                    timeout=eff_timeout,
                    tries=1,
                )
                j = json.loads(r.text or "{}")
                if j.get("success") and (j.get("fileId") or j.get("result")):
                    return j.get("fileId") or j.get("result").split("/")[-1]
                txt = r.text or ""
                if not big and any(tok in txt for tok in THUMB_TOO_LARGE_TOKENS):
                    self.log(f"  upload {kind} rejected (size): {txt[:90]}")
                    return None
                busy = any(tok in txt for tok in SLOT_BUSY)
            except AuthError:
                raise
            except Exception as ex:
                self.log(f"  upload {kind} try{i} err: {str(ex)[:70]}")
            if i < eff_tries - 1:
                time.sleep(45 if busy else min(3 + 3 * i, 18))
        return None

    def _guard_channel(self, cid: str, action: str) -> None:
        assert_writable_channel(
            cid,
            managed_ids=self.managed_ids,
            protected_ids=self.protected_ids,
            action=action,
        )

    def upload_private_media(self, payload: dict, timeout: int = 120) -> tuple[bool, str]:
        """Single-shot POST to /ting/uploadprivatemedia (never blind-retries HTTP 500)."""
        cid = str((payload or {}).get("channelId") or "")
        self._guard_channel(cid, "upload_private_media")
        r = self.req(
            "POST",
            f"{self.base}/ting/uploadprivatemedia",
            data=payload,
            timeout=timeout,
            tries=1,
        )
        txt = r.text or ""
        flat = txt.replace(" ", "")
        if r.status_code == 200 and ('"code":200' in flat or '"success":true' in flat or "保存成功" in txt):
            return True, txt
        if any(tok in txt for tok in SLOT_BUSY):
            raise SlotBusyError(f"slot busy: {txt[:120]}")
        return False, f"HTTP {r.status_code}: {txt[:120]}"

    def list_channels(self) -> list[dict]:
        j = self.req_json(
            "GET",
            f"{self.base}/ting/GetPrivateChannels",
            timeout=45,
            expect_key="channelList",
        )
        return (j.get("channelList") or {}).get("UploadedChannels") or []

    def list_groups(self) -> list[dict]:
        j = self.req_json(
            "POST",
            f"{self.base}/ting/GetPrivateGroups?withDefault=false",
            data="",
            timeout=40,
            expect_key="channelList",
        )
        return (j.get("channelList") or {}).get("UploadedChannels") or []

    def list_channel_media(self, cid: str, sortbys=(0,), max_pages: int = 50) -> list[dict]:
        out, seen = [], set()
        for sb in sortbys:
            for pg in range(max_pages):
                r = self.req(
                    "GET",
                    f"{self.base}/ting/GetPrivateMedias?sortby={sb}&page={pg}&channelId={cid}",
                    timeout=45,
                )
                txt = r.text or ""
                if not txt.strip():
                    break
                items = parse_media_boxes(txt)
                if not items:
                    break
                for it in items:
                    if it["mid"] not in seen:
                        seen.add(it["mid"])
                        out.append(it)
        return out

    def move_media_to_top(self, cid: str, mid: str) -> bool:
        self._guard_channel(cid, "move_media_to_top")
        r = self.req(
            "POST",
            f"{self.base}/ting/MoveMedia2Top",
            data={"channelId": cid, "mediaId": mid},
            timeout=45,
            tries=2,
        )
        return r.status_code == 200 and '"success":true' in (r.text or "").replace(" ", "")

    def order_private_media(self, cid: str, mids: list[str], style: str = "brackets") -> bool:
        self._guard_channel(cid, "order_private_media")
        if not mids:
            return True
        if style == "brackets":
            data = {"mediaIds[]": mids, "channelId": cid}
        else:
            data = [("channelId", cid)] + [("mediaIds", m) for m in mids]
        r = self.req("POST", f"{self.base}/ting/OrderPriveteMedia", data=data, timeout=120)
        return r.status_code == 200 and '"success":true' in (r.text or "").replace(" ", "")

    def delete_private_media(self, mid: str, cid: str | None = None) -> bool:
        if cid is not None:
            self._guard_channel(cid, "delete_private_media")
        r = self.req(
            "POST",
            f"{self.base}/ting/DeletePriveteMedia",
            data=[("mediaIds", mid)],
            timeout=60,
            tries=2,
        )
        return r.status_code == 200 and '"success":true' in (r.text or "").replace(" ", "")

    def delete_private_channel(self, cid: str) -> bool:
        self._guard_channel(cid, "delete_private_channel")
        r = self.req(
            "POST",
            f"{self.base}/ting/DeletePrivateChannel",
            data={"channelId": cid},
            timeout=60,
            tries=1,
        )
        return r.status_code == 200 and '"success":true' in (r.text or "").replace(" ", "")

    def get_edit_page(self, cid: str, mid: str) -> dict:
        """Fetch /Ting/upload edit page for a single media item and parse superset metadata."""
        r = self.req(
            "GET",
            f"{self.base}/Ting/upload?channelid={cid}&mediaid={mid}&itemType=0",
            timeout=45,
            tries=2,
        )
        if r.status_code != 200 or not (r.text or "").strip():
            return {}
        return parse_edit_page(r.text)

    def batch_ai_subtitle(self, cid: str, mids: list[str]) -> bool:
        """Queue server-side AI subtitles via verified jQuery mediaIds[] contract (VIP only)."""
        self._guard_channel(cid, "batch_ai_subtitle")
        if not mids:
            return True
        r = self.req(
            "POST",
            f"{self.base}/ting/BatchAiSubtitle",
            data={"mediaIds[]": list(mids), "channelId": cid},
            timeout=60,
            tries=2,
        )
        flat = (r.text or "").replace(" ", "")
        return r.status_code == 200 and '"success":true' in flat

    def add_channels_to_group(self, gid: str, channel_ids: list[str]) -> bool:
        self._guard_channel(gid, "add_channels_to_group")
        for c in (channel_ids or []):
            self._guard_channel(c, "add_channels_to_group:member")
        r = self.req(
            "POST",
            f"{self.base}/ting/AddChannelsToPrivateGroup",
            data=[("groupId", gid)] + [("channelIds", c) for c in channel_ids],
            timeout=60,
        )
        txt = (r.text or "").strip()
        flat = txt.replace(" ", "")
        return (
            r.status_code == 200
            and bool(txt)
            and not txt.startswith("<")
            and '"success":false' not in flat
            and '"code":500' not in flat
        )

    def update_private_channel(
        self,
        cid: str,
        name: str,
        description: str,
        thumb: str | None = "",
        channel_type: str = "",
        itemtype: int | None = None,
    ) -> bool:
        self._guard_channel(cid, "update_private_channel")
        qs = f"?itemtype={itemtype}" if itemtype is not None else ""
        # Group updates (?itemtype=7) reliably accept 'id' first; regular channels accept 'channelId'/'id'
        keys = ("id", "channelId") if itemtype == 7 else ("channelId", "id")
        for key in keys:
            data = {
                key: cid,
                "name": name,
                "description": description,
                "channelType": channel_type,
            }
            if thumb is not None:
                data["thumb"] = thumb
            r = self.req("POST", f"{self.base}/ting/UpdatePrivateChannel{qs}", data=data, timeout=60)
            txt = (r.text or "").strip()
            flat = txt.replace(" ", "")
            if (
                r.status_code == 200
                and bool(txt)
                and not txt.startswith("<")
                and '"success":false' not in flat
                and '"code":500' not in flat
            ):
                return True
        return False

    def close(self) -> None:
        try:
            self.ses.close()
        except Exception:
            pass


def load_fleet_accts_env(env: Mapping[str, str] | None = None) -> dict[str, dict[str, str]]:
    """Parse optional single-secret FLEET_ACCTS_JSON mapping acct -> {user, password, cookie}.

    Returns {} cleanly when unset or malformed so legacy per-account env vars remain 100% intact.
    """
    src = os.environ if env is None else env
    raw = (src.get("FLEET_ACCTS_JSON") or "").strip()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except Exception:
        return {}
    if not isinstance(parsed, dict):
        return {}
    out: dict[str, dict[str, str]] = {}
    for k, v in parsed.items():
        if not isinstance(k, str) or not isinstance(v, dict):
            continue
        acct = k.strip().lower()
        if not acct:
            continue
        user = str(v.get("user") or v.get("svc_user") or v.get("username") or "").strip()
        pwd = str(v.get("pass") or v.get("password") or v.get("svc_pass") or "").strip()
        cookie = str(v.get("cookie") or v.get("podcast_cookie") or "").strip()
        out[acct] = {"user": user, "password": pwd, "cookie": cookie}
    return out


def resolve_account_creds(
    acct: str = "main",
    env: Mapping[str, str] | None = None,
) -> tuple[str, str, str]:
    """Resolve (user, password, cookie) for an account.

    100% backward-compatible with individual env vars (SVC_USER/SVC_PASS/PODCAST_COOKIE,
    SVC_USER__{ACCT}/SVC_PASS__{ACCT}, {ACCT}_SVC_USER/{ACCT}_SVC_PASS) while transparently
    supporting the optional consolidated FLEET_ACCTS_JSON secret.
    """
    src = os.environ if env is None else env
    acct_norm = (acct or "main").strip().lower() or "main"
    if acct_norm == "main":
        u = (src.get("SVC_USER") or "").strip()
        p = (src.get("SVC_PASS") or "").strip()
        ck = (src.get("PODCAST_COOKIE") or "").strip()
    else:
        up = acct_norm.upper()
        u = (src.get(f"SVC_USER__{up}") or src.get(f"{up}_SVC_USER") or "").strip()
        p = (src.get(f"SVC_PASS__{up}") or src.get(f"{up}_SVC_PASS") or "").strip()
        ck = (src.get(f"PODCAST_COOKIE__{up}") or src.get(f"{up}_PODCAST_COOKIE") or "").strip()
    if not (u and p) or (acct_norm == "main" and not ck):
        accts = load_fleet_accts_env(src)
        rec = accts.get(acct_norm)
        if isinstance(rec, dict):
            u = u or rec.get("user", "")
            p = p or rec.get("password", "")
            ck = ck or rec.get("cookie", "")
    return u, p, ck


EudicClient = MediaClient
