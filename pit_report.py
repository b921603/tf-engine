#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""pit_report.py — engine pit-status emitter（pit-status/1 協議，TFF 版）。

讀取 state/done.json（缺失時回退 trail/done.json）＋ recovered/tfs_catalog.json
與活體 RSS 的 guid 聯集 ＋ recovered/audio_lost.json（音檔遺失例外），產出
trail/pit-status.json 供 patrol 讀取。
- 新集（#890+ 等超過靜態目錄快照者）透過活 RSS 聯集納入分母與缺漏檢查。
- 僅扣除實際存在於聯集目錄中的 audio_lost 條目，保證 completion <= 1.0。
"""
import datetime
import email.utils
import html
import json
import os
import re
import time

HERE = os.path.dirname(os.path.abspath(__file__))
BASE = os.environ.get("TFS_BASE", os.path.join(HERE, "state"))
RSS = "https://rss.art19.com/tim-ferriss-show"
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/126.0"}


def rj(p, d=None):
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return d


def rss_items_live():
    """Fetch live RSS items → ([{guid, title, num, url, pub_ts}], ok: bool)."""
    import requests
    r = requests.get(RSS, headers=UA, timeout=90)
    if r.status_code != 200 or "<item>" not in (r.text or ""):
        return [], False
    out = []
    for blk in re.findall(r"<item>(.*?)</item>", r.text or "", re.S):
        g = re.search(r"<guid[^>]*>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</guid>", blk, re.S)
        t = re.search(r"<title[^>]*>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</title>", blk, re.S)
        enc = re.search(r'<enclosure[^>]*url="([^"]+)"', blk)
        pub = re.search(r"<pubDate>([^<]+)</pubDate>", blk)
        if not g:
            continue
        title = html.unescape(t.group(1)).strip() if t else ""
        nm = re.search(r"#(\d+)", title)
        pub_ts = 0.0
        if pub:
            try:
                pub_ts = email.utils.parsedate_to_datetime(pub.group(1).strip()).timestamp()
            except Exception:
                pub_ts = 0.0
        out.append({
            "guid": g.group(1).strip(),
            "title": title,
            "num": int(nm.group(1)) if nm else None,
            "url": html.unescape(enc.group(1)) if enc else "",
            "pub_ts": pub_ts,
        })
    return out, True


def parse_lost_ids(lost):
    """Support both dict ({guid: reason}) and list ([guid|num|{guid,num}]) schemas."""
    ids = set()
    if isinstance(lost, dict):
        ids.update(k for k in lost.keys() if k)
    elif isinstance(lost, list):
        for x in lost:
            if isinstance(x, dict):
                v = x.get("guid") or x.get("num")
                if v is not None:
                    ids.add(v)
            elif isinstance(x, (int, str)):
                ids.add(x)
    return ids


def merge_catalog(cat, live_items):
    """Union historical recovered/tfs_catalog.json with live RSS items by guid."""
    by_guid = {}
    order = []
    for e in (cat or []):
        g = (e.get("guid") or "").strip()
        if not g:
            continue
        if g not in by_guid:
            order.append(g)
        by_guid[g] = dict(e)
    for e in (live_items or []):
        g = (e.get("guid") or "").strip()
        if not g:
            continue
        if not e.get("url"):
            continue
        if g not in by_guid:
            order.append(g)
            by_guid[g] = {"guid": g, "num": e.get("num"), "title": e.get("title", "")}
        else:
            if e.get("title") and not by_guid[g].get("title"):
                by_guid[g]["title"] = e["title"]
            if e.get("num") is not None and by_guid[g].get("num") is None:
                by_guid[g]["num"] = e["num"]
    return [by_guid[g] for g in order]


def build_report(done, cat, lost, live_items=None, live_ok=False):
    lost_ids = parse_lost_ids(lost)
    merged = merge_catalog(cat, live_items)
    total = len(merged)
    have = 0
    lost_in_cat = 0
    missing = []
    for e in merged:
        g = e.get("guid")
        is_lost = (g in lost_ids) or (e.get("num") is not None and e.get("num") in lost_ids)
        if is_lost:
            lost_in_cat += 1
            continue          # 官方音檔已遺失——例外不計債
        rec = done.get(g)
        if rec is not None and (not isinstance(rec, dict) or rec.get("how") != "audio-lost"):
            have += 1
        else:
            missing.append({"num": e.get("num"), "title": (e.get("title") or "")[:60]})

    latest_pub = max((e.get("pub_ts") or 0.0 for e in (live_items or [])), default=0.0)
    latest_done = 0.0
    for v in (done or {}).values():
        if isinstance(v, dict):
            try:
                t = datetime.datetime.strptime(v.get("at", ""), "%Y-%m-%d %H:%M:%S")
                latest_done = max(latest_done, t.replace(tzinfo=datetime.timezone.utc).timestamp())
            except Exception:
                pass
    follow_lag_days = (round(max(0.0, (latest_pub - latest_done) / 86400), 1)
                       if (latest_pub and latest_done) else None)

    retired, retired_check = None, "ok"
    if not live_ok:
        retired_check = "skip (live RSS unavailable)"
    else:
        rg = {e["guid"] for e in (live_items or []) if e.get("guid")}
        if len(rg) < len(done) - 5:
            retired_check = "inconclusive (feed smaller than ledger — guard)"
        else:
            retired = sorted(set(done) - rg)

    avail = max(0, total - lost_in_cat)
    completion = round(min(1.0, have / avail), 3) if avail else None
    blocked_note = (f"audio-lost {lost_in_cat} eps in catalog excluded"
                    if lost_in_cat else
                    (f"audio-lost {len(lost_ids)} eps tracked (not in catalog)" if lost_ids else None))
    return {
        "protocol": "pit-status/1",
        "family": "tff",
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "mode": "backlog",
        "official_total": total,
        "official_available": avail,
        "completed_eps": have,
        "true_missing": len(missing),
        "completion": completion,
        "status": "complete" if not missing else "in_progress",
        "follow_lag_days": follow_lag_days,
        "blocked_reason": blocked_note,
        "missing_sample": missing[:10],
        "retired_count": len(retired) if retired is not None else None,
        "retired_sample": [str((done.get(g) or {}).get("title") or g)[:50]
                           for g in (retired or [])][:10],
        "retired_check": retired_check,
        "notes": "completion = distinct official episodes in done ledger / (merged catalog ∪ live RSS minus in-catalog lost)",
    }


def main():
    done = rj(os.path.join(BASE, "done.json"), None)
    if done is None:
        done = rj(os.path.join(HERE, "trail", "done.json"), {}) or {}
    cat = rj(os.path.join(HERE, "recovered", "tfs_catalog.json"), []) or []
    lost = rj(os.path.join(HERE, "recovered", "audio_lost.json"), {}) or {}

    live_items, live_ok = [], False
    try:
        live_items, live_ok = rss_items_live()
    except Exception:
        live_items, live_ok = [], False

    rep = build_report(done, cat, lost, live_items=live_items, live_ok=live_ok)
    trail = os.path.join(BASE, "..", "trail")   # 跟隨 BASE——沙盒測試不污染 repo
    os.makedirs(trail, exist_ok=True)
    with open(os.path.join(trail, "pit-status.json"), "w", encoding="utf-8") as f:
        json.dump(rep, f, ensure_ascii=False, indent=1)
    print(f"pit-status: {rep['completed_eps']}/{rep['official_available']} "
          f"completion={rep['completion']} missing={rep['true_missing']} "
          f"retired={rep['retired_count'] if rep['retired_count'] is not None else '?'} "
          f"follow_lag={rep['follow_lag_days']}d")


if __name__ == "__main__":
    main()
