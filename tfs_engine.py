#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""TFS engine — The Tim Ferriss Show → personal listening-library semi-permanent pipeline.
Derived from the proven htf_engine (BBR-era). Multi-channel, AI-subtitle-first,
live-fetch rotation, password auto-relogin. See docs/DESIGN.md.
"""
import argparse
import difflib
import html
import io
import base64
import json
import os
import re
import unicodedata
import subprocess
import sys
import tempfile
import time
import threading
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

import requests
import media_core as _MC
import ntfy as _NTFY

# ─────────────────────────── configuration ───────────────────────────
EUDIC = "https://my.eudic.net"
CH_PREFIX = "The Tim Ferriss Show"
RSS = "https://rss.art19.com/tim-ferriss-show"
PS_BASE = "https://podscripts.co/podcasts/the-tim-ferriss-show"   # legacy verify
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/126.0"}
SEG = 3600                      # eudic single-article audio limit (s)

GAP = 2.4                       # min seconds between eudic requests
ROT_BUDGET = int(os.environ.get("ROT_BUDGET", "1400"))   # rotate run budget (s)

BASE = os.environ.get("TFS_BASE", os.path.join(os.getcwd(), "state"))
ROTDIR = os.environ.get("TFS_ROTDIR", BASE)   # per-shard rotate state (cache-isolated)
os.makedirs(BASE, exist_ok=True)
os.makedirs(ROTDIR, exist_ok=True)

NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "").strip()
NTFY_PROGRESS_TOPIC = os.environ.get("NTFY_PROGRESS_TOPIC", "").strip()

FINE_TS = re.compile(r"^\d{1,2}:\d{2}([.:]\d{1,3})?$")    # bare "00:00" chips
PS_RE = re.compile(r'data-seconds="(\d+)"[^>]*>(.*?)</span>', re.S)


def log(*a):
    s = " ".join(str(x) for x in a)
    print(f"[{time.strftime('%F %T')}] {s}", flush=True)


_STATE_LOCK = threading.RLock()
_FFMPEG_LOCK = threading.Lock()


def ntfy(title, body, prio=3, progress=False):
    """progress=True → high-volume progress lane (NTFY_PROGRESS_TOPIC);
    alerts/keepalive/audit stay on the control lane (NTFY_TOPIC)."""
    topic = NTFY_PROGRESS_TOPIC if (progress and NTFY_PROGRESS_TOPIC) else NTFY_TOPIC
    if not topic:
        log("(ntfy disabled — no topic)")
        return
    with _STATE_LOCK:
        ok = _NTFY.send((title or "")[:80], body, prio=prio, tags=["robot"],
                        url=topic, log=log, timeout=30)
        if ok:
            log(f"→ ntfy[{topic.split('-')[0]}]: {title}")


# ─────────────────────────── upstream HTTP layer ───────────────────────────
AuthError = _MC.AuthError


def _cookie_header():
    c = os.environ.get("EUDIC_COOKIE", "").strip()
    if not c:
        sys.exit("✗ EUDIC_COOKIE env missing — set it to the raw Cookie header "
                 "from a logged-in my.eudic.net session (see README)")
    return c


SES = requests.Session()
SES.headers.update({"Cookie": _cookie_header(),
                    "X-Requested-With": "XMLHttpRequest",
                    "Referer": f"{EUDIC}/ting/index",
                    "Origin": EUDIC, **UA})

_last_req = [0.0]


def req(method, url, *, data=None, files=None, headers=None, timeout=60, tries=6, auth_check=True):
    """Rate-gated, WAF-tolerant request delegated to shared media_core.
    Never retries HTTP 500 (uploadprivatemedia is async-create; blind retry creates duplicates)."""
    return _MC.req_with_session(
        lambda: SES,
        method,
        url,
        data=data,
        files=files,
        headers=headers,
        timeout=timeout,
        tries=tries,
        auth_check=auth_check,
        gap_write=GAP,
        gap_read=GAP,
        last_req=_last_req,
        sleep_fn=time.sleep,
        log_fn=log,
        auth_exc_cls=AuthError,
    )


def req_json(method, url, *, data=None, files=None, headers=None, timeout=60, tries=6, auth_check=True, expect_key=None):
    """JSON API wrapper over req() delegated to shared media_core."""
    return _MC.req_json_with(
        req,
        method,
        url,
        data=data,
        files=files,
        headers=headers,
        timeout=timeout,
        tries=tries,
        auth_check=auth_check,
        expect_key=expect_key,
        sleep_fn=time.sleep,
        log_fn=log,
        auth_exc_cls=AuthError,
    )


def eudic_upload(kind, filename, payload, mime):
    """UploadTingFile → {success, fileId}. kind ∈ thumb|media.
    GitHub runners sit far from eudic — measured uplink ~23 KB/s (Azure→CN),
    so a 32 kbps episode (~12 MB) needs ~8-9 min: media gets a long per-try
    socket timeout and fewer tries to fit the workflow budget."""
    big = kind != "thumb"
    if not big and payload:
        orig_len = len(payload)
        filename, payload, mime = _MC.prepare_thumb_upload(filename, payload, mime)
        if len(payload) < orig_len:
            log(f"  thumb compress: {orig_len // 1024}KB -> {len(payload) // 1024}KB")
    files = {"file": (filename, payload, mime)}
    timeout, tries = ((int(os.environ.get("TFS_MEDIA_TIMEOUT", "900")), 2)
                      if big else (180, 6))
    for i in range(tries):
        busy5 = False
        try:
            r = req("POST", f"{EUDIC}/ting/UploadTingFile?type={kind}",
                    files=files, timeout=timeout)
            j = json.loads(r.text or "{}")
            if j.get("success") and (j.get("fileId") or j.get("result")):
                return j.get("fileId") or j.get("result").split("/")[-1]
            txt = r.text or ""
            if not big and any(tok in txt for tok in _MC.THUMB_TOO_LARGE_TOKENS):
                log(f"  upload rejected (size): {txt[:100]}")
                return None
            busy5 = "处理程序" in txt or "还在处理" in txt
            log(f"  upload try{i}: {txt[:100]}")
        except AuthError:
            raise
        except Exception as e:
            log(f"  upload try{i} err: {str(e)[:70]}")
        time.sleep(45 if busy5 else min(3 + 3 * i, 18))
    return None


TFS_DESC = "The Tim Ferriss Show 深度訪談精選全集，涵蓋商業、健康、創作與人生系統。"
TFS_GROUP_DESC = "The Tim Ferriss Show 深度訪談全集分組。"


def channel_list():
    j = req_json("GET", f"{EUDIC}/ting/GetPrivateChannels", timeout=45, expect_key="channelList")
    return (j.get("channelList") or {}).get("UploadedChannels") or []


def channel_cid(pref=""):
    pref = pref or CH_PREFIX
    for c in channel_list():
        if pref in html.unescape(c["Name"]):
            return c["Id"]
    raise RuntimeError(f"channel '{pref}' not found — run: tfs.py channels ensure")


CH_SIZE = 100                  # episodes per channel


def ch_range_for(num):
    a = ((max(num, 1) - 1) // CH_SIZE) * CH_SIZE + 1
    return a, a + CH_SIZE - 1


def ch_name(a, b):
    return f"{CH_PREFIX} #{a:03d}-{b:03d}"


def ep_num(title):
    t = title or ""
    m = re.match(r"\s*#(\d+)", t)
    if m:
        return int(m.group(1))
    m = re.match(r"\s*Ep(?:isode)?\.?\s*(\d+)", t, re.I)
    if m:
        return int(m.group(1))
    m = re.search(r"#(\d+)", t)
    return int(m.group(1)) if m else 0


def tfs_channels():
    """sorted [(a, b, cid)] for all deployed TFS range channels."""
    out = []
    for c in channel_list():
        nm = html.unescape(c["Name"])
        m = re.match(rf"^{re.escape(CH_PREFIX)} #0*(\d+)-0*(\d+)$", nm)
        if m:
            out.append((int(m.group(1)), int(m.group(2)), c["Id"]))
    out.sort()
    return out


_CID_BY_NAME = {}

def cid_for(num):
    a, b = ch_range_for(num)
    pref = ch_name(a, b)
    hit = _CID_BY_NAME.get(pref)
    if hit:
        return hit
    for c in channel_list():
        if html.unescape(c["Name"]) == pref:
            _CID_BY_NAME[pref] = c["Id"]
            return c["Id"]
    raise RuntimeError(f"channel '{pref}' missing — run: tfs.py channels ensure")


_SPECIAL_ROUTE = {}   # guid → last numbered ep released before it (0 = pre-ep1)

def _build_special_routes(items):
    """Feed is oldest-first = release order; walk it once, remembering the
    last numbered episode seen before each unnumbered special."""
    last = 0
    for e in items:
        n = ep_num(e.get("title", ""))
        if n:
            last = n
        else:
            _SPECIAL_ROUTE[e["guid"]] = last

_SPECIAL_POS = {}

def _special_pos():
    """norm_title(special) → release position = last numbered episode before
    it + 0.5 (feed is release-ordered) → e.g. a teaser after #59 sorts as
    59.5: above #59, below #60 in the newest-first display."""
    if not _SPECIAL_POS:
        last = 0
        for e in rss_items():
            n = ep_num(e.get("title", ""))
            if n:
                last = n
            else:
                _SPECIAL_POS[norm_title(e.get("title", ""))] = last + 0.5
    return _SPECIAL_POS

def route_cid(e, items=None):
    """Channel router. Numbered episodes → their range channel. Unnumbered
    specials → the range channel of the last numbered episode released
    before them (date-adjacent placement); pre-ep1 specials → #001-100."""
    n = ep_num(e.get("title", ""))
    if n:
        return cid_for(n)
    g = e["guid"]
    if g not in _SPECIAL_ROUTE:
        _build_special_routes(items if items is not None else rss_items())
    return cid_for(_SPECIAL_ROUTE.get(g) or 1)


def _banned_check(name):
    """IsBannedWords returns bare bool (True=banned, False=ok) or dict {success: false}."""
    try:
        res = req_json("POST", f"{EUDIC}/ting/IsBannedWords",
                       data={"name": name, "channelId": ""}, timeout=30)
        return _MC.parse_banned_response(res)
    except AuthError:
        raise
    except Exception:
        pass
    return False


def _parse_channel_image(txt):
    head = (txt or "").split("<item>", 1)[0][:60000]
    m = re.search(r'<itunes:image[^>]*href="([^"]+)"', head) or \
        re.search(r"<image>.*?<url>([^<]+)</url>", head, re.S)
    return html.unescape(m.group(1)).strip() if m else ""


def _feed_channel_art():
    """Fetch official TFF RSS channel artwork (<itunes:image>) → compressed JPEG bytes|None."""
    try:
        img_url = _RSS_MEMO.get("channel_image") or ""
        if not img_url:
            cache = rj(art_path("rss_cache.json"), {}) or {}
            img_url = cache.get("channel_image") or ""
        if not img_url:
            with requests.get(RSS, headers=UA, timeout=60, stream=True) as r:
                chunks = []
                got = 0
                for ch in r.iter_content(chunk_size=16384):
                    if not ch:
                        continue
                    chunks.append(ch)
                    got += len(ch)
                    if got >= 65536:
                        break
                img_url = _parse_channel_image(b"".join(chunks).decode("utf-8", "ignore"))
        if not img_url:
            items = _RSS_MEMO.get("items") or []
            for e in reversed(items):
                if e.get("image"):
                    img_url = e["image"]
                    break
        if not img_url:
            return None
        ir = requests.get(img_url, headers=UA, timeout=60)
        if ir.status_code != 200 or len(ir.content) <= 5000:
            return None
        try:
            return shrink_bytes(ir.content)
        except Exception:
            return ir.content
    except Exception as ex:
        log(f"  feed art err: {str(ex)[:70]}")
        return None


def _upload_channel_cover():
    art = _feed_channel_art()
    if not art:
        return ""
    return eudic_upload("thumb", "cover.jpg", art, "image/jpeg") or ""


def ensure_channel_cover(cid, name, pre_fid=""):
    """Ensure channel has a non-default cover via UpdatePrivateChannel (channelId/id fallback)."""
    try:
        ch = next((c for c in channel_list() if c.get("Id") == cid), None)
        if not ch:
            return False
        cur = ch.get("Thumb") or ch.get("ThumbUrl") or ""
        if cur and "default.png" not in cur:
            return True
        nm0 = html.unescape(ch.get("Name") or name)
        ct0 = str(ch.get("ChannelType") or "")
        de0 = html.unescape(ch.get("Description") or TFS_DESC)

        def _try_update(fid_val):
            for key in ("channelId", "id"):
                r2 = req("POST", f"{EUDIC}/ting/UpdatePrivateChannel",
                         data={key: cid, "name": nm0, "thumb": fid_val,
                               "channelType": ct0, "description": de0},
                         timeout=60)
                after = next((c for c in channel_list() if c.get("Id") == cid), {})
                th = after.get("Thumb") or after.get("ThumbUrl") or ""
                good = (r2.status_code == 200
                        and '"success":false' not in (r2.text or "").replace(" ", "")
                        and bool(th) and "default.png" not in th)
                log(f"  channel cover[{key}]: {r2.status_code} {(r2.text or '')[:44]} "
                    f"| thumb={th[:40] or 'EMPTY'}")
                if good:
                    return True
            return False

        if pre_fid and _try_update(pre_fid):
            return True
        fid = _upload_channel_cover()
        if not fid:
            return False
        return _try_update(fid)
    except Exception as ex:
        log(f"  channel cover err: {str(ex)[:70]}")
        return False


def ensure_group_cover(gid, grp=None, pre_fid=""):
    """Ensure channel group has a non-default cover via UpdatePrivateChannel?itemtype=7."""
    try:
        if grp is None:
            gl = (req_json("POST", f"{EUDIC}/ting/GetPrivateGroups?withDefault=false",
                           data="", timeout=40, expect_key="channelList")
                  .get("channelList", {}).get("UploadedChannels") or [])
            grp = next((c for c in gl if c.get("Id") == gid), None)
        if not grp:
            return False
        cur = grp.get("Thumb") or grp.get("ThumbUrl") or ""
        if cur and "default.png" not in cur:
            return True
        nm0 = html.unescape(grp.get("Name") or TFS_GROUP)
        _ct = grp.get("ChannelType")
        ct0 = str(_ct) if _ct is not None and str(_ct) != "" else "2"
        de0 = html.unescape(grp.get("Description") or TFS_GROUP_DESC)

        def _try_update(fid_val):
            for key in ("channelId", "id"):
                r2 = req("POST", f"{EUDIC}/ting/UpdatePrivateChannel?itemtype=7",
                         data={key: gid, "name": nm0, "thumb": fid_val,
                               "channelType": ct0, "description": de0},
                         timeout=60)
                g2 = (req_json("POST", f"{EUDIC}/ting/GetPrivateGroups?withDefault=false",
                               data="", timeout=40, expect_key="channelList")
                      .get("channelList", {}).get("UploadedChannels") or [])
                after = next((c for c in g2 if c.get("Id") == gid), {})
                th = after.get("Thumb") or after.get("ThumbUrl") or ""
                good = (r2.status_code == 200
                        and '"success":false' not in (r2.text or "").replace(" ", "")
                        and bool(th) and "default.png" not in th)
                log(f"  group cover[{key}]: {r2.status_code} {(r2.text or '')[:44]} "
                    f"| thumb={th[:40] or 'EMPTY'}")
                if good:
                    return True
            return False

        if pre_fid and _try_update(pre_fid):
            return True
        fid = _upload_channel_cover()
        if not fid:
            return False
        return _try_update(fid)
    except Exception as ex:
        log(f"  group cover err: {str(ex)[:70]}")
        return False


def ensure_channels(dry=False):
    """Create every TFS range channel needed to cover the RSS ep-number span
    (IsBannedWords precheck → cover upload → CreatePrivateChannel → verify)."""
    rss = rss_items()
    nums = sorted({ep_num(e["title"]) for e in rss if e["url"] and ep_num(e["title"])})
    hi = max(nums) if nums else 0
    need = [ch_range_for(n) for n in range(1, hi + 1, CH_SIZE)]
    have = {html.unescape(c["Name"]) for c in channel_list()}
    made = []
    for a, b in need:
        nm = ch_name(a, b)
        if nm in have:
            continue
        if dry:
            print(f"[dry] would create channel {nm}")
            continue
        if _banned_check(nm):
            raise RuntimeError(f"channel name rejected by IsBannedWords: {nm}")
        fid = _upload_channel_cover()
        r = req("POST", f"{EUDIC}/ting/CreatePrivateChannel",
                data={"name": nm, "thumb": fid, "channelType": "",
                      "description": TFS_DESC}, timeout=45)
        log(f"  create {nm}: {r.status_code} {(r.text or '')[:60]}")
        create_bad = (r.status_code != 200
                      or '"success":false' in (r.text or "").replace(" ", ""))
        if create_bad and fid:
            log(f"  create {nm} with thumb rejected — fallback thumb='' + ensure_channel_cover")
            r = req("POST", f"{EUDIC}/ting/CreatePrivateChannel",
                    data={"name": nm, "thumb": "", "channelType": "",
                          "description": TFS_DESC}, timeout=45)
            log(f"  create {nm}(fallback): {r.status_code} {(r.text or '')[:60]}")
            fid = ""
        time.sleep(GAP)
        refreshed = {html.unescape(c["Name"]): c for c in channel_list()}
        if nm in refreshed:
            new_cid = refreshed[nm]["Id"]
            _CID_BY_NAME[nm] = new_cid
            have.add(nm)
            ensure_channel_cover(new_cid, nm, pre_fid=fid)
            made.append(nm)
        else:
            log(f"  create {nm}: NOT present in channel_list after create — skip")
    if not dry:
        ensure_group()
    return made


TFS_GROUP = os.environ.get("TFS_GROUP_NAME", "Tim Ferriss Show")


def ensure_group():
    """Bind every TFS channel into one channel-group. Eudic groups are
    ChannelType-2 channel entities (reverse-engineered from /Scripts/group.js:
    CreatePrivateChannel?itemtype=7 → AddChannelsToPrivateGroup{groupId,channelIds})."""
    try:
        gl = (req_json("POST", f"{EUDIC}/ting/GetPrivateGroups?withDefault=false",
                       data="", timeout=40, expect_key="channelList")
              .get("channelList", {}).get("UploadedChannels") or [])
        want_grp = html.unescape(TFS_GROUP)
        grp = next((c for c in gl if html.unescape(c.get("Name") or "") == want_grp), None)
        created_fid = ""
        if not grp:
            created_fid = _upload_channel_cover()
            r = req("POST", f"{EUDIC}/ting/CreatePrivateChannel?itemtype=7",
                    data={"name": TFS_GROUP, "thumb": created_fid, "channelType": "2",
                          "description": TFS_GROUP_DESC}, timeout=40)
            log(f"  group create: {r.status_code} {(r.text or '')[:60]}")
            create_bad = (r.status_code != 200
                          or '"success":false' in (r.text or "").replace(" ", ""))
            if create_bad and created_fid:
                log("  group create with thumb rejected — fallback thumb='' + ensure_group_cover")
                r = req("POST", f"{EUDIC}/ting/CreatePrivateChannel?itemtype=7",
                        data={"name": TFS_GROUP, "thumb": "", "channelType": "2",
                              "description": TFS_GROUP_DESC}, timeout=40)
                log(f"  group create(fallback): {r.status_code} {(r.text or '')[:60]}")
                created_fid = ""
                create_bad = (r.status_code != 200
                              or '"success":false' in (r.text or "").replace(" ", ""))
            created_gid = ""
            if not create_bad:
                try:
                    rj_c = r.json() if hasattr(r, "json") else None
                    if not isinstance(rj_c, dict):
                        rj_c = json.loads(r.text or "{}")
                    if isinstance(rj_c, dict) and rj_c.get("success") is not False:
                        created_gid = str(rj_c.get("channelId") or "").strip()
                except Exception:
                    pass
            time.sleep(GAP)
            gl = (req_json("POST", f"{EUDIC}/ting/GetPrivateGroups?withDefault=false",
                           data="", timeout=40, expect_key="channelList")
                  .get("channelList", {}).get("UploadedChannels") or [])
            grp = (
                next((c for c in gl if created_gid and c.get("Id") == created_gid), None)
                or next((c for c in gl if html.unescape(c.get("Name") or "") == want_grp), None)
            )
            if not grp and created_gid:
                grp = {
                    "Id": created_gid,
                    "Name": want_grp,
                    "ChannelType": "2",
                    "Description": TFS_GROUP_DESC,
                    "Thumb": "",
                    "TotalMediaCount": 0,
                }
            if not grp:
                log("  group create failed — skip (retry next pass)")
                return
        gid = grp["Id"]
        ensure_group_cover(gid, grp=grp, pre_fid=created_fid)
        chans = [c for c in channel_list()
                 if html.unescape(c.get("Name") or "").startswith("The Tim Ferriss Show")]
        # AddChannelsToPrivateGroup REWRITES the group's member order to match
        # the given channelIds sequence (proven 2026-11-19: a re-bind flipped
        # the group into exactly that order). channel_list() returns a dynamic
        # recently-touched-first order, so the old re-bind-every-time flow
        # scrambled the group ordering on every drain batch. Only POST when a
        # channel is genuinely missing; even then bind in display order
        # (newest range first).
        if (grp.get("TotalMediaCount") or 0) >= len(chans):
            log(f"  group bind: already bound "
                f"({grp.get('TotalMediaCount')}/{len(chans)}) — skip re-bind")
            return
        def _rng(c):
            m = re.search(r"#0*(\d+)-", c.get("Name", ""))
            return int(m.group(1)) if m else 0
        ids = [c["Id"] for c in sorted(chans, key=_rng, reverse=True)]
        r = req("POST", f"{EUDIC}/ting/AddChannelsToPrivateGroup",
                data=[("groupId", gid)] + [("channelIds", i) for i in ids], timeout=60)
        ok = '"success":true' in (r.text or "").replace(" ", "")
        if not ok:
            # idempotent refusal when already bound — verify via group count
            gl2 = (req_json("POST", f"{EUDIC}/ting/GetPrivateGroups?withDefault=false",
                            data="", timeout=40, expect_key="channelList")
                   .get("channelList", {}).get("UploadedChannels") or [])
            cnt = next((c.get("TotalMediaCount") for c in gl2 if c.get("Id") == gid), None)
            ok = cnt is not None and cnt >= len(ids)
            if ok:
                log(f"  group bind: already bound ({cnt}/{len(ids)}) — OK")
        if ok:
            log(f"  group bind {len(ids)} channels → {TFS_GROUP}: OK")
        else:
            log(f"  group bind rejected: {(r.text or '')[:80]}")
    except Exception as ex:
        log(f"  group ensure err: {str(ex)[:80]}")


def list_articles(cid):
    """title → {id} (both sort orders; the list API has a known -20 offset quirk)."""
    arts = {}
    for sb in (0, 1):
        for pg in range(24):
            r = req("GET", f"{EUDIC}/ting/GetPrivateMedias"
                           f"?sortby={sb}&page={pg}&channelId={cid}", timeout=45)
            if not r.text:
                break
            got = 0
            for x in re.split(r'<div class="dragBox">', r.text)[1:]:
                mid = re.search(r'media_id"[^>]*data="([^"]+)"', x)
                tm = re.search(r'rl-title"[^>]*title="([^"]*)"', x)
                if tm:
                    arts[html.unescape(tm.group(1))] = mid.group(1) if mid else ""
                    got += 1
            if not got:
                break
    return arts


def norm_title(s):
    s = re.sub(r"^\d{4}-\d{2}-\d{2}\s*", "", s or "")
    for a, b in [("’", "'"), ("‘", "'"), ("“", '"'), ("”", '"'), ("–", "-"), ("—", "-")]:
        s = s.replace(a, b)
    return re.sub(r"[^0-9a-z一-鿿]+", "", s.lower())


def loose_hit(nt, have_norms):
    """eudic truncates long titles & appends（i/n）→ exact OR prefix/fuzzy match."""
    if nt in have_norms:
        return True
    cands = [h for h in have_norms
             if h[:14] == nt[:14] or (len(nt) > len(h) and h and nt.startswith(h))]
    if not cands:
        return False
    for h in cands:
        r = difflib.SequenceMatcher(None, h, nt[:max(len(h), 1)]).quick_ratio()
        if r >= 0.85:
            return True
    return False


def seed_done():
    """Fresh state → mark every RSS episode that already exists in any TFS
    channel (exact or loose) as done. Returns (done, suspect)."""
    arts = {}
    chans = tfs_channels()
    t_s0 = time.time()
    sbudget = int(os.environ.get("TFS_RECONCILE_BUDGET", "900"))
    for i, (_a, _b, c) in enumerate(chans):
        if arts and time.time() - t_s0 > sbudget:
            log(f"seed: budget {sbudget}s reached at {i+1}/{len(chans)} — partial seed")
            break
        try:
            got = list_articles(c)
            arts.update(got)
            log(f"seed: scanned {ch_name(_a, _b)} ({i+1}/{len(chans)}): {len(got)} articles")
        except Exception as ex:
            log(f"seed: scan {ch_name(_a, _b)} failed ({str(ex)[:60]}) — skip channel")
    have = {norm_title(t) for t in arts}
    done = {}
    suspect = []
    for e in rss_items():
        nt = norm_title(e["title"])
        if not e["url"]:
            continue
        if nt in have or loose_hit(nt, have):
            done[e["guid"]] = {"title": e["title"], "at": time.strftime("%F %T"),
                               "how": "seed-channel"}
        else:
            suspect.append(e["title"])
    return done, suspect


def get_edit_page(cid, mid):
    r = req("GET", f"{EUDIC}/Ting/upload?channelid={cid}&mediaid={mid}&itemType=0",
            timeout=60)
    return (r.status_code, r.text) if r.status_code == 200 else (r.status_code, "")


def parse_edit_page(text):
    """Delegated to canonical shared media_core.parse_edit_page (superset keys)."""
    return _MC.parse_edit_page(text)


try:
    import eudic_slots
except Exception:
    eudic_slots = None


def post_article(cid, mid, title, lrc, desc, thumb_fid, intros="", claim_slot=False):
    """Edit-only full-field POST (no audio upload/transcode).
    Cover/metadata updates do not consume server audio-transcode slots; only
    claim a slot when explicitly requested (claim_slot=True)."""
    pat = os.environ.get("GH_PAT", "")
    sid = None
    if claim_slot and eudic_slots and pat:
        try:
            sid = eudic_slots.claim("tff", mid, pat, wait_min=6, ttl=600, log=log)
        except Exception:
            sid = None
    okp = True
    try:
        return _post_article_inner(cid, mid, title, lrc, desc, thumb_fid, intros)
    except Exception:
        okp = False
        raise
    finally:
        if sid and not okp and pat:
            try:
                eudic_slots.release("tff", sid, pat, log=log)
            except Exception:
                pass


def _post_article_inner(cid, mid, title, lrc, desc, thumb_fid, intros=""):
    """Full-field POST (the ONLY writer in this engine; lrc must be byte-identical)."""
    data = {"id": mid, "title": title, "channelId": cid,
            "thumb": thumb_fid or "", "lrc": lrc or "",
            "needProcessLrc": "false", "needKeepformat": "false",
            "reformatParagraph": "false", "splitLongSentence": "true",
            "needMachineTranslation": "false", "allowMachineTranslation": "false",
            "needAISubtitle": "false", "description": desc or "",
            "mediatype": "0", "intros": intros or "", "istiming": "false",
            "timing": "", "html": "", "insertImage": "true", "mdChapterId": ""}
    for k in range(10):
        try:
            r = req("POST", f"{EUDIC}/ting/uploadprivatemedia", data=data, timeout=90)
            if r.status_code == 200 and '"code":200' in (r.text or "").replace(" ", ""):
                return True
            busy = ("还在处理" in (r.text or "")) or ("处理程序" in (r.text or ""))
            log(f"  post try{k}: {r.status_code} {(r.text or '')[:80]}")
        except AuthError:
            raise
        except Exception as e:
            busy = False
            log(f"  post try{k} err: {str(e)[:70]}")
        # server still transcoding a freshly-created media: wait patiently —
        # fast uploads (BBR) reach the edit step before the resource is ready
        time.sleep(45 if busy else 10 + 10 * k)
    return False


# ─────────────────────────── AI subtitle + login helpers ───────────────────────────
AI_RE = re.compile(r"\[\d{2}:\d{2}:\d{2}[.,]\d{1,3}\]\[\d{2}:\d{2}:\d{2}[.,]\d{1,3}\]")
SUB_SOURCE = os.environ.get("TFS_SUB_SOURCE", "ai")   # ai | official | podscripts
AI_WAIT = int(os.environ.get("TFS_AI_WAIT", "900"))               # seconds to poll AI gen


def strip_ts(line):
    return re.sub(r"(\[[^\]]*\])+", "", line).strip()


def batch_ai_subtitle(cid, mids):
    """Queue eudic AI subtitles. Empirical (2026-11-16): freshly-created
    articles transiently return the '时长超过 60 分钟' template even when
    eligible (server transcode/queue window) — patient-retry resolves it
    (10 × 45 s, same pattern as the create-transcode window). Returns True
    only when every round failed (treated as unsupported)."""
    last = ""
    for k in range(10):
        try:
            r = req("POST", f"{EUDIC}/ting/BatchAiSubtitle",
                    data={"mediaIds": mids, "channelId": cid}, timeout=60)
            last = (r.text or "")[:400]
            # NOTE: batch responses can be per-resource: "…无法创建 AI 字幕，
            # 其余已成功创建任务" means SOME parts queued → still a win.
            if 'success":true' in last or "其余已成功" in last:
                log(f"  BatchAiSubtitle {len(mids)} → queued (round {k})")
                return False
        except Exception as ex:
            last = str(ex)[:120]
        time.sleep(45)
    log(f"  BatchAiSubtitle {len(mids)} → {last[:140]}")
    return True


def batch_highlight(cid, mids):
    r = req("POST", f"{EUDIC}/ting/BatchHighlightSubtitle",
            data={"mediaIds": mids, "channelId": cid}, timeout=60)
    log(f"  BatchHighlightSubtitle {len(mids)} → {r.status_code} {(r.text or '')[:100]}")


def official_transcript_lines(url):
    """Parse an official transcript file (RSS podcast:transcript) to plain
    sentence lines. SRT/VTT → drop cue lines; JSON → segment text; else treat
    as plain text. Returns [] when unusable."""
    try:
        r = requests.get(url, headers=UA, timeout=60)
        txt = r.text or ""
        if url.lower().endswith(".json") or txt.lstrip()[:1] in "{[":
            try:
                j = json.loads(txt)
                segs = (j.get("segments") or j.get("transcript") or
                        j.get("subtitles") or [])
                out = []
                for s in segs:
                    if isinstance(s, dict):
                        for k in ("text", "body", "content"):
                            if s.get(k):
                                out.append(str(s[k]).strip())
                                break
                    elif isinstance(s, str) and s.strip():
                        out.append(s.strip())
                return [x for x in out if x]
            except Exception:
                pass
        out = []
        for ln in txt.splitlines():
            ln = ln.strip()
            if not ln or re.match(r"^\d+$", ln) or ln.upper().startswith(("WEBVTT", "NOTE", "HEADER")):
                continue
            ln = re.sub(r"^\[[^\]]*\]", "", ln)              # [00:00:00]
            ln = re.sub(r"^\d{2}:\d{2}(:\d{2})?[.,]\d*\s*-->\s*\S+\s*$", "", ln)
            ln = re.sub(r"<[^>]+>", "", ln).strip()
            if ln and not re.match(r"^\d{2}:\d{2}", ln):
                out.append(ln)
        return out
    except Exception as e:
        log(f"  official transcript fetch err: {str(e)[:70]}")
        return []


def find_created_mids(cid, full_title, nparts=1):
    """Title-lookup with list-lag retries → list of mids in part order."""
    for attempt in range(4):
        arts = list_articles(cid)
        mids = []
        for i in range(1, nparts + 1):
            t = full_title if nparts == 1 else f"{full_title}（{i}/{nparts}）"
            hit = next((k for k in arts if norm_title(k) == norm_title(t)), None)
            if hit and arts[hit]:
                mids.append(arts[hit])
        if len(mids) == nparts:
            return mids
        time.sleep(25 * (attempt + 1))
    return mids if mids else []


def eudic_login(user, pwd):
    """Password login → raw Cookie header for my.eudic.net (the auto-refresh
    path). Verified against GetPrivateChannels before returning."""
    s = requests.Session()
    s.headers.update({**UA, "Referer": "https://dict.eudic.net/account/login"})
    lp = s.get("https://dict.eudic.net/account/login",
               params={"returnUrl": "http://my.eudic.net/Account/Login"}, timeout=45)
    if "input-username" not in lp.text:
        raise RuntimeError(f"login page unexpected: HTTP {lp.status_code}")
    r = s.post("https://dict.eudic.net/Account/Login",
               params={"returnUrl": "http://my.eudic.net/Account/Login"},
               data={"UserName": user, "Password": pwd, "returnUrl":
                     "http://my.eudic.net/Account/Login", "RememberMe": "true"},
               timeout=45, allow_redirects=True)
    ck = {}
    for c in s.cookies:
        if c.domain.endswith(("eudic.net", ".eudic.net")) and c.name not in (
                "__cf_bm", "cf_clearance", "__cf_chl"):
            ck[c.name] = c.value
    raw = "; ".join(f"{k}={v}" for k, v in sorted(ck.items()))
    if not raw or "EudicWebSession" not in raw:
        raise RuntimeError(f"login did not yield a session cookie "
                           f"(HTTP {r.status_code}; url={r.url[:80]})")
    check = requests.get(f"{EUDIC}/ting/GetPrivateChannels",
                         headers={"Cookie": raw, "X-Requested-With": "XMLHttpRequest",
                                  "Referer": f"{EUDIC}/ting/index", **UA}, timeout=45)
    if check.status_code != 200 or "UploadedChannels" not in check.text:
        raise RuntimeError(f"cookie verify failed: HTTP {check.status_code}")
    return raw


def update_cookie_secret(raw):
    """Write the refreshed cookie back into the repo secret EUDIC_COOKIE
    (needs GH_PAT with Secrets:write)."""
    pat = os.environ.get("GH_PAT", "")
    repo = (os.environ.get("GH_REPO")
            or os.environ.get("GITHUB_REPOSITORY")
            or "b921603/tf-engine")
    if not pat:
        log("  GH_PAT missing — secret not updated (cookie valid for this run only)")
        return False
    from nacl import encoding, public as _pub
    import base64 as _b64
    pk = requests.get(f"https://api.github.com/repos/{repo}/actions/secrets/public-key",
                      headers={"Authorization": f"Bearer {pat}"}, timeout=30).json()
    box = _pub.SealedBox(_pub.PublicKey(pk["key"].encode(), encoding.Base64Encoder()))
    enc = box.encrypt(raw.encode())
    r = requests.put(f"https://api.github.com/repos/{repo}/actions/secrets/EUDIC_COOKIE",
                     headers={"Authorization": f"Bearer {pat}"},
                     json={"encrypted_value": _b64.b64encode(enc).decode(),
                           "key_id": pk["key_id"]}, timeout=30)
    log(f"  secret EUDIC_COOKIE updated → {r.status_code}")
    return r.status_code in (201, 204)


def auto_relogin():
    """Cookie expired → password re-login (EUDIC_USER/EUDIC_PASS), then patch
    this run's session and the repo secret. True = continue working."""
    u, p = os.environ.get("EUDIC_USER", ""), os.environ.get("EUDIC_PASS", "")
    if not u or not p:
        return False
    log("auth failed — attempting password re-login …")
    try:
        raw = eudic_login(u, p)
        SES.headers["Cookie"] = raw
        try:
            update_cookie_secret(raw)
        except Exception as e:
            log(f"  secret update err: {str(e)[:70]}")
        ntfy("TFF GA: cookie auto-refreshed",
             "🔄 cookie 過期已由帳號密碼自動重新登入修復，同步繼續。", 3)
        return True
    except Exception as e:
        log(f"  re-login failed: {str(e)[:120]}")
        return False


# ─────────────────────────── sources ───────────────────────────
_RSS_MEMO = {"ts": 0.0, "items": None}


# ─── co-worker claims: git-as-queue (GA oldest-first ⇄ box newest-first) ───
GH_REPO = (os.environ.get("TFS_GH_REPO")
           or os.environ.get("GITHUB_REPOSITORY")
           or "b921603/tf-engine")
CLAIM_TTL = 2 * 3600          # a claim older than this is expired


def _gh_headers():
    h = {"Accept": "application/vnd.github+json"}
    if os.environ.get("GH_PAT"):
        h["Authorization"] = "Bearer " + os.environ["GH_PAT"]
    return h


def fetch_claims():
    """guid → (worker, ts) from trail/sandbox_claims.jsonl (repo HEAD)."""
    url = f"https://raw.githubusercontent.com/{GH_REPO}/main/trail/sandbox_claims.jsonl"
    try:
        r = requests.get(url, headers=_gh_headers(), timeout=30)
        if r.status_code != 200 or not r.text.strip():
            return {}
        out = {}
        for line in r.text.splitlines():
            try:
                d = json.loads(line)
                out[d["guid"]] = (d.get("worker", "?"), float(d.get("ts", 0)))
            except Exception:
                continue
        return out
    except Exception:
        return {}


def write_claim(guid, worker=None):
    """Append a claim line and commit (1 retry after rebase)."""
    worker = worker or os.environ.get("TFS_WORKER", "ga")
    api = f"https://api.github.com/repos/{GH_REPO}/contents/trail/sandbox_claims.jsonl"
    line = json.dumps({"guid": guid, "worker": worker, "ts": time.time()},
                      ensure_ascii=False) + "\n"
    for attempt in (1, 2):
        gr = requests.get(api + "?ref=main", headers=_gh_headers(), timeout=30)
        if gr.status_code == 200:
            body = base64.b64decode(gr.json().get("content", "") or "").decode("utf-8", "ignore")
            body += line
            sha = gr.json().get("sha")
        elif gr.status_code == 404:
            body, sha = line, None
        else:
            time.sleep(3); continue
        pr = requests.put(api, headers=_gh_headers(), timeout=60, json={
            "message": f"claim: {guid[:24]} by {worker}",
            "content": base64.b64encode(body.encode()).decode(),
            "sha": sha, "branch": "main"})
        if pr.status_code in (200, 201):
            return True
        time.sleep(4)
    return False


def is_claimed_elsewhere(guid, claims=None):
    claims = fetch_claims() if claims is None else claims
    if guid not in claims:
        return False
    worker, ts = claims[guid]
    return worker != os.environ.get("TFS_WORKER", "ga") and time.time() - ts < CLAIM_TTL


def rss_items():
    """[{title,guid,ts,date,url,image,duration,desc}] oldest-first (Art19 feed).
    Wrapped: in-process memo + state ETag/304 cache + stale fallback.
    Empirical (2026-11-16 run#4): the 30 MB feed double-fetched per step
    under WAF throttling stalls bootstrap 20+ min before its first log line."""
    now = time.time()
    if _RSS_MEMO["items"] and now - _RSS_MEMO["ts"] < 600:
        return _RSS_MEMO["items"]
    cache = rj(art_path("rss_cache.json"), {})
    hdr = dict(UA)
    if cache.get("etag"):
        hdr["If-None-Match"] = cache["etag"]
    if cache.get("lastmod"):
        hdr["If-Modified-Since"] = cache["lastmod"]
    try:
        r = requests.get(RSS, headers=hdr, timeout=300)
        if r.status_code == 304 and cache.get("items"):
            _RSS_MEMO.update(ts=now, items=cache["items"], channel_image=cache.get("channel_image", ""))
            log("  rss 304 — cached catalog reused")
            return cache["items"]
        txt = r.text
        items = _parse_rss(txt)
        ch_img = _parse_channel_image(txt) or cache.get("channel_image", "")
        wj(art_path("rss_cache.json"), {
            "etag": r.headers.get("ETag", ""),
            "lastmod": r.headers.get("Last-Modified", ""),
            "channel_image": ch_img,
            "ts": now, "items": items})
        _RSS_MEMO.update(ts=now, items=items, channel_image=ch_img)
        return items
    except Exception as ex:
        if cache.get("items"):
            log(f"  rss fetch err ({str(ex)[:60]}) — stale cache fallback")
            _RSS_MEMO.update(ts=now, items=cache["items"], channel_image=cache.get("channel_image", ""))
            return cache["items"]
        raise


def _parse_rss(txt):
    items = []
    for block in re.findall(r"<item>(.*?)</item>", txt, re.S):
        def g(tag, blk=block):
            m = re.search(rf"<{tag}[^>]*>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</{tag}>",
                          blk, re.S)
            return html.unescape(m.group(1)).strip() if m else ""
        title = g("title")
        if not title:
            continue
        enc = re.search(r'<enclosure[^>]*url="([^"]+)"', block)
        img = re.search(r'<itunes:image[^>]*href="([^"]+)"', block)
        dm = re.search(r"<itunes:duration>([^<]+)</itunes:duration>", block)
        dur = 0
        if dm:
            pp = dm.group(1).split(":")
            try:
                dur = int(pp[-1]) + 60 * int(pp[-2]) + (3600 * int(pp[-3]) if len(pp) > 2 else 0)
            except Exception:
                dur = 0
        pub = g("pubDate")
        try:
            import email.utils
            ts = email.utils.parsedate_to_datetime(pub).timestamp()
        except Exception:
            ts = 0
        items.append({"title": title, "guid": g("guid"), "ts": ts,
                      "date": time.strftime("%Y-%m-%d", time.gmtime(ts)) if ts else "",
                      "url": enc.group(1) if enc else "",
                      "image": img.group(1) if img else "", "duration": dur,
                      "desc": g("description")})
    items.sort(key=lambda e: e["ts"] or 0)
    return items



def ps_slugs():
    p = f"{BASE}/ps_slugs.json"
    if os.path.isfile(p):
        try:
            return json.load(open(p, encoding="utf-8"))
        except Exception:
            pass
    found, seen = [], set()
    for pg in range(1, 30):
        try:
            r = requests.get(f"{PS_BASE}?page={pg}", headers=UA, timeout=45)
        except Exception:
            continue
        if r.status_code != 200:
            break
        links = set(re.findall(
            r'href="(/podcasts/how-to-fail-with-elizabeth-day/[a-z0-9\-]+)"', r.text))
        new = [l.rsplit("/", 1)[-1] for l in links
               if l.rsplit("/", 1)[-1] not in seen]
        for x in new:
            seen.add(x)
            found.append(x)
        if not links:
            break
    json.dump(found, open(p, "w", encoding="utf-8"))
    log(f"podscripts slugs: {len(found)}")
    return found


def _base(s):
    s = unicodedata.normalize("NFKD", s or "").lower()
    for a, b in [("’", "'"), ("‘", "'"), ("“", '"'), ("”", '"'), ("–", "-"), ("—", "-")]:
        s = s.replace(a, b)
    return s


def _keys(s):
    b = _base(s)
    b2 = re.sub(r"^s\d+[, ]*ep\d+[, ]*", "", b)
    b3 = re.sub(r"^howtofail[:\- ]*", "", b2)
    return {re.sub(r"[^a-z0-9]+", "", x) for x in (b, b2, b3)} - {""}


def match_slug(title, slugs):
    idx = {}
    for s in slugs:
        for k in _keys(s):
            idx.setdefault(k, s)
    for k in _keys(title):
        if k in idx:
            return idx[k]
    cand = difflib.get_close_matches(_base(title), [_base(s) for s in slugs],
                                     n=1, cutoff=0.86)
    if cand:
        return next(s for s in slugs if _base(s) == cand[0])
    m = re.split(r"\s+[-–—:]\s+", _base(title))
    if m:
        gk = re.sub(r"[^a-z0-9]+", "", re.sub(r"^s\d+[, ]*ep\d+[, ]*", "", m[0]))
        gk = re.sub(r"^howtofail[:\- ]*", "", gk)
        if len(gk) >= 5:
            for s in slugs:
                if re.sub(r"[^a-z0-9]+", "", _base(s)).startswith(gk):
                    return s
    return ""


def transcript(title, slugs):
    """→ ([(sec, body)], slug). Bare timestamp chips filtered (11-13 site change)."""
    slug = match_slug(title, slugs)
    if not slug:
        return [], ""
    try:
        r = requests.get(f"{PS_BASE}/{slug}", headers=UA, timeout=45)
        if r.status_code == 200 and 'class="psb-ep__sentence"' in r.text:
            out = []
            for sec, body in PS_RE.findall(r.text):
                b = re.sub(r"<[^>]+>", "", body)
                b = html.unescape(b)
                b = re.sub(r"\s+", " ", b).strip()
                if b and not FINE_TS.match(b):
                    out.append((int(sec), b))
            if out:
                return out, slug
    except Exception as e:
        log(f"  transcript err {slug[:40]}: {str(e)[:60]}")
    return [], slug


def to_lrc(lines, s0, s1):
    out = []
    for t, body in lines:
        if s0 <= t < s1 + 1:
            r = t - s0
            out.append(f"[{r // 60:02d}:{r % 60:02d}.00]{body}")
    return "\n".join(out)


def full_lrc(lines):
    return "\n".join(f"[{t // 60:02d}:{t % 60:02d}.00]{b}" for t, b in lines)


# ─────────────────────────── description composer ───────────────────────────
SKIP_RE = re.compile(
    r"(brought to you by|sponsor|support of|squarespace|patreon|supportingcast|"
    r"advertis|promoted by|our sponsor|this episode is supported|discount code|"
    r"peek behind the curtain|listeners and viewers|community of subscribers|"
    r"subscribe|subscription|sign ?up|go to |link in the description|"
    r"failing with friends|on my youtube|on patreon|newsletter|episode notes|"
    r"show notes|see you there|join us|follow the link|welcome to|we will see you|"
    r"transcript|sponsor of)", re.I)
EP_KIND = re.compile(
    r"(BONUS EPISODE|MID-SEASON|LIVE|SPECIAL|TWIXMAS|F-Word|INTRO|TEASER|"
    r"TRAILER|REPLAY|ANNOUNCE)", re.I)
MARK = "【本集導讀】"


def strip_html(s):
    s = re.sub(r"<!\[CDATA\[(.*?)\]\]>", r"\1", s or "", flags=re.S)
    s = re.sub(r"<br\s*/?>", "\n", s, flags=re.I)
    s = re.sub(r"</p\s*>", "\n\n", s, flags=re.I)
    s = re.sub(r"<[^>]+>", "", s)
    s = html.unescape(s)
    s = re.sub(r"[ \t\xa0]+", " ", s)
    return re.sub(r"\n{3,}", "\n\n", s).strip()


def lrc_sentences(lrc):
    out = []
    for ln in (lrc or "").splitlines():
        ln = re.sub(r"(\[\d{2}:\d{2}:\d{2}[.,]\d{1,3}\])+", "", ln)
        ln = re.sub(r"(\[\d{1,2}:\d{2}(?:[.:]\d{1,3})?\])+", "", ln)
        ln = re.sub(r"^\d{1,2}\s*:\s*\d{2}(?:\s*:\s*\d{2})?(?:[.,]\d{1,3})?\s*", "", ln)
        if ln.strip():
            out.append(ln.strip())
    return out


def pick_opening(lrc):
    for s in lrc_sentences(lrc)[:70]:
        if SKIP_RE.search(s) or len(s) < 40:
            continue
        if re.match(r"^(hi|hello|hey|good morning|good evening|welcome)\b",
                    s.strip(), re.I) and len(s) < 70:
            continue
        return s
    return ""


def split_guest(title):
    t = re.sub(r"^\d{4}-\d{2}-\d{2}\s*", "", title or "").strip()
    t = re.sub(r"^#\d+[:.:]?\s*", "", t)
    m = re.match(r"^(.{4,60}?)\s+[–—-]\s+(.+)$", t)
    if m and len(m.group(1)) < 60:
        return m.group(1).strip(), m.group(2).strip()
    return "", t.strip()



def compose_desc(title, lrc, rss_desc):
    guest, topic = split_guest(title)
    head = "Tim Ferriss 深度訪談節目《The Tim Ferriss Show》"
    if guest:
        head += f"｜來賓：{guest}"
    if topic:
        head += f"｜主題：{topic}"
    lines = [MARK + head]
    op = pick_opening(lrc)
    if op:
        op = op.replace("’", "'").replace("“", '"').replace("”", '"')
        if len(op) > 200:
            op = op[:200].rsplit(" ", 1)[0] + "…"
        lines.append(f"\n「{op}」")
    if lrc.strip():
        lines.append("\n本集附完整逐字稿字幕，時間軸對齊原音檔——可以邊聽邊跟，"
                     "複習時直接跳段落。")
    else:
        lines.append("\n本集為官方完整節目：Tim Ferriss 與頂尖來賓拆解其方法論、"
                     "日常慣例與工具，並討論如何實際應用到生活裡。")
    body = strip_html(rss_desc)
    return "\n".join(lines) + (("\n\n" + body) if body else "")

# ─────────────────────────── audio pipeline ───────────────────────────
def ffpath():
    p = shutil_ff()
    if not p:
        p = ff_bootstrap()
    if not p:
        raise RuntimeError("ffmpeg not found and bootstrap download failed")
    return p


def ff_bootstrap():
    """Runner images may lack ffmpeg (ubuntu-26.04 dropped it) — fetch a
    static build once per run (~40 MB, seconds on runners).
    2026-11-24: johnvansickle 下載失敗（episodes ×5 ffmpeg not found）→
    加 BtbN GitHub 鏡像 fallback（runner egress 對 GitHub 最穩）。"""
    import tarfile, tempfile, urllib.request
    tgt = os.path.join(tempfile.gettempdir(), "htf_ffmpeg", "ffmpeg")
    t0 = None
    if os.path.isfile(tgt):
        return tgt
    try:
        with _FFMPEG_LOCK:                   # two workers raced the same
            if os.path.isfile(tgt):          #   download once — serialize
                return tgt                   #   + double-check after wait
            urls = [("https://johnvansickle.com/ffmpeg/releases/"
                     "ffmpeg-release-amd64-static.tar.xz", "/ffmpeg"),
                    ("https://github.com/BtbN/FFmpeg-Builds/releases/download/"
                     "latest/ffmpeg-master-latest-linux64-gpl.tar.xz",
                     "/bin/ffmpeg")]         # runner-friendly GitHub mirror
            t0 = None
            last_err = None
            d = os.path.dirname(tgt)
            os.makedirs(d, exist_ok=True)
            for url, bin_suffix in urls:
                try:
                    log(f"ffmpeg missing — fetching static build … {url.split('/')[2]}")
                    t0 = os.path.join(d, f"ff-{threading.get_ident()}.tar.xz")
                    urllib.request.urlretrieve(url, t0)
                    found = False
                    with tarfile.open(t0) as tf:
                        for m in tf.getmembers():
                            if m.name.endswith(bin_suffix):
                                with open(tgt + ".part", "wb") as f:
                                    f.write(tf.extractfile(m).read())
                                found = True
                                break
                    if not found:
                        raise RuntimeError("ffmpeg binary not found in tarball")
                    last_err = None
                    break
                except Exception as ex:
                    last_err = ex
                    log(f"  ffmpeg source failed: {str(ex)[:80]} — trying next mirror")
                    try:
                        os.remove(t0)
                    except Exception:
                        pass
            if last_err is not None:
                raise last_err
            os.chmod(tgt + ".part", 0o755)
            os.replace(tgt + ".part", tgt)   # atomic publish
            log(f"ffmpeg ready: {tgt}")
            return tgt
    except Exception as e:
        log(f"ffmpeg bootstrap failed: {e}")
        return None
    finally:
        try:
            if t0 and os.path.exists(t0):
                os.remove(t0)
        except Exception:
            pass

def shutil_ff():
    import shutil
    return shutil.which("ffmpeg")


def _audio_tmp_dir():
    """Temporary audio dir outside BASE/state so media never enters actions/cache."""
    d = os.path.join(tempfile.gettempdir(), "tfs_audio")
    os.makedirs(d, exist_ok=True)
    return d


def _cleanup_audio(key, br=None, parts=()):
    """Remove source, transcoded audio, and all segment parts after episode processing."""
    tmp = _audio_tmp_dir()
    br = br or os.environ.get("TFS_AUDIO_BITRATE", "32k")
    victims = {os.path.join(tmp, f"{key}.mp3"), os.path.join(tmp, f"{key}_{br}.mp3")}
    for pp, _, _ in (parts or ()):
        if pp:
            victims.add(pp)
    for p in victims:
        try:
            if os.path.exists(p):
                os.remove(p)
        except Exception:
            pass


def prep_audio(url, key):
    """download → mono (TFS_AUDIO_BITRATE, default 32k) → [(path, s0, dur)] (≤3600s parts)."""
    tmp = _audio_tmp_dir()
    src = os.path.join(tmp, f"{key}.mp3")
    br = os.environ.get("TFS_AUDIO_BITRATE", "32k")
    conv = os.path.join(tmp, f"{key}_{br}.mp3")
    if not (os.path.isfile(conv) and os.path.getsize(conv) > 10000):
        last = None
        for i in range(4):
            try:
                r = requests.get(url, headers=UA, timeout=600, stream=True)
                r.raise_for_status()
                with open(src, "wb") as f:
                    for ch in r.iter_content(1 << 20):
                        f.write(ch)
                if os.path.getsize(src) > 10000:
                    last = None
                    break
            except Exception as e:
                last = e
                log(f"  download retry {i}: {str(e)[:60]}")
                time.sleep(5 + 8 * i)
        if last is not None:
            log(f"  ✗ download failed: {str(last)[:80]}")
            return []
        subprocess.run([ffpath(), "-y", "-i", src, "-vn", "-ac", "1",
                        "-b:a", br, "-ar", "32000", conv],
                       capture_output=True, timeout=1800)
        try:
            os.remove(src)
        except Exception:
            pass
    import subprocess as sp
    out = sp.run([ffpath(), "-i", conv], capture_output=True, encoding="utf-8", errors="replace").stderr
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+)\.(\d+)", out)
    if not m:
        return []
    dur = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3))
    if dur <= SEG:
        return [(conv, 0, dur)]
    parts = []
    n = dur // SEG + (1 if dur % SEG else 0)
    for i in range(n):
        s0 = i * SEG
        pp = os.path.join(tmp, f"{key}_p{i+1}.mp3")
        if not os.path.isfile(pp) or os.path.getsize(pp) < 10000:
            sp.run([ffpath(), "-y", "-ss", str(s0), "-t", str(min(SEG, dur - s0)),
                    "-i", conv, "-ac", "1", "-b:a", br, "-ar", "32000", pp],
                   capture_output=True, timeout=1800)
        if os.path.isfile(pp) and os.path.getsize(pp) > 10000:
            parts.append((pp, s0, min(SEG, dur - s0)))
    return parts


# ─────────────────────────── state helpers ───────────────────────────
def rj(p, d=None):
    try:
        return json.load(open(p, encoding="utf-8"))
    except Exception:
        return d


def wj(p, o):
    with _STATE_LOCK:
        tmp = p + ".tmp"
        json.dump(o, open(tmp, "w", encoding="utf-8"), ensure_ascii=False)
        os.replace(tmp, p)


def art_path(name):
    return os.path.join(BASE, name)


def ledger_append(rec):
    with _STATE_LOCK:
        with open(art_path("sync_ledger.jsonl"), "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def audio_lost():
    """guid → reason, for episodes officially purged (no audio anywhere).
    The engine skips them WITHOUT fabricating media (HTF precedent)."""
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                     "recovered", "audio_lost.json")
    try:
        return json.load(open(p, encoding="utf-8"))
    except Exception:
        return {}


def official_map():
    """norm_title → official artwork URL (RSS + baked extras)."""
    m = {}
    try:
        for e in rss_items():
            if e["image"]:
                m[norm_title(e["title"])] = e["image"]
    except Exception as e:
        log(f"rss map err: {e}")
    try:
        ex = json.load(open(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                         "extras_art.json"), encoding="utf-8"))
        for t, v in ex.items():
            m.setdefault(norm_title(t), v["image"])
    except Exception:
        pass
    return m


# ─────────────────────────── job: auth ───────────────────────────
def job_auth():
    cid = channel_cid()
    arts = list_articles(cid)
    log(f"✓ auth OK ｜ channel {cid[:12]}… ｜ articles {len(arts)}")
    return cid


def job_login():
    """Manual/first-time password login: verifies, patches this run's session,
    and updates the repo secret EUDIC_COOKIE (needs GH_PAT)."""
    raw = eudic_login(os.environ.get("EUDIC_USER", ""),
                      os.environ.get("EUDIC_PASS", ""))
    SES.headers["Cookie"] = raw
    updated = False
    try:
        updated = update_cookie_secret(raw)
    except Exception as e:
        log(f"  secret update err: {str(e)[:80]}")
    cid = channel_cid()
    log(f"✓ login OK ｜ articles {len(list_articles(cid))} ｜ secret updated={updated}")
    ntfy("TFF GA: login OK",
         f"🔑 帳號密碼登入成功，secret {'已更新' if updated else '未更新（無 GH_PAT）'}。", 3)


def is_processing_box(box_html):
    """Delegated to canonical shared media_core.is_processing_box."""
    return _MC.is_processing_box(box_html)


# ─────────────────────────── job: sync ───────────────────────────
def raw_list(cid, with_status=False):
    """[(title, mid)] (or [(title, mid, is_processing)] when with_status=True) — dup-safe.
    空回應硬化（2026-11-24 dup 事故）：平台清單偶發空/截斷（WAF/一致性延遲）——
    空頁重試 2 次；**首頁空視為 listing 失敗（raise）而非清單結尾**，
    否則 count_channel_parts 少算 → skip=0 → 整集重傳 = 重複分片。"""
    out, seen = [], set()
    for sb in (0, 1):
        for pg in range(24):
            r = req("GET", f"{EUDIC}/ting/GetPrivateMedias"
                           f"?sortby={sb}&page={pg}&channelId={cid}", timeout=45)
            empty_tries = 0
            while not (r.text or "").strip():
                empty_tries += 1
                if pg == 0 and sb == 0 and empty_tries >= 3 and not out:
                    raise RuntimeError(f"raw_list {cid[:8]}: listing empty after retries")
                if empty_tries >= 3:
                    break
                time.sleep(6)
                r = req("GET", f"{EUDIC}/ting/GetPrivateMedias"
                               f"?sortby={sb}&page={pg}&channelId={cid}", timeout=45)
            if not (r.text or "").strip():
                break
            got = 0
            for x in re.split(r'<div class="dragBox">', r.text)[1:]:
                tm = re.search(r'rl-title"[^>]*title="([^"]*)"', x)
                mid = re.search(r'media_id"[^>]*data="([^"]+)"', x)
                if tm and mid and mid.group(1) not in seen:
                    title = html.unescape(tm.group(1))
                    if with_status:
                        out.append((title, mid.group(1), is_processing_box(x)))
                    else:
                        out.append((title, mid.group(1)))
                    seen.add(mid.group(1))
                    got += 1
            if not got:
                break
    return out


def count_channel_parts(cid, title):
    """How many parts of `title` already exist in the channel (any suffix)."""
    want = norm_title(title)
    return sum(1 for t, _m in raw_list(cid)
               if norm_title(loose_rss_title(t)) == want)


def expected_parts(e):
    d = e.get("duration") or 0
    return -(-d // SEG) if d else 0


def reconcile_done(done, items=None):
    """Mark RSS episodes done when all their parts already exist in any TFS
    channel but the guid is missing from done.json (heals state loss and
    partial crashes without dup risk)."""
    if items is None:
        items = rss_items()
    if not any(e["url"] and e["guid"] not in done for e in items):
        log("reconcile: 0 undone items — skip 9-channel scan")
        return 0
    by_c = {}
    chans = tfs_channels()
    t_r0 = time.time()
    rbudget = int(os.environ.get("TFS_RECONCILE_BUDGET", "900"))
    dup_report = {}
    for i, (_a, _b, c) in enumerate(chans):
        if by_c and time.time() - t_r0 > rbudget:
            log(f"reconcile: budget {rbudget}s reached at {i+1}/{len(chans)} — partial data")
            break
        try:
            rows = raw_list(c)
            _tc = {}
            for _t, _m in rows:
                _k = norm_title(_t)     # 全名（含（i/n）後綴）＝分片身份；loose 會把同集多分片誤判為重複
                _tc[_k] = _tc.get(_k, 0) + 1
            _dups = {t: n for t, n in _tc.items() if n > 1}
            if _dups:
                _extra = sum(n - 1 for n in _dups.values())
                dup_report[c] = {"channel": ch_name(*ch_range_for(0)) if False else c[:8],
                                 "rows": len(rows), "dup_groups": len(_dups), "extra": _extra}
                log(f"  ⚠ dup scan {c[:8]}: {len(_dups)} 重複組（多餘 {_extra} 份）")
            by_c[c] = rows
            log(f"reconcile: scanned {ch_name(_a, _b)} ({i+1}/{len(chans)}): {len(rows)} rows")
        except Exception as ex:
            log(f"reconcile: scan {ch_name(_a, _b)} failed ({str(ex)[:60]}) — skip channel")
    added, partial = 0, []
    for e in items:
        if not e["url"] or e["guid"] in done:
            continue
        if time.time() - t_r0 > rbudget + 60:
            log(f"reconcile: item budget reached — {added} healed so far, rest next run")
            break
        try:
            want = norm_title(e["title"])
            exp = expected_parts(e)
            lst = by_c.get(route_cid(e, items), [])
            have = sum(1 for t, _m in lst if norm_title(loose_rss_title(t)) == want)
        except Exception as ex:
            partial.append(f"#{ep_num(e.get('title','')) or '?'} scan-error {str(ex)[:30]}")
            continue
        if exp and have >= exp:
            done[e["guid"]] = {"title": f"{e['date']} {e['title']}".strip(),
                               "at": time.strftime("%F %T"), "how": "reconcile"}
            added += 1
        elif have:
            partial.append(f"#{ep_num(e['title'])} {have}/{exp or '?'}")
    if added or partial:
        wj(art_path("done.json"), done)
        log(f"reconcile: +{added} done ｜ partial pending resume: {partial[:8]}")
    if dup_report:
        try:
            wj(art_path("dup_report.json"),
               {"at": time.strftime("%F %T"), "channels": dup_report,
                "total_extra": sum(c["extra"] for c in dup_report.values())})
        except Exception:
            pass
        _tot = sum(c["extra"] for c in dup_report.values())
        _grp = sum(c["dup_groups"] for c in dup_report.values())
        log(f"  ⚠ dup total: {_grp} 組／多餘 {_tot} 份 — trail/dup_report.json")
        try:
            ntfy("TFF GA: 頻道重複分片掃描",
                 f"發現 {_grp} 組重複標題（多餘 {_tot} 份）——詳見 trail/dup_report.json。"
                 "已停產新重複（parts ledger＋listing 硬化）；清理待人類核准。", 3)
        except Exception:
            pass
    return added


_PARTS_LOCK = threading.Lock()


def _parts_ledger_path():
    return art_path("parts_ledger.jsonl")


def parts_ledger_load(guid):
    """[(full_title, cid)] for guid — from the crash-safe parts ledger."""
    try:
        with _PARTS_LOCK:
            if not os.path.isfile(_parts_ledger_path()):
                return []
            hits = []
            with open(_parts_ledger_path(), encoding="utf-8") as f:
                for line in f:
                    try:
                        r = json.loads(line)
                    except Exception:
                        continue
                    if r.get("guid") == guid:
                        hits.append((r.get("full"), r.get("cid")))
            return hits
    except Exception:
        return []


def parts_ledger_mark(guid, full, cid):
    """Record one created part immediately (kill-safe resume anchor)."""
    with _PARTS_LOCK:
        with open(_parts_ledger_path(), "a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": time.strftime("%F %T"), "guid": guid,
                                "full": full, "cid": cid}, ensure_ascii=False) + "\n")


def sync_one(e, done, omap, dry=False):
    """Full pipeline for one RSS episode: route → download → create →
    AI subtitle path → guard. Mutates `done`. Returns True if processed."""
    title = e["title"]
    num = ep_num(title) or 1
    try:
        cid = route_cid(e)
    except RuntimeError as ex:
        log(f"  ✗ {ex}")
        if not dry:
            ntfy("TFF GA: channel missing", f"⚠️ {ex}\n集數 {num} 本輪跳過。", 4)
        return False
    log(f"▶ [#{num} → {ch_name(*ch_range_for(num))}] {title[:70]}")
    lines, slug, official = [], "", ""
    if SUB_SOURCE == "podscripts":
        slugs = ps_slugs()      # file-cached（原寫法引用 job_sync local → NameError，pyflakes 抓出）
        lines, slug = transcript(title, slugs)
    elif e.get("transcript"):
        official = e["transcript"]
        lines = official_transcript_lines(official)
        if len(lines) < 5:                     # unusable file → AI path
            lines, official, slug = [], "", ""
        else:
            slug = "official"
    key = re.sub(r"[^A-Za-z0-9]+", "_", e["guid"])[:40] or str(int(e["ts"]))
    if e["guid"] in audio_lost():
        log("  ⊘ audio officially lost (no fabrication) — skipped, cataloged")
        ledger_append({"ts": time.strftime("%F %T"), "title": title,
                       "how": "audio-lost-skip", "guid": e["guid"]})
        done.setdefault(e["guid"], {"title": f"{e['date']} {title}".strip(),
                                    "at": time.strftime("%F %T"),
                                    "how": "audio-lost", "cid": cid})
        wj(art_path("done.json"), done)
        return False
    br = os.environ.get("TFS_AUDIO_BITRATE", "32k")
    parts = prep_audio(e["url"], key)
    if not parts:
        _cleanup_audio(key, br, parts)
        ledger_append({"ts": time.strftime("%F %T"), "title": title,
                       "how": "audio-failed"})
        ntfy("TFF GA: audio failed", f"⚠️ 音檔下載/轉檔失敗：《{title[:60]}》（#{num}）", 4)
        return False
    try:
        # official cover — immediately-then-use (fid GC ~80 s)
        thumb = ""
        img_url = e["image"] or omap.get(norm_title(title), "")
        if img_url and not dry:
            try:
                img = requests.get(img_url, headers=UA, timeout=60).content
                if img:
                    thumb = eudic_upload("thumb", f"{key}.jpg", img, "image/jpeg") or ""
                    log(f"  cover fid={thumb[:40]}")
            except Exception as ex:
                log(f"  cover err: {str(ex)[:70]}")
        flrc = full_lrc(lines)
        desc = compose_desc(title, flrc, e["desc"])
        date = e["date"]
        ok_all = True
        media_first = ""
        # crash-resume: skip parts that already exist (channel listing ∪ parts ledger)
        exp = expected_parts(e)
        have = count_channel_parts(cid, title)
        ledger_parts = parts_ledger_load(e["guid"])   # 即時落帳（timeout-kill 防護）
        if exp and ledger_parts and len(ledger_parts) >= exp and have is not None and have < exp:
            log(f"  ⧗ ledger has {len(ledger_parts)}/{exp} parts — trusting ledger over listing lag")
        have_eff = max(have or 0, len(ledger_parts or []))
        have = have_eff
        if exp and have >= exp:
            done[e["guid"]] = {"title": f"{date} {title}".strip(),
                               "at": time.strftime("%F %T"), "cid": cid,
                               "how": "already-complete"}
            wj(art_path("done.json"), done)
            log(f"  ⊚ all {have} parts already exist — marked done")
            return False
        skip = have if (exp and have) else 0
        if skip:
            log(f"  ↻ resume: skipping existing parts 1..{skip} (have {have}/{exp or '?'})")
        for i, (pf, s0, plen) in enumerate(parts):
            if i < skip:
                continue
            t = title if len(parts) == 1 else f"{title}（{i+1}/{len(parts)}）"
            full = f"{date} {t}".strip()
            if dry:
                log(f"  【dry】part {i+1}/{len(parts)} {plen}s ｜ "
                    f"lrc={len(lines)}句 ｜ desc={len(desc)}字 ｜ title={full[:60]}"
                    f" ｜ cid={cid}")
                continue
            with open(pf, "rb") as _pf:
                media_bytes = _pf.read()
            fid = eudic_upload("media", f"{key}_{i+1}.mp3",
                               media_bytes, "audio/mpeg")
            if not fid:
                ok_all = False
                ledger_append({"ts": time.strftime("%F %T"), "title": title,
                               "how": "media-upload-failed", "part": i + 1})
                ntfy("TFF GA: media upload failed",
                     f"⚠️ 分片 {i+1} 上傳失敗（WAF 節流窗？）：《{title[:50]}》——"
                     "本集不寫 done，下輪自動續傳", 4)
                return False
            media_first = media_first or fid
            lrc_part = to_lrc(lines, s0, s0 + plen)
            data = {"id": "", "title": full, "channelId": cid, "thumb": thumb,
                    "media": fid, "voice": "", "textAudioMode": "standard",
                    "podcastVoices": "", "podcastSpeakers": "", "lrc": lrc_part,
                    "needProcessLrc": "true", "needKeepformat": "false",
                    "reformatParagraph": "true", "splitLongSentence": "true",
                    "needMachineTranslation": "false",
                    "needAISubtitle": "false" if lrc_part else "true",
                    "description": desc[:3000], "mediatype": "0", "intros": "",
                    "istiming": "false", "timing": "", "html": "",
                    "insertImage": "false", "mdChapterId": ""}
            pat = os.environ.get("GH_PAT", "")
            sid = None
            if eudic_slots and pat:
                try:
                    sid = eudic_slots.claim("tff", fid, pat, wait_min=6, ttl=300, log=log)
                except Exception:
                    sid = None
            okp = False
            try:
                for k in range(6):
                    try:
                        r = req("POST", f"{EUDIC}/ting/uploadprivatemedia", data=data,
                                timeout=90)
                    except AuthError:
                        raise
                    except Exception as ex:
                        log(f"  create try{k}: net err {str(ex)[:70]}")
                        time.sleep(20 + 15 * k)
                        continue
                    if r.status_code == 200 and '"code":200' in (r.text or "").replace(" ", ""):
                        okp = True
                        try:
                            parts_ledger_mark(e["guid"], full, cid)   # 即時落帳：kill 後可續傳不重傳
                        except Exception:
                            pass
                        break
                    log(f"  create try{k}: {r.status_code} {(r.text or '')[:70]}")
                    time.sleep(60 if "处理程序" in (r.text or "") else 20 + 15 * k)
            finally:
                if sid and not okp and pat:
                    try:
                        eudic_slots.release("tff", sid, pat, log=log)
                    except Exception:
                        pass
            ok_all = ok_all and okp
            log(f"  ✔ part {i+1}/{len(parts)} create={'OK' if okp else 'FAIL'}")
    finally:
        _cleanup_audio(key, br, parts)
    if dry:
        src = ("official 字幕檔" if official else
               f"podscripts {len(lines)} 句" if lines else "平台 AI 字幕（政策）")
        log(f"  【dry】summary: {len(parts)} parts ｜ subtitle={src}")
        return False
    full_title = f"{date} {title}".strip()
    if ok_all and not lines:
        # ── AI path (2026-11-15 policy: official file > eudic AI; no
        #    third-party transcripts). Create already ran with
        #    needAISubtitle=true + empty lrc → queue AI server-side, poll,
        #    enrich desc from AI text, re-post byte-identical, highlight.
        mids = find_created_mids(cid, full_title, len(parts))
        long60, lrc_ok = False, False
        if mids:
            long60 = batch_ai_subtitle(cid, mids)
        stage = "queued"
        if long60 or not mids:
            # transient AI queue window → RETRYABLE (subsync requeues ≤4 rounds)
            stage = "queued"
            long60 = False
            if not mids:
                stage = "no-mids"
        else:
            t0 = time.time()
            infos = []
            while time.time() - t0 < AI_WAIT:
                infos = []
                for mid in mids:
                    stt, txt = get_edit_page(cid, mid)
                    infos.append(parse_edit_page(txt)
                                 if stt == 200 and txt else {})
                    time.sleep(1)
                if all(AI_RE.search((i.get("lrc") or "")) for i in infos):
                    lrc_ok = True
                    break
                time.sleep(30)
            if lrc_ok:
                stage = "highlighted"
                for mid, info in zip(mids, infos):
                    lrc = info["lrc"]
                    if MARK not in (info["desc"] or ""):
                        text = "\n".join(strip_ts(b) for b in lrc.splitlines())
                        nd = compose_desc(full_title, text, e["desc"])
                        post_article(cid, mid, info["title"] or full_title,
                                     lrc, nd, info["thumb_fid"], info["intros"])
                    batch_highlight(cid, [mid])
                    time.sleep(2)
                guard_inline(cid, title, [], "")
        done[e["guid"]] = {"title": full_title, "at": time.strftime("%F %T"),
                           "how": "ai", "ai_stage": stage, "mids": mids,
                           "cid": cid,
                           "ai_queued": bool(mids and not long60),
                           "rss_desc": (e["desc"] or "")[:500]}
        wj(art_path("done.json"), done)
        ledger_append({"ts": time.strftime("%F %T"), "title": title,
                       "how": "AI字幕" + ("＋高亮" if lrc_ok else "(排程中)"),
                       "parts": len(parts), "desc_len": len(desc)})
        sub = ("平台 AI 字幕已生成＋高亮＋導讀" if stage == "highlighted" else
               "平台 AI 字幕排程中（小時任務會自動完成導讀＋高亮）"
               if stage == "queued" else
               "⚠️ AI 字幕排程未果 → 本集暫無字幕（subsync 會接手）")
        ntfy("TFF GA: new episode",
             f"🆕 新集已同步：《{title[:64]}》\n🎙 字幕：{sub}\n"
             "🖼 封面：官方圖已套用\n"
             f"🎧 聽力 App → 頻道「{ch_name(*ch_range_for(num))}」", progress=True)
        time.sleep(3)
        return True
    if ok_all:
        done[e["guid"]] = {"title": full_title,
                           "at": time.strftime("%F %T"), "cid": cid,
                           "how": "official" if official else "transcript"}
        wj(art_path("done.json"), done)
        ledger_append({"ts": time.strftime("%F %T"), "title": title,
                       "how": "official" if official else "transcript",
                       "lrc_lines": len(lines), "desc_len": len(desc),
                       "slug": slug, "parts": len(parts)})
        # inline guard: verify + repair + register for rotation
        guard_inline(cid, title, lines, slug)
        sub = (f"官方字幕檔 {len(lines)} 句" if official else
               f"podscripts 逐字稿 {len(lines)} 句")
        ntfy("TFF GA: new episode",
             f"🆕 新集已同步並通過驗收：《{title[:64]}》\n"
             f"🎙 字幕：{sub}\n🖼 封面：官方圖已套用\n"
             f"🎧 聽力 App → 頻道「{ch_name(*ch_range_for(num))}」", progress=True)
    else:
        ledger_append({"ts": time.strftime("%F %T"), "title": title,
                       "how": "create-failed"})
        ntfy("TFF GA: create failed", f"⚠️ 建文章未完成：《{title[:60]}》"
             "（部分段落失敗）——將於下一輪由頻道清單複核", 4)
        time.sleep(3)
        return False
    time.sleep(3)
    return True


def _record_run_uploads(delta):
    """Accumulate uploaded episode count for the current workflow run_id."""
    rid = os.environ.get("GITHUB_RUN_ID", "")
    p = art_path("last_sync_meta.json")
    cur = rj(p, {}) or {}
    if cur.get("run_id") == rid and rid:
        cur["uploaded"] = int(cur.get("uploaded") or 0) + int(delta)
    else:
        cur = {"run_id": rid, "uploaded": int(delta)}
    cur["at"] = time.strftime("%F %T")
    wj(p, cur)


def job_sync(force="", dry=False, newest=False):
    items = rss_items()
    done = rj(art_path("done.json"), None)
    log(f"state: done={len(done) if done else 'MISSING → seeding'}")
    if done is None:
        done, suspect = seed_done()
        wj(art_path("done.json"), done)
        log(f"seed: {len(done)} episodes matched from channel ｜ "
            f"suspect {len(suspect)}: {suspect[:3]}")
        if suspect and os.environ.get("TFS_WORKER", "ga") == "ga":
            ntfy("TFF GA: seed suspects",
                 "首次部署種子完成；以下 RSS 集未能在頻道標題比對（請人工複核）：\n" +
                 "\n".join(t[:60] for t in suspect[:12]), prio=3)
    pending_guids = [e for e in items if e["url"] and e["guid"] not in done]
    if pending_guids and not force:
        try:
            reconcile_done(done, items)
        except Exception as ex:
            log(f"reconcile skipped: {str(ex)[:100]}")
        pending_guids = [e for e in items if e["url"] and e["guid"] not in done]
    if force:
        todo = [e for e in items if force.lower() in e["title"].lower()]
    elif not pending_guids:
        todo = []
    else:
        ct = rj(art_path("ct_cache.json"), {"ts": 0, "titles": []})
        if time.time() - ct.get("ts", 0) > 1800:
            arts = {}
            for _a, _b, c in tfs_channels():
                arts.update(list_articles(c))
            ct = {"ts": time.time(), "titles": sorted(arts)}
            wj(art_path("ct_cache.json"), ct)
        have_norms = {norm_title(t) for t in ct["titles"]}
        todo = [e for e in pending_guids
                if not loose_hit(norm_title(e["title"]), have_norms)]
    if newest:
        todo.reverse()
    log(f"RSS {len(items)} ｜ done {len(done)} ｜ todo {len(todo)}")
    uploaded = 0
    if todo:
        omap = official_map()
        for e in todo:
            try:
                if sync_one(e, done, omap, dry):
                    uploaded += 1
            except Exception as ex:
                log(f"  ✗ episode error (skip, retried next run): {str(ex)[:120]}")
                ledger_append({"ts": time.strftime("%F %T"), "title": e["title"],
                               "how": "episode-error", "err": str(ex)[:150]})
                wj(art_path("done.json"), done)
    _record_run_uploads(uploaded)
    log(f"sync done (uploaded={uploaded})")


def guard_inline(cid, title, lines, slug):
    """Verify the freshly-created article (lrc/desc/thumb) and repair; register rotation."""
    time.sleep(20)
    arts = list_articles(cid)
    hit = next((t for t in arts if norm_title(t) == norm_title(title)), None)
    if not hit:
        log("  guard: article not listed yet (list lag) — skip verify")
        return
    mid = arts[hit]
    stt, txt = get_edit_page(cid, mid)
    if stt != 200 or not txt:
        log("  guard: edit page fetch failed")
        return
    info = parse_edit_page(txt)
    fixes = []
    lrc = info["lrc"]
    body_n = len([b for b in lrc.splitlines() if re.sub(r"(\[[^\]]*\])+", "", b).strip()])
    if lines and body_n < 5:
        lrc = full_lrc(lines)
        fixes.append("lrc rebuilt")
    desc = info["desc"]
    if MARK not in desc and lines:
        desc = compose_desc(hit, lrc, "")
        fixes.append("desc rebuilt")
    thumb = info["thumb_fid"]
    rc = rj(art_path("rotate_cache.json"), {})
    if not thumb:
        e = next((e for e in rss_items() if norm_title(e["title"]) == norm_title(title)), None)
        if e and e["image"]:
            try:
                img = requests.get(e["image"], headers=UA, timeout=60).content
                fid = eudic_upload("thumb", "guard.jpg", img, "image/jpeg")
                if fid:
                    thumb = fid
                    fixes.append("cover immediate-use")
            except Exception as ex:
                log(f"  guard cover err: {str(ex)[:70]}")
    if fixes:
        okp = post_article(cid, mid, info["title"] or hit, lrc, desc, thumb,
                           info["intros"])
        log(f"  guard fixes: {fixes} ｜ post={'OK' if okp else 'FAIL'}")
    rc[hit] = {"mid": mid, "title": hit, "lrc": lrc, "desc": desc,
               "intros": info["intros"], "cid": cid,
               "image": next((e["image"] for e in rss_items()
                              if norm_title(e["title"]) == norm_title(title)), "")}
    wj(art_path("rotate_cache.json"), rc)
    log(f"  guard: registered ｜ rotate_cache={len(rc)}")


# ─────────────────────────── job: subsync ───────────────────────────
def job_subsync():
    """Hourly AI-subtitle finishing queue (2026-11-15 policy). For episodes
    created via the AI path: retry title lookup, (re)queue AI when lrc is
    still empty, and when the server-side AI lrc is ready → enrich desc from
    the AI text → re-post byte-identical → highlight → register rotation."""
    done = rj(art_path("done.json"), {})
    changed = False
    for guid, rec in list(done.items()):
        if rec.get("how") != "ai" or rec.get("ai_stage") in (
                "highlighted", "failed"):
            continue
        title = rec.get("title", "")
        cid = rec.get("cid") or cid_for(ep_num(title) or 1)
        mids = rec.get("mids") or []
        if not mids:
            mids = find_created_mids(cid, title, 1)
            if mids:
                rec["mids"] = mids
                changed = True
            else:
                continue
        ready, waitq = [], []
        for mid in mids:
            stt, txt = get_edit_page(cid, mid)
            info = parse_edit_page(txt) if stt == 200 and txt else {}
            lrc = info.get("lrc", "")
            (ready if AI_RE.search(lrc) else waitq).append((mid, info, lrc))
            time.sleep(1)
        if waitq and any(not lrc.strip() for _m, _i, lrc in waitq):
            if not rec.get("ai_queued"):
                if batch_ai_subtitle(cid, [m for m, _i, lrc in waitq
                                           if not lrc.strip()]):
                    rec["ai_stage"] = "unsupported"
                    changed = True
                    continue
                rec["ai_queued"] = True
                changed = True
            rec["ai_tries"] = rec.get("ai_tries", 0) + 1
            if rec["ai_tries"] >= 4:
                rec["ai_stage"] = "failed"
                changed = True
                ntfy("TFF GA: AI subtitle failed",
                     f"⚠️ AI 字幕 4 輪未就緒（可能超長或不支援）：《{title[:60]}》\n"
                     "本集無字幕（誠實標注）；如需字幕請回覆訊息指定處理方式。", 3)
        for mid, info, lrc in ready:
            if mid in (rec.get("hl_mids") or []):
                continue
            if MARK not in (info["desc"] or ""):
                text = "\n".join(strip_ts(b) for b in lrc.splitlines())
                nd = compose_desc(title, text, rec.get("rss_desc", ""))
                post_article(cid, mid, info["title"] or title,
                             lrc, nd, info["thumb_fid"], info["intros"])
            batch_highlight(cid, [mid])
            rec.setdefault("hl_mids", []).append(mid)
            changed = True
        if len(rec.get("hl_mids") or []) == len(mids):
            rec["ai_stage"] = "highlighted"
            changed = True
            guard_inline(cid, title, [], "")
            ntfy("TFF GA: AI subtitle done",
                 f"✅ AI 字幕＋高亮＋導讀完成：《{title[:60]}》", 3, progress=True)
    if changed:
        wj(art_path("done.json"), done)
    log("subsync pass done")


# ─────────────────────────── job: bootstrap ───────────────────────────
def _episode_worker(e, done, omap, dry):
    """Thread body for the ordered-parallel drain. Returns (completed, err).
    `completed` = guid landed in done.json (any failure path leaves it out)."""
    try:
        sync_one(e, done, omap, dry)
        return (e["guid"] in done, "")
    except AuthError:
        try:
            with _STATE_LOCK:
                auto_relogin()
            sync_one(e, done, omap, dry)
            return (e["guid"] in done, "")
        except Exception as ex:
            return (False, str(ex)[:150])
    except Exception as ex:
        return (False, str(ex)[:150])


def fix_hidden(cids):
    """Self-heal articles the platform flagged 未显示 (invisible in the app;
    empirically 6/770 hit 2026-11-19, no title/topic pattern). A
    byte-identical re-post resets the display flag (verified). Walks
    sortby=0 pages only; rare event — heavy work only when hits exist."""
    for cid in cids:
        try:
            hits = []
            for pg in range(24):
                r = req("GET", f"{EUDIC}/ting/GetPrivateMedias"
                               f"?sortby=0&page={pg}&channelId={cid}", timeout=45)
                if not r.text:
                    break
                got = 0
                for x in re.split(r'<div class="dragBox">', r.text)[1:]:
                    tm = re.search(r'rl-title"[^>]*title="([^"]*)"', x)
                    mid = re.search(r'media_id"[^>]*data="([^"]+)"', x)
                    if tm and mid:
                        got += 1
                        if "hideState" in x:
                            hits.append((html.unescape(tm.group(1)), mid.group(1)))
                if not got:
                    break
            for t, mid in hits:
                log(f"  ⚑ hidden article: {t[:56]} — re-posting to restore")
                try:
                    _st, txt = get_edit_page(cid, mid)
                    info = parse_edit_page(txt)
                    if post_article(cid, mid, info["title"], info["lrc"],
                                    info["desc"], info.get("thumb_fid", "")):
                        log(f"  ⚑ restored: {t[:56]}")
                        ntfy("TFF GA: hidden restored",
                             f"⚑ 平台隱藏文章已自癒：《{t[:56]}》", 3)
                    else:
                        log(f"  ⚑ restore FAILED: {t[:56]}")
                        ntfy("TFF GA: hidden restore failed",
                             f"⚠️ 平台隱藏文章重貼失敗：《{t[:56]}》\n需人工檢查", 4)
                except Exception as ex:
                    log(f"  ⚑ restore err {t[:40]}: {str(ex)[:60]}")
        except Exception as ex:
            log(f"  fix_hidden err ({cid[:8]}): {str(ex)[:60]}")


def enforce_group_order():
    """Re-assert the group's member-channel order (newest range first).
    Group ordering is stored server-side and several paths rewrite it
    (e.g. AddChannelsToPrivateGroup re-binds); verify against the desired
    descending order and POST only on diff. Runs at the end of every sync
    pass, after enforce_channel_order + fix_hidden (a re-post may touch a
    member channel's dynamic listing order)."""
    try:
        gl = (req_json("POST", f"{EUDIC}/ting/GetPrivateGroups?withDefault=false",
                       data="", timeout=40, expect_key="channelList")
              .get("channelList", {}).get("UploadedChannels") or [])
        want_grp = html.unescape(TFS_GROUP)
        grp = next((c for c in gl if html.unescape(c.get("Name") or "") == want_grp), None)
        if not grp:
            log("  group order: group not found — skip")
            return
        gid = grp["Id"]
        got = []
        for pg in range(3):
            r = req("GET", f"{EUDIC}/ting/GetPrivateChannelInfos"
                           f"?page={pg}&groupId={gid}", timeout=40)
            xs = re.split(r'<div class="dragBox"', r.text or "")[1:]
            if not xs:
                break
            for x in xs:
                mm = re.search(r'media_id"[^>]*data="([^"]+)"', x)
                if mm:
                    got.append(mm.group(1))
            if len(xs) < 20:
                break
        if not got:
            log("  group order: no members readable — skip")
            return
        want_all = [cid for _a, _b, cid in sorted(tfs_channels(), reverse=True)]
        got_set = set(got)
        # known channels in descending range order; anything unknown (e.g. a
        # freshly bound channel not yet in the RSS span) keeps its place at
        # the tail in current relative order
        want = ([c for c in want_all if c in got_set]
                + [c for c in got if c not in got_set])
        if got == want:
            log(f"  group order ok ({len(got)} members, newest first)")
            return
        url = f"{EUDIC}/ting/OrderUserGroupChannels"
        def _ok(rr):
            return rr.status_code == 200 and '"success":true' in (rr.text or "").replace(" ", "")
        r = req("POST", url,
                data=[("groupId", gid)] + [("channelIds[]", c) for c in want],
                timeout=60)
        ok = _ok(r)
        if not ok:
            r = req("POST", url,
                    data=[("groupId", gid)] + [("channelIds", c) for c in want],
                    timeout=60)
            ok = _ok(r)
        if not ok:
            r = req("POST", url,
                    data=json.dumps({"groupId": gid, "channelIds": want}),
                    headers={"Content-Type": "application/json"},
                    timeout=60)
            ok = _ok(r)
        log(f"  ⇕ group order fix ({len(want)} channels): "
            f"{'OK' if ok else (r.text or '')[:60]}")
        if ok:
            ntfy("TFF GA: group order fixed",
                 f"⇕ 分組頻道序被平台路徑重寫，已自動修復為降序（{len(want)} 頻道）", 3)
        time.sleep(GAP)
    except Exception as ex:
        log(f"  group order err: {str(ex)[:80]}")


def enforce_channel_order(cids):
    """Post-drain display-order correction: parallel landings can interleave
    during busy windows — re-sort each channel by (episode, part) so the
    visible episode order always stays strict."""
    for cid in cids:
        try:
            rows = raw_list(cid)
            if not rows:
                continue
            def _key(item):
                # display order: newest episode on top (eudic-native),
                # parts in listening order within an episode; unnumbered
                # specials slot by release date (last numbered neighbour +0.5)
                t, _m = item
                n = ep_num(loose_rss_title(t))
                if not n:
                    n = _special_pos().get(norm_title(loose_rss_title(t)), 10 ** 9)
                pm = re.search(r"（(\d+)/(\d+)）", t)
                return (-n, int(pm.group(1)) if pm else 0)
            want = [m for _t, m in sorted(rows, key=_key)]
            have = [m for _t, m in rows]
            if want == have:
                continue
            r = req("POST", f"{EUDIC}/ting/OrderPriveteMedia",
                    data=[("channelId", cid)] + [("mediaIds", m) for m in want],
                    timeout=60)
            ok = '"success":true' in (r.text or "").replace(" ", "")
            log(f"  ↕ order fix {cid[:8]}…: {len(want)} 篇 → "
                f"{'OK' if ok else (r.text or '')[:60]}")
            time.sleep(GAP)
        except Exception as ex:
            log(f"  order fix err {cid[:8]}: {str(ex)[:80]}")


def job_bootstrap(limit=0, dry=False, reverse=False):
    """Drain the backlog oldest-first: full create pipeline for every RSS
    episode not yet in done.json. rotate_cache self-fills via guard_inline
    registrations inside sync_one (no separate edit-page pass needed)."""
    batch = limit or int(os.environ.get("TFS_BOOTSTRAP_BATCH", "15"))
    made = ensure_channels(dry)
    if made:
        log(f"channels ensured: +{len(made)} ({', '.join(made[:3])}…)" if len(made) > 3
            else f"channels ensured: +{len(made)}")
    items = rss_items()
    t0 = time.time()  # budget clock starts at job entry (pre-drain counts)
    done = rj(art_path("done.json"), None)
    log(f"state: done={len(done) if done else 'MISSING → seeding'}")
    if done is None:
        done, suspect = seed_done()
        wj(art_path("done.json"), done)
        log(f"seed: {len(done)} episodes matched from channels ｜ suspect {len(suspect)}")
    undone = [e for e in items if e["url"] and e["guid"] not in done]
    if not undone:
        log(f"bootstrap: 0 undone (done={len(done)}) — skip")
        _record_run_uploads(0)
        return
    omap = official_map()
    if os.environ.get("TFS_WORKER", "ga") == "box":
        # box fast-path: reconcile's 9-channel scan is GA's job; reverse-drain
        # sits hundreds of episodes away from GA's frontier (zero collision).
        log("box fast-path: reconcile deferred to GA")
    else:
        try:
            reconcile_done(done, items)
        except Exception as ex:
            log(f"reconcile skipped: {str(ex)[:100]}")
    undone = [e for e in items if e["url"] and e["guid"] not in done]
    if not undone:
        log(f"bootstrap: 0 undone after reconcile (done={len(done)}) — skip")
        _record_run_uploads(0)
        return
    done_before = len(done)
    if reverse:
        undone = list(reversed(undone))       # box drains from the newest side
    todo = undone[:batch]
    claims = fetch_claims()
    if claims:
        todo = [e for e in todo if not is_claimed_elsewhere(e["guid"], claims)]
        log(f"  claims honored: {len(claims)} active")
    log(f"bootstrap: {len(todo)} to build ({'newest-first' if reverse else 'oldest-first'}, "
        f"done {len(done)})")
    try:
        _build_special_routes(items)   # date-route unnumbered specials once
    except Exception:
        pass
    if todo and not dry:
        try:
            ffpath()    # warm-up in main thread — workers never race the download
        except Exception as ex:
            log(f"ffmpeg warm-up failed (workers will retry): {str(ex)[:60]}")
    K_MAX = max(1, int(os.environ.get("TFS_GOV_MAX", "3")))
    K = max(1, min(K_MAX, int(os.environ.get("TFS_PARALLEL", "1"))))
    if K == 1:
        for i, e in enumerate(todo):
            if is_claimed_elsewhere(e["guid"]):
                log(f"  ⚭ {e['title'][:40]} claimed by co-worker — skip")
                continue
            if not dry:
                write_claim(e["guid"])
            try:
                sync_one(e, done, omap, dry)
            except Exception as ex:
                log(f"  ✗ episode error (skip, retried next run): {str(ex)[:120]}")
                ledger_append({"ts": time.strftime("%F %T"), "title": e["title"],
                               "how": "episode-error", "err": str(ex)[:150]})
                wj(art_path("done.json"), done)
            if time.time() - t0 > 4.9 * 3600:      # runner headroom
                log(f"bootstrap time budget reached at {i+1}/{len(todo)}")
                break
        _record_run_uploads(max(0, len(done) - done_before))
        log(f"bootstrap pass done: done total {len(done)}")
    else:
        # ── ordered-parallel drain: episodes dispatched strictly in drain
        #    order; K workers build concurrently (AIMD governor); failed
        #    episodes re-run in a serial in-order retry lane — never skipped.
        cids = set()
        for e in todo:
            try:
                cids.add(route_cid(e))
            except Exception:
                pass
        cids = sorted(cids)
        failed, inflight, streak = [], {}, 0
        idx = 0
        pool = ThreadPoolExecutor(max_workers=K_MAX)
        try:
            while idx < len(todo) or inflight:
                while (idx < len(todo) and len(inflight) < K
                       and time.time() - t0 <= 4.9 * 3600):
                    e = todo[idx]; idx += 1
                    if is_claimed_elsewhere(e["guid"]):
                        log(f"  ⚭ {e['title'][:40]} claimed by co-worker — skip")
                        continue
                    if not dry:
                        write_claim(e["guid"])
                    inflight[pool.submit(_episode_worker, e, done, omap, dry)] = e
                if not inflight:
                    break
                fin, _nd = wait(list(inflight), timeout=8,
                                return_when=FIRST_COMPLETED)
                for f in fin:
                    e = inflight.pop(f)
                    try:
                        okc, err = f.result()
                    except BaseException as ex:   # SystemExit from a worker
                        okc, err = False, str(ex)[:150]  #   must not escape
                    if okc:
                        streak += 1
                        if streak >= 3 and K < K_MAX:
                            K += 1; streak = 0
                            log(f"  ⚙ governor: 3 clean → parallelism {K}")
                    else:
                        streak = 0
                        if K > 1:
                            K -= 1
                            log(f"  ⚙ governor: failure → parallelism {K}")
                        failed.append((e, err))
            pool.shutdown(wait=True)
        except Exception as ex:
            log(f"  ⚠ parallel drain error → serial fallback: {str(ex)[:110]}")
            try:
                pool.shutdown(wait=False, cancel_futures=True)
            except Exception:
                pass
            for e in todo[idx:] + list(inflight.values()):
                try:
                    sync_one(e, done, omap, dry)
                except Exception as ex2:
                    ledger_append({"ts": time.strftime("%F %T"), "title": e["title"],
                                   "how": "episode-error", "err": str(ex2)[:150]})
        if failed and not dry:
            log(f"  ↻ retry lane: {len(failed)} episode(s) re-attempted in strict order")
            for e, err in failed:
                if e["guid"] in done:
                    continue
                if time.time() - t0 > 4.9 * 3600:
                    ledger_append({"ts": time.strftime("%F %T"), "title": e["title"],
                                   "how": "pending-retry", "err": err[:150]})
                    continue
                log(f"  ↻ retry #{ep_num(e['title'])} {e['title'][:50]}")
                try:
                    sync_one(e, done, omap, dry)
                except Exception as ex:
                    ledger_append({"ts": time.strftime("%F %T"), "title": e["title"],
                                   "how": "pending-retry", "err": str(ex)[:150]})
            wj(art_path("done.json"), done)
            still = [e["title"][:44] for e, _err in failed if e["guid"] not in done]
            if still:
                log(f"  ↻ residual {len(still)}（下一輪最前重試，順序不變）: {still[:5]}")
        if not dry and cids:
            enforce_channel_order(cids)
        _record_run_uploads(max(0, len(done) - done_before))
        log(f"bootstrap pass done: done total {len(done)}")


def loose_rss_title(ch_title):
    """Channel article title ('2014-04-18 Ep X（1/2）') → RSS-ish title for
    artwork lookup (strip date prefix + part suffix)."""
    t = re.sub(r"^\d{4}-\d{2}-\d{2}\s*", "", ch_title or "")
    t = re.sub(r"（\d+/\d+）\s*$", "", t)
    return t


def rss_image_for(ch_title, omap):
    return omap.get(norm_title(loose_rss_title(ch_title)), "")


def rotate_cache_backfill(limit=0):
    """Build rotate_cache for articles that already exist across all TFS
    channels (edit-page scan). This is the ROTATE self-heal path — distinct
    from job_bootstrap (which uploads the episode backlog)."""
    arts = {}
    for _a, _b, c in tfs_channels():
        for t, mid in list_articles(c).items():
            arts[t] = (c, mid)
    rc = rj(art_path("rotate_cache.json"), {})
    omap = official_map()
    live_mid = {t: m for t, (c, m) in arts.items()}
    todo = [t for t in sorted(arts)
            if t not in rc or rc[t].get("mid") != live_mid.get(t)
            or not rc[t].get("lrc")]
    if limit:
        todo = todo[:limit]
    log(f"rotate backfill: {len(todo)} to fetch (have {len(rc)})")
    for i, t in enumerate(todo):
        c, mid = arts[t]
        old_rec = rc.get(t) or {}
        stale = (old_rec.get("mid") != mid or not old_rec.get("lrc"))
        if not stale:
            rc[t]["mid"] = mid              # keep fresh pointer anyway
            continue
        stt, txt = get_edit_page(c, mid)
        if stt != 200 or not txt or len(txt) < 3000:
            log(f"  [{i+1}] ✗ {t[:44]}")
            continue
        info = parse_edit_page(txt)
        rc[t] = {"mid": mid, "cid": c, "title": t, "lrc": info["lrc"],
                 "desc": info["desc"], "intros": info["intros"],
                 "image": old_rec.get("image") or rss_image_for(t, omap)}
        if (i + 1) % 25 == 0:
            wj(art_path("rotate_cache.json"), rc)
            log(f"  [{i+1}/{len(todo)}] cached")
        time.sleep(0.3)
    wj(art_path("rotate_cache.json"), rc)
    log(f"rotate backfill done: {len(rc)} entries")


# ─────────────────────────── job: rotate ───────────────────────────
def shrink_bytes(b, maxside=1280, q=88):
    from PIL import Image
    im = Image.open(io.BytesIO(b))
    im = im.convert("RGB") if im.mode != "RGB" else im
    if max(im.size) > maxside:
        im.thumbnail((maxside, maxside), Image.LANCZOS)
    out = io.BytesIO()
    im.save(out, "JPEG", quality=q, optimize=True)
    return out.getvalue()


def img_key(u):
    m = re.search(r"/image/([A-Za-z0-9_\-]+)\.(?:jpg|jpeg|png)", u or "")
    return m.group(1) if m else ""


def job_rotate(shard="0/1", budget=None):
    budget = budget or ROT_BUDGET
    n, m = (int(x) for x in shard.split("/"))
    rc = rj(art_path("rotate_cache.json"), {})
    # incremental self-bootstrap: fill ≤40 missing entries per run (~150s on
    # runners), so a fresh deployment completes its cache within ~8-11 hourly
    # runs. Shard 0 only — both shards share the cache file, fetching in
    # parallel would duplicate work and race the cache save.
    if os.environ.get("TFS_ROT_BOOTSTRAP", "1") == "1" and n == 0:
        try:
            arts = {}
            for _a, _b, c in tfs_channels():
                arts.update(list_articles(c))
            miss = [t for t in sorted(arts) if t not in rc]
            if miss:
                lim = int(os.environ.get("TFS_ROT_BOOTSTRAP_LIMIT", "40"))
                log(f"rotate cache missing {len(miss)} — incremental backfill ≤{lim}")
                rotate_cache_backfill(limit=min(lim, len(miss)))
                rc = rj(art_path("rotate_cache.json"), {})
        except Exception as e:
            log(f"incremental bootstrap skipped: {e}")
    stp = os.path.join(ROTDIR, f"rotate_state_{n}.json")
    st = rj(stp, {})
    titles = [t for t in sorted(rc.keys())[n::m] if rc[t].get("mid")]
    # LRU: least-recently-POSTed first — maximum coverage when over budget
    titles.sort(key=lambda t: ((st.get(t) or {}).get("ts") or 0, t))
    log(f"rotate shard {n}/{m}: {len(titles)} titles ｜ budget {budget}s")
    t0 = time.time()
    done = 0
    fid_by_key = {}
    dl_cache = os.path.join(BASE, "imgcache")
    os.makedirs(dl_cache, exist_ok=True)
    for t in titles:
        if time.time() - t0 > budget:
            log(f"budget reached — {done} re-POSTed")
            break
        rec = rc[t]
        k = img_key(rec.get("image", ""))
        now = time.time()
        hit = fid_by_key.get(k)
        fid = hit if hit and now - hit[1] < 72 else None
        try:
            if fid is None:
                p = os.path.join(dl_cache, f"{k or 'x'}.jpg")
                img = open(p, "rb").read() if os.path.isfile(p) else None
                if img is None and rec.get("image"):
                    r = requests.get(rec["image"], headers=UA, timeout=60)
                    img = r.content if r.status_code == 200 else None
                    if img:
                        open(p, "wb").write(img)
                if not img:
                    st[t] = {"ts": time.time(), "err": "img"}
                    continue
                payload = shrink_bytes(img)
                fid = eudic_upload("thumb", "rot.jpg", payload, "image/jpeg")
                if not fid:
                    st[t] = {"ts": time.time(), "err": "upload"}
                    continue
                fid_by_key[k] = (fid, time.time())
            cid_r = rec.get("cid") or cid_for(ep_num(rec.get("title") or t) or 1)
            okp = post_article(cid_r, rec["mid"], rec.get("title") or t,
                               rec.get("lrc", ""), rec.get("desc", ""),
                               fid[0] if isinstance(fid, tuple) else fid,
                               rec.get("intros", ""))
            st[t] = {"ts": time.time(), "code": 200 if okp else 0}
            done += 1 if okp else 0
            if not okp:
                log(f"  ✗ post {t[:44]}")
        except AuthError:
            ntfy("TFF GA: cookie expired",
                 "⚠️ EUDIC_COOKIE 已失效——輪換/同步暫停。\n"
                 "修復：登入 my.eudic.net → DevTools 複製 Cookie header → "
                 "提供給 agent 更新 repo secret。", 5)
            wj(stp, st)
            raise
        except Exception as e:
            st[t] = {"ts": time.time(), "err": str(e)[:40]}
            log(f"  err {t[:40]}: {str(e)[:60]}")
        wj(stp, st)
        time.sleep(GAP)
    wj(stp, st)
    log(f"rotate shard {n}/{m} done: {done} re-POSTed in {time.time()-t0:.0f}s")


# ─────────────────────────── job: keepalive ───────────────────────────
def job_keepalive():
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    tok = os.environ.get("GITHUB_TOKEN", "")
    lines = []
    if repo and tok:
        try:
            for wf in ("sync.yml",):
                r = requests.get(
                    f"https://api.github.com/repos/{repo}/actions/workflows/{wf}/runs"
                    f"?status=success&per_page=1",
                    headers={"Authorization": f"Bearer {tok}",
                             "Accept": "application/vnd.github+json"}, timeout=30)
                runs = r.json().get("workflow_runs", [])
                if runs:
                    lines.append(f"{wf}: last OK {runs[0]['created_at']}")
        except Exception as e:
            lines.append(f"gh api err: {str(e)[:50]}")
    body = (f"💓 keepalive {time.strftime('%F %T')} UTC\n"
            f"engine=GitHub Actions（半永久，非沙盒）｜repo=tf-engine\n" + "\n".join(lines) +
            "\n（靜音訊號：沒收到＝引擎停了 → 回對話找 agent）")
    ntfy("TFF GA: keepalive", body, prio=1)
    log("keepalive sent")


# ─────────────────────────── job: audit ───────────────────────────
def _scan_channel_live(cid, max_pages=50):
    """Paginate sortby=0 across the whole channel → [(title, mid, no_cover)]."""
    out, seen = [], set()
    for pg in range(max_pages):
        r = req("GET", f"{EUDIC}/ting/GetPrivateMedias"
                       f"?sortby=0&page={pg}&channelId={cid}", timeout=45)
        boxes = re.split(r'<div class="dragBox">', r.text or "")[1:]
        if not boxes:
            break
        for x in boxes:
            tm = re.search(r'rl-title"[^>]*title="([^"]*)"', x)
            mid = re.search(r'media_id"[^>]*data="([^"]+)"', x)
            if not (tm and mid) or mid.group(1) in seen:
                continue
            seen.add(mid.group(1))
            z = re.search(r'class="img-zlg"[^>]*src="([^"]*)"', x)
            nocov = bool(z and ("media_default.png" in z.group(1) or "default.png" in z.group(1))) \
                or ("no-cover" in x)
            out.append((html.unescape(tm.group(1)), mid.group(1), nocov))
        time.sleep(0.3)
    return out


def _resolve_audit_shard(shard_index=None, shard_total=None):
    """Resolve (shard_index, shard_total) from explicit args or AUDIT_SHARD_* env."""
    if shard_index is None:
        raw_i = os.environ.get("AUDIT_SHARD_INDEX", "").strip()
        shard_index = int(raw_i) if raw_i else 0
    else:
        shard_index = int(shard_index)
    if shard_total is None:
        raw_t = os.environ.get("AUDIT_SHARD_TOTAL", "").strip()
        shard_total = int(raw_t) if raw_t else 1
    else:
        shard_total = int(shard_total)
    if shard_total < 1:
        raise ValueError(f"shard_total must be >= 1, got {shard_total}")
    if not (0 <= shard_index < shard_total):
        raise ValueError(f"shard_index {shard_index} out of range [0, {shard_total})")
    return shard_index, shard_total


def _shard_channels(chans, shard_index=0, shard_total=1):
    """Deterministic disjoint partition of sorted channels across shard_total shards."""
    shard_index, shard_total = _resolve_audit_shard(shard_index, shard_total)
    if shard_total == 1:
        return list(chans)
    return [c for i, c in enumerate(chans) if i % shard_total == shard_index]


def _format_audit_item(cat, item):
    """Render one non-PII anomaly row for structured stdout logging."""
    if not isinstance(item, dict):
        return f"  - {item}"
    ch = item.get("channel") or "?"
    mid = (item.get("mid") or "")[:8] or "--------"
    title = item.get("title") or ""
    extra = ""
    if cat == "lrc_drift":
        extra = f" | want={item.get('want')} got={item.get('got')}"
    elif cat == "visible_ts":
        extra = f" | lines={item.get('lines')}"
    elif cat == "missing" and item.get("status") is not None:
        extra = f" | http={item.get('status')}"
    return f"  - [{ch}] {mid} | {title}{extra}"


def _log_audit_report(n, bad, prefix="audit"):
    """Emit structured category summary + non-PII anomaly breakdown to stdout."""
    summary = n.get("summary") or {}
    counts = summary.get("counts") or {
        k: len(n.get(k) or [])
        for k in ("missing", "no_cover", "lrc_drift", "visible_ts", "no_desc")
    }
    log(
        f"{prefix} summary: checked={n['checked']}/{n['total_live']} "
        f"truncated={bool(summary.get('truncated'))} bad={bad} "
        f"(missing={counts['missing']}, no_cover={counts['no_cover']}, "
        f"lrc_drift={counts['lrc_drift']}, visible_ts={counts['visible_ts']}, "
        f"no_desc={counts['no_desc']})"
    )
    log(f"{prefix} summary_json: {json.dumps(summary, ensure_ascii=False)}")
    if not bad:
        log(f"{prefix} detail: clean (0 anomalies)")
        return
    for cat in ("missing", "no_cover", "lrc_drift", "visible_ts", "no_desc"):
        rows = n.get(cat) or []
        if not rows:
            continue
        log(f"{prefix} detail [{cat}] ({len(rows)}):")
        for item in rows:
            log(_format_audit_item(cat, item))


def job_audit(limit=0, shard_index=None, shard_total=None, budget=None):
    """Live full-channel fidelity audit across TFS channels (supports deterministic sharding)."""
    t0 = time.time()
    s_idx, s_tot = _resolve_audit_shard(shard_index, shard_total)
    budget = int(budget) if budget else int(os.environ.get("AUDIT_BUDGET", "").strip() or "3200")
    tag = f"audit[{s_idx}/{s_tot}]" if s_tot > 1 else "audit"
    rc = rj(art_path("rotate_cache.json"), {}) or {}
    all_chans = tfs_channels()
    my_chans = _shard_channels(all_chans, s_idx, s_tot)
    n = {
        "shard": {"index": s_idx, "total": s_tot},
        "checked": 0,
        "total_live": 0,
        "channels": {},
        "lrc_drift": [],
        "visible_ts": [],
        "no_desc": [],
        "no_cover": [],
        "missing": [],
    }
    live_rows = []
    for a_, b_, c in my_chans:
        label = ch_name(a_, b_)
        rows = _scan_channel_live(c)
        n["channels"][label] = len(rows)
        for title, mid, nocov in rows:
            if nocov:
                n["no_cover"].append({"channel": label, "mid": mid[:8], "title": title})
            live_rows.append((label, c, title, mid))
    n["total_live"] = len(live_rows)
    log(
        f"{tag} live scan: {len(n['channels'])}/{len(all_chans)} channels "
        f"{list(n['channels'].keys())}, total={n['total_live']}, no_cover={len(n['no_cover'])}"
    )

    truncated = False
    for i, (label, cid, title, mid) in enumerate(live_rows):
        if limit and i >= limit:
            truncated = i < len(live_rows)
            break
        if time.time() - t0 > budget:
            truncated = True
            log(f"{tag} budget reached at {n['checked']}/{n['total_live']}")
            break
        stt, txt = get_edit_page(cid, mid)
        if stt != 200 or not txt or len(txt) < 3000:
            n["missing"].append({"channel": label, "mid": mid[:8], "title": title, "status": stt})
            continue
        info = parse_edit_page(txt)
        n["checked"] += 1
        rec = rc.get(title) or {}
        want = len(lrc_sentences(rec.get("lrc", "")))
        got = len(lrc_sentences(info["lrc"]))
        if want >= 5 and got == 0:
            # WAF flake → one patient re-read before flagging drift
            time.sleep(15)
            stt, txt = get_edit_page(cid, mid)
            info = parse_edit_page(txt) if stt == 200 and txt else {}
            got = len(lrc_sentences(info.get("lrc", "")))
        if want >= 5 and abs(got - want) / max(want, 1) > 0.05:
            n["lrc_drift"].append({
                "channel": label, "mid": mid[:8], "title": title,
                "want": want, "got": got,
            })
        vis_bad = [b for b in lrc_sentences(info.get("lrc", ""))[:200] if FINE_TS.match(b)]
        if vis_bad:
            n["visible_ts"].append({
                "channel": label, "mid": mid[:8], "title": title, "lines": vis_bad[:3],
            })
        if MARK not in (info.get("desc") or ""):
            n["no_desc"].append({"channel": label, "mid": mid[:8], "title": title})
        time.sleep(0.3)
    bad = sum(len(v) for v in (n["lrc_drift"], n["visible_ts"],
                               n["no_desc"], n["no_cover"], n["missing"]))
    n["audited_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    n["summary"] = {
        "shard_index": s_idx,
        "shard_total": s_tot,
        "channels_count": len(n["channels"]),
        "total_channels": len(all_chans),
        "checked": n["checked"],
        "total_live": n["total_live"],
        "truncated": truncated,
        "bad_total": bad,
        "channels": dict(n["channels"]),
        "counts": {
            "missing": len(n["missing"]),
            "no_cover": len(n["no_cover"]),
            "lrc_drift": len(n["lrc_drift"]),
            "visible_ts": len(n["visible_ts"]),
            "no_desc": len(n["no_desc"]),
        },
    }
    _log_audit_report(n, bad, prefix=tag)
    out_name = f"audit_shard_{s_idx}.json" if s_tot > 1 else "audit.json"
    wj(art_path(out_name), n)
    shard_label = f" [shard {s_idx}/{s_tot}]" if s_tot > 1 else ""
    body = (f"🔬 每月漂移稽核{shard_label} {time.strftime('%F %T')}\n"
            f"活體 {len(n['channels'])} 頻道共 {n['total_live']} 篇｜深檢 {n['checked']}"
            + (" ⚠️截斷" if truncated else "")
            + f"｜LRC 漂移 {len(n['lrc_drift'])}｜可見時間戳 {len(n['visible_ts'])}"
            f"｜缺導讀 {len(n['no_desc'])}｜缺封面 {len(n['no_cover'])}｜缺 {len(n['missing'])}\n"
            + ("✅ 全綠——頻道忠實度驗證通過。" if not bad and not truncated else
               "⚠️ 有偏差——回對話請 agent 處理：" +
               json.dumps({k: v[:3] for k, v in n.items()
                           if isinstance(v, list) and v}, ensure_ascii=False)[:400]))
    ntfy(f"TFF GA: audit{shard_label}", body, prio=4 if (bad or truncated) else 3)
    log(f"{tag} done: checked={n['checked']}/{n['total_live']} bad={bad} out={out_name}")
    return n


# ─────────────────────────── CLI ───────────────────────────
def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("auth")
    sp = sub.add_parser("sync")
    sp.add_argument("--force", default="")
    sp.add_argument("--dry-run", action="store_true")
    sp.add_argument("--newest", action="store_true")
    sp = sub.add_parser("bootstrap")
    sp.add_argument("--limit", type=int, default=0)
    sp.add_argument("--dry-run", action="store_true")
    sp.add_argument("--reverse", action="store_true")
    sp = sub.add_parser("rotate")
    sp.add_argument("--shard", default="0/1")
    sp.add_argument("--budget", type=int, default=0)
    sp = sub.add_parser("keepalive")
    sp = sub.add_parser("audit")
    sp.add_argument("--limit", type=int, default=0)
    sp.add_argument("--shard-index", type=int, default=None)
    sp.add_argument("--shard-total", type=int, default=None)
    sp.add_argument("--budget", type=int, default=0)
    sp = sub.add_parser("subsync")
    sp = sub.add_parser("login")
    sp = sub.add_parser("channels")
    sp.add_argument("--ensure", action="store_true")
    sp.add_argument("--dry-run", action="store_true")
    sp = sub.add_parser("groups")
    sp.add_argument("--ensure", action="store_true")
    a = ap.parse_args()
    t0 = time.time()
    DISPATCH = {
        "auth": lambda: job_auth(),
        "sync": lambda: job_sync(force=a.force, dry=a.dry_run, newest=a.newest),
        "bootstrap": lambda: job_bootstrap(a.limit, a.dry_run, a.reverse),
        "rotate": lambda: job_rotate(a.shard, a.budget or None),
        "keepalive": lambda: job_keepalive(),
        "audit": lambda: job_audit(a.limit, a.shard_index, a.shard_total, a.budget or None),
        "subsync": lambda: job_subsync(),
        "login": lambda: job_login(),
        "channels": lambda: (print(json.dumps(ensure_channels(a.dry_run),
                                              ensure_ascii=False, indent=1))
                             if a.ensure or a.dry_run else
                             print(json.dumps(
                                 [(a_, b_, c_) for a_, b_, c_ in tfs_channels()],
                                 ensure_ascii=False, indent=1))),
        "groups": lambda: ensure_group(),
    }
    try:
        DISPATCH[a.cmd]()
    except AuthError as e:
        if auto_relogin():
            try:
                DISPATCH[a.cmd]()
            except AuthError as e2:
                ntfy("TFF GA: cookie expired",
                     f"⚠️ {e2}\n自動重新登入也失敗——請檢查帳密或提供新 cookie。", 5)
                sys.exit(2)
        else:
            ntfy("TFF GA: cookie expired",
                 f"⚠️ {e}\n請提供新 cookie 或設定 EUDIC_USER/EUDIC_PASS 以啟用自動重登。", 5)
            sys.exit(2)
    log(f"== {a.cmd} finished in {time.time()-t0:.0f}s ==")


if __name__ == "__main__":
    main()
