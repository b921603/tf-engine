#!/usr/bin/env python3
"""dedup_patrol.py — TFF 頻道重複分片自動巡刪（2026-11-24 事故，用戶核准全程自動化）

範圍（僅此次事故）：
  - 對象＝「完全同名」的分片（norm_title 後仍相同，含（i/n）後綴）——
    不同後綴（1/4 vs 2/4）≠重複，永不觸碰；單一分片＝唯一，永不觸碰。
  - 保留規則：done.json mids 中的正主優先（帳本權威）；無帳本記錄→保留清單首筆。
  - 防護：單輪刪除上限 MAX_DEL；清單異常（raw_list raise）→跳過該頻道不刪；
    AuthError→auto_relogin；全程 audit（trail/dedup_actions.jsonl）＋ntfy 報告。

主 sync 防復發（2026-11-24 bf902a3）：raw_list 首頁空=raise（不靜默少算）、
parts ledger 即時落帳（resume=清單∪帳本）——本巡刪器與主 sync 並行安全
（帳本保護下，巡刪造成的清單波動不會誘發重傳）。
"""
import calendar, json, time, os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from collections import defaultdict

import requests
from tfs_engine import (req, raw_list, norm_title, tfs_channels,
                        auto_relogin, art_path, rj, wj, log, ntfy, GAP)

MAX_DEL = 60                       # 單輪刪除上限（防爆量／防 bug 擴散）
# 11-26 繼承審計缺口 D：dedup 覆蓋擴展——ob 等非 TFF 頻道經 DEDUP_EXTRA_CIDS 納入
# （保留規則：帳本正主優先→無帳本記錄保留首筆；MAX_DEL/跳過防護同款適用）
EXTRA_CIDS = [c.strip() for c in os.environ.get("DEDUP_EXTRA_CIDS", "").split(",") if c.strip()]
DELETE_MODE = os.environ.get("DEDUP_DELETE", "") == "1"
AUTH_URL = "https://my.eudic.net/ting/DeletePriveteMedia"


def canonical_mids():
    """done.json 全部 mids 的集合（帳本正主）。
    dedup workflow 的 checkout 沒有 state/done.json（不入 repo）→
    fallback 到 trail/done.json（sync ledger step 每 run commit 的副本）。"""
    done = rj(art_path("done.json"), None)
    if done is None:
        trail = art_path("done.json").replace("state/", "trail/")
        done = rj(trail, {}) or {}
        if done:
            log(f"canonical: using trail/done.json ({len(done)} entries)")
    mids = set()
    for rec in done.values():
        for m in (rec.get("mids") or []):
            if m:
                mids.add(m)
    return mids, len(done)


def audit(rec):
    with open(art_path("dedup_actions.jsonl"), "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


_LAST_PROCESSING = {}


def scan_channel(cid):
    """[(norm_full_title, [(title, mid)…])] 僅完全同名組（n>1）。
    同時記錄本頻道中狀態為『正在处理』的 mid 集合至 _LAST_PROCESSING[cid]，
    防殭屍槽位洩漏（Stage #2 E1 實證：刪除正在处理項目會洩漏後端槽位 >=14m48s）。"""
    try:
        raw_rows = raw_list(cid, with_status=True)
    except TypeError:
        raw_rows = raw_list(cid)
    rows = []
    proc_mids = set()
    groups = defaultdict(list)
    for item in raw_rows:
        t, m = item[0], item[1]
        is_proc = bool(item[2]) if len(item) >= 3 else False
        rows.append((t, m))
        if is_proc:
            proc_mids.add(m)
        groups[norm_title(t)].append((t, m))   # 全名（含後綴）＝分片身份
    _LAST_PROCESSING[cid] = proc_mids
    return rows, {k: v for k, v in groups.items() if len(v) > 1}


def delete_media(mid):
    r = req("POST", AUTH_URL, data=[("mediaIds", mid)], timeout=60)
    return r.status_code == 200 and '"success":true' in (r.text or "").replace(" ", "")


# ── sync↔dedup 聯動（11-26 用戶設計題）─────────────────────────────
# 層①結構預防（sync 側，已上）：正確端點+(guid,part) 帳本+mids+標題掃描→不產生重複
# 層②delta-guard：只在上傳有變（帳本指紋）時掃描——無 delta 秒退（成本≈2 API reads）
# 層③範圍縮窄：只掃有上傳的頻道（tff=parts ledger cid 映射；ob=ob cid）
# 層④canary 語義：無上傳卻見重複＝異常信號（外部寫入/bug）→report["anomaly"]
# 層⑤週期後備：每 7 天強制全量清點（防 baseline 漂移）
BASELINE = art_path("dedup_baseline.json").replace("state/", "trail/")   # trail/ 才入 repo（state/done.json 不入 repo 同款教訓——baseline 必須跨 run 存活）


def _latest(recs, key):
    ts = [str(r.get(key) or "") for r in recs.values() if r.get(key)]
    return max(ts) if ts else None


def tff_latest_and_cids():
    # state/ 不入 repo（本 repo .gitignore）——canonical_mids 同款 trail fallback
    done = rj(art_path("done.json"), None)
    if done is None:
        done = rj(art_path("done.json").replace("state/", "trail/"), {}) or {}
    latest = _latest(done, "at") or _latest(done, "ts")   # tff 帳本欄位＝at（ob 同款；11-26 聯動實測修正）
    cids = set()
    try:
        pl = art_path("parts_ledger.jsonl").replace("state/", "trail/")
        if os.path.exists(pl):
            for line in open(pl, encoding="utf-8"):
                try:
                    j = json.loads(line)
                    if j.get("cid") and (not latest or j.get("ts", "") > (
                            _BASE.get("tff_ts") or "")):
                        cids.add(j["cid"])
                except Exception:
                    pass
    except Exception:
        pass
    return latest, cids


ROUTINES_API = "https://api.github.com/repos/b921603/routines/contents"
OB_LEDGER_API = f"{ROUTINES_API}/trail/done_ob.json"
OB_PIT_API = f"{ROUTINES_API}/trail/ob-pit.json"
OB_CHANNELS_API = f"{ROUTINES_API}/trail/ob_channels.json"
POLICIES_API = f"{ROUTINES_API}/policies/policies.json"
ACCOUNTS_API = f"{ROUTINES_API}/state/channel_accounts.json"


def _gh_json(url):
    """Fetch JSON from routines via GitHub Contents API (uses GH_PAT when set)."""
    pat = os.environ.get("GH_PAT", "")
    h = {"Accept": "application/vnd.github+json"}
    if pat:
        h["Authorization"] = "Bearer " + pat
    try:
        r = requests.get(url, headers=h, timeout=30)
        if r.status_code != 200:
            return None
        import base64 as _b
        raw = _b.b64decode(r.json().get("content", "")).decode("utf-8", "ignore")
        return json.loads(raw or "null")
    except Exception:
        return None


def channel_account_map():
    """Return {cid: acct} from routines/state/channel_accounts.json (empty on failure)."""
    st = _gh_json(ACCOUNTS_API)
    if not isinstance(st, dict):
        return {}
    return {cid: (info.get("acct") or "main")
            for cid, info in (st.get("channels") or {}).items()
            if isinstance(info, dict)}


def routines_show_channels():
    """Dynamically discover all active routines show channels (ob + onboarded pits).
    Filters out channels belonging to non-main accounts (dedup runs under main creds)."""
    acct_map = channel_account_map()
    families = []
    pol = _gh_json(POLICIES_API)
    if isinstance(pol, dict):
        for p in ((pol.get("pipeline") or {}).get("pits") or []):
            fam = p.get("family")
            if not fam or fam in ("tff", "htf") or p.get("status") == "paused":
                continue
            families.append(fam)
    if "ob" not in families:
        families.insert(0, "ob")

    cids, seen = [], set()
    skipped_non_main = []
    for fam in families:
        data = _gh_json(f"{ROUTINES_API}/trail/{fam}_channels.json")
        if not isinstance(data, list):
            continue
        for x in data:
            cid = x.get("cid") if isinstance(x, dict) else None
            if not cid or cid in seen:
                continue
            seen.add(cid)
            acct = acct_map.get(cid, "main")
            if acct != "main":
                skipped_non_main.append((fam, cid[:8], acct))
                continue
            cids.append(cid)
    if skipped_non_main:
        log(f"  dedup: skipping non-main account channels (main session only): {skipped_non_main}")
    return cids or [c for c in EXTRA_CIDS if acct_map.get(c, "main") == "main"]


def ob_latest():
    """routines repo 的 ob 帳本最新 ts（跨 repo：GH_PAT）。讀不到→None（fail-safe＝全掃）。"""
    data = _gh_json(OB_LEDGER_API)
    if not isinstance(data, dict):
        return None
    return _latest(data, "at")


def ob_pit_in_progress():
    """routines 的 ob-pit.json status==in_progress？讀不到→False（保守不強掃）。"""
    pj = _gh_json(OB_PIT_API)
    return isinstance(pj, dict) and pj.get("status") == "in_progress"


def ob_channels():
    """Active routines show channels (backwards-compatible wrapper)."""
    return routines_show_channels()


_BASE = {}


def _utc_now():
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())


def _parse_utc(s):
    if not s:
        return 0.0
    try:
        return float(calendar.timegm(time.strptime(s, "%Y-%m-%d %H:%M:%S")))
    except Exception:
        return 0.0


def _deltas():
    global _BASE
    _BASE = rj(BASELINE, {}) or {}
    tff_ts, tff_cids = tff_latest_and_cids()
    ob_ts = ob_latest()
    full = False
    try:
        lf = _BASE.get("last_full")
        full = (not lf) or (time.time() - calendar.timegm(
            time.strptime(lf, "%Y-%m-%d %H:%M:%S")) > 7 * 86400)   # strptime 不支援 %F
    except Exception:
        full = True
    tff_delta = bool(tff_ts and tff_ts != (_BASE.get("tff_ts") or "")) or not tff_ts
    ob_ts_changed = bool(ob_ts and ob_ts != (_BASE.get("ob_ts") or ""))
    ob_in_progress = ob_pit_in_progress()
    ob_delta = ob_ts_changed
    if ob_ts is None and not _BASE.get("ob_ts"):
        ob_delta = False                      # 帳本未落地（run 進行中）——無 delta
    if ob_in_progress:
        ob_delta = True                       # drain 肉搏中：ob 帳本 run 尾才 commit——
                                              # mid-run dups 對指紋全盲（11-27 Evangelicals
                                              # ×10 實證）→ backlog 未竟前每輪強制掃 ob
    if os.environ.get("DEDUP_FULL") == "1":
        full = True
    cooldown_s = int(os.environ.get("DEDUP_COOLDOWN_S") or "1800")
    last_scan_ts = _parse_utc(_BASE.get("last_scan_at"))
    since_scan = (time.time() - last_scan_ts) if last_scan_ts > 0 else None
    return {"tff_ts": tff_ts, "ob_ts": ob_ts, "tff_cids": tff_cids,
            "tff_delta": tff_delta, "ob_ts_changed": ob_ts_changed,
            "ob_in_progress": ob_in_progress, "ob_delta": ob_delta,
            "full": full, "since_scan": since_scan, "cooldown_s": cooldown_s}


def patrol():
    d = _deltas()
    try:
        _dn = len(rj(art_path("done.json").replace("state/", "trail/"), {}) or {})
    except Exception:
        _dn = -1
    log(f"delta-guard: tff_delta={d['tff_delta']} ob_delta={d['ob_delta']} "
        f"(ob_ts_changed={d['ob_ts_changed']} ob_in_progress={d['ob_in_progress']}) "
        f"full={d['full']}（tff_ts={d['tff_ts']} ob_ts={d['ob_ts']}｜tff 帳本 {_dn} 條）")
    if not d["tff_delta"] and not d["ob_delta"] and not d["full"]:
        _BASE["checked_at"] = _utc_now()
        wj(BASELINE, _BASE)
        log("dedup: 無上傳 delta 且未到期全量——秒退（層②聯動）")
        wj(art_path("dup_report.json"),
           {"at": _utc_now(), "mode": "delta-skip",
            "note": "無上傳活動——dedup 依設計不掃描"})
        return
    if (not d["tff_delta"] and not d["ob_ts_changed"] and not d["full"]
            and os.environ.get("DEDUP_FORCE") != "1"
            and d["since_scan"] is not None and d["since_scan"] < d["cooldown_s"]):
        _BASE["checked_at"] = _utc_now()
        wj(BASELINE, _BASE)
        log(f"dedup: cooldown-skip（距上次實掃 {int(d['since_scan'])}s < {d['cooldown_s']}s，"
            f"無真實新上傳 delta）")
        wj(art_path("dup_report.json"),
           {"at": _utc_now(), "mode": "cooldown-skip",
            "since_scan_s": int(d["since_scan"]), "cooldown_s": d["cooldown_s"],
            "note": "冷卻窗內且無真實新上傳 delta——快速退場"})
        return
    mids_kept, n_done = canonical_mids()
    log(f"dedup patrol: delete_mode={DELETE_MODE} ｜ done={n_done} ｜ canonical mids={len(mids_kept)}")
    chans = []
    obc_all = None
    if d["full"]:
        obc_all = ob_channels()
        chans = tfs_channels() + [(0, 0, c) for c in obc_all]
        _BASE["last_full"] = _utc_now()
    else:
        if d["tff_delta"]:
            touched = d["tff_cids"]
            tff_all = {c_: (a_, b_, c_) for a_, b_, c_ in tfs_channels()}
            picked = [tff_all[c] for c in touched if c in tff_all] or \
                (tfs_channels() if not touched else [])
            chans += picked
            if not touched:
                log("  tff delta 但 parts ledger 無 cid 映射→全 TFF 範圍掃描")
        if d["ob_delta"]:
            obc_all = ob_channels()
            chans += [(0, 0, c) for c in obc_all]
    if not chans:
        _BASE["checked_at"] = _utc_now()
        wj(BASELINE, _BASE)
        log("dedup: delta 來源無可掃頻道——退場")
        return
    log(f"掃描範圍：{len(chans)} 頻道（層③縮窄）")
    ob_set = set(obc_all if obc_all is not None else ob_channels())
    obc = [c for _, _, c in chans if c in ob_set]
    if EXTRA_CIDS or obc:
        log(f"dedup extra channels: {[c[:8] for c in obc]}（帳本正主僅覆蓋 TFF——extra 頻道保留首筆策略）")
    report = {"at": _utc_now(), "mode": "delete" if DELETE_MODE else "dry",
              "channels": [], "deleted": 0, "deleted_list": [],
              "skipped": [], "skipped_processing": 0, "remaining_dups": {}}
    quota = MAX_DEL
    for _a, _b, cid in chans:
        _LAST_PROCESSING.pop(cid, None)
        try:
            rows, dups = scan_channel(cid)
        except Exception as ex:
            log(f"  ⚠ {cid[:8]}: listing 失敗（{str(ex)[:60]}）→ 跳過不刪")
            report["skipped"].append({"cid": cid[:8], "reason": str(ex)[:120]})
            continue
        if not rows:
            report["skipped"].append({"cid": cid[:8], "reason": "empty listing"})
            continue
        proc_mids = set(_LAST_PROCESSING.get(cid) or ())
        ch_del, ch_keep = [], []
        for key, copies in sorted(dups.items()):
            keep = next((c for c in copies if c[1] in mids_kept),
                        next((c for c in copies if c[1] not in proc_mids), copies[0]))
            for t, m in copies:
                if m == keep[1]:
                    continue
                rec = {"ts": _utc_now(), "cid": cid[:8], "title": t[:90],
                       "deleted_mid": m, "kept_mid": keep[1], "done": False}
                if m in proc_mids:
                    rec["skipped_processing"] = True
                    report["skipped_processing"] += 1
                    log(f"  ⏳ {cid[:8]} skip delete (正在处理 zombie-slot guard): "
                        f"{t[:56]} [{m[:10]}]")
                    ch_keep.append(rec)
                    continue
                if DELETE_MODE and quota > 0:
                    try:
                        ok = delete_media(m)
                    except Exception as ex:
                        log(f"  delete err {str(ex)[:60]}")
                        ok = False
                    rec["done"] = bool(ok)
                    if ok:
                        ch_del.append(t); quota -= 1
                    time.sleep(max(GAP, 2.0))
                else:
                    rec["done"] = False
                ch_keep.append(rec)
            log(f"  ⚑ {cid[:8]} dup x{len(copies)}: {copies[0][0][:60]} → keep {keep[1][:10]}")
        if ch_keep:
            report["channels"].append({"cid": cid[:8], "dup_groups": len(dups),
                                       "rows": len(rows)})
            report["deleted_list"].extend(ch_keep)
            audit({"ts": _utc_now(), "cid": cid, "actions": ch_keep})
        # 刪後覆核（本輪已刪的頻道重掃）
        if ch_del:
            time.sleep(4)
            try:
                _rows, remain = scan_channel(cid)
                if remain:
                    report["remaining_dups"][cid[:8]] = len(remain)
                    log(f"  ↺ 覆核：{cid[:8]} 尚餘 {len(remain)} 組（下輪續刪）")
                else:
                    log(f"  ↺ 覆核：{cid[:8]} 重複清零 ✓")
            except Exception as ex:
                log(f"  覆核 err: {str(ex)[:60]}")
        time.sleep(3)
    report["deleted"] = sum(1 for x in report["deleted_list"] if x.get("done"))
    report["pending_delete"] = sum(1 for x in report["deleted_list"] if not x.get("done"))
    if report["deleted_list"] and not (d["tff_delta"] or d["ob_delta"]):
        report["anomaly"] = "無本引擎上傳 delta 卻發現重複＝外部寫入信號（層④canary）——請查是否人為/其他代理上傳"
        log(f"  ⚠ {report['anomaly']}")
    now_s = _utc_now()
    if report["skipped_processing"] > 0:
        # 保留原 tff_ts/ob_ts，確保處理中項目完轉後下輪自動覆核清理（免等 7 天全掃）
        _BASE.update({"checked_at": now_s, "last_scan_at": now_s})
    else:
        _BASE.update({"tff_ts": d["tff_ts"] or _BASE.get("tff_ts"),
                      "ob_ts": d["ob_ts"] or _BASE.get("ob_ts"),
                      "checked_at": now_s,
                      "last_scan_at": now_s})
    wj(BASELINE, _BASE)
    wj(art_path("dup_report.json"), report)
    body = (f"模式={report['mode']}｜刪除 {report['deleted']} 份"
            f"{'（額度用盡，下輪續）' if quota == 0 else ''}"
            f"｜待刪 {report['pending_delete']}"
            f"{'（含處理中跳過 ' + str(report['skipped_processing']) + '）' if report['skipped_processing'] else ''}"
            f"｜跳過頻道 {len(report['skipped'])}")
    log(f"dedup done: {body}")
    try:
        ntfy("TFF dedup patrol", body, 3)
    except Exception:
        pass


if __name__ == "__main__":
    for attempt in range(2):
        try:
            patrol()
            break
        except Exception as ex:
            log(f"patrol err: {str(ex)[:110]}")
            if attempt == 0:
                try:
                    if auto_relogin():
                        continue
                except Exception as ex2:
                    log(f"relogin err: {str(ex2)[:80]}")
            sys.exit(1)
