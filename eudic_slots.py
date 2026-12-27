"""
eudic_slots.py v4 — 目標平台帳號級上傳槽位統御層（upload_slots v2｜跨 repo 共享）

背景（T-063 實證 2026-11-23）：目標平台 per-account 併發處理進程 ≤5；
滿時 create 被拒「你已有 5 个资源进程在上传…」。三個上傳源（tf-engine/htf-engine/
routines podcast）同帳號盲跑→窗口重疊→create=FAIL。

v2（2026-12-05 P2）：槽位池 per-account——每帳各 N（policy#allocation
slots_per_account，預設 5）＝多帳總容量翻倍。

v3（2026-12-13 Stage #2）：
  1. 修復 claim() 非 409 PUT 失敗無限緊迴圈（計次退避＋檢查 deadline＋乾淨降級）。
  2. release() 補上 409 樂觀鎖重試（最多 4 次），防止併發搶寫漏釋放槽位。
  3. _put_state() commit message 加 [skip ci]，消除高頻槽位寫入觸發多餘 CI。
  4. claim() 支援可調 poll_s=15；新增 update_exp() 讓 TTL 在 post() 回 200 後起算；
     新增唯讀 peek_slots() 供背壓控制器察覺他倉佔用。

v4（2026-12-27 upload_slots v2）：
  1. 狀態遷移至獨立孤兒分支 SLOTS_BRANCH（預設 "slots-state"）與分帳檔案
     slots/{acct}.json（Contents API GET ?ref=<branch> / PUT "branch": <branch>），
     徹底停止寫入 main:state/upload_slots.json，零 main 分支 commit 噪音與衝突。
  2. 雙模式 SLOTS_MODE：
     - slot（預設）：傳統單段 claim/update_exp/release（完全向後相容 tf-engine/htf-engine/日更）。
     - lease：回填引擎粗粒度 20m 租約（acquire_lease/renew_lease/release_lease）；
       main 回填租約硬鎖 4/5（永遠保留 1 條快車道給 tf-engine/htf-engine），
       fleet6591 及其他工作帳可租 5/5。
  3. 降級原則：統御層故障（API 403/網路）→ 直接上傳，絕不阻塞生產線。
"""
import base64
import json
import os
import time

REPO = "b921603/routines"
PATH = "state/upload_slots.json"       # 舊版常數保留供相容引用（v4 實寫 slots/{acct}.json）
SLOTS_BRANCH = os.environ.get("SLOTS_BRANCH", "slots-state") or "slots-state"
SLOTS_MODE = (os.environ.get("SLOTS_MODE", "slot") or "slot").strip().lower()
N_SLOTS = 5
MAIN_LEASE_MAX_SLOTS = 4               # main 永遠保留 1 條快車道給 tf-engine / htf-engine
CLAIM_TTL = 3600                       # slot claim 1 小時自動過期（崩潰不洩漏槽位）
LEASE_TTL = 1200                       # backfill lease 20 分鐘租約（每 10m 續約）
API = "https://api.github.com"


def _branch():
    return (os.environ.get("SLOTS_BRANCH") or SLOTS_BRANCH or "slots-state").strip()


def slots_mode():
    return (os.environ.get("SLOTS_MODE") or SLOTS_MODE or "slot").strip().lower()


def _acct_path(acct="main"):
    a = (acct or "main").strip() or "main"
    return f"slots/{a}.json"


def _slots_for(acct):
    """每帳池深：policies#allocation.slots_per_account（讀不到→預設 5）。"""
    try:
        p = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                         "policies", "policies.json")
        with open(p, encoding="utf-8") as f:
            return int((json.load(f).get("allocation") or {})
                       .get("slots_per_account") or N_SLOTS)
    except Exception:
        return N_SLOTS


def lease_cap_for(acct="main"):
    """回填租約上限：main 硬鎖 4/5（保留 1 條快車道給 tf-engine/htf-engine）；其餘帳號 5/5。"""
    n_max = max(1, int(_slots_for(acct)))
    if (acct or "main").strip() == "main":
        return min(MAIN_LEASE_MAX_SLOTS, max(1, n_max - 1))
    return n_max


def _req(method, url, token, payload=None, timeout=40):
    import requests
    h = {"Authorization": f"token {token}", "Accept": "application/vnd.github+json"}
    if method == "GET":
        r = requests.get(url, headers=h, timeout=timeout)
    else:
        r = requests.put(url, headers=h, json=payload, timeout=timeout)
    return r


def _get_state(token, acct="main"):
    """讀孤兒分支真相源 slots/{acct}.json；404=檔案未建（視為空）。
    回 (state, sha|None) 或 (None, None)=API 故障。"""
    a = (acct or "main").strip() or "main"
    branch = _branch()
    path = _acct_path(a)
    try:
        r = _req("GET", f"{API}/repos/{REPO}/contents/{path}?ref={branch}", token)
        if r.status_code == 404:
            return {"v": 2, "acct": a, "slots": [], "leases": [], "updated": int(time.time())}, None
        if r.status_code != 200:
            return None, None
        j = r.json()
        body = json.loads(base64.b64decode(j.get("content") or "").decode() or "{}")
        body.setdefault("v", 2)
        body.setdefault("acct", a)
        body.setdefault("slots", [])
        body.setdefault("leases", [])
        return body, j.get("sha")
    except Exception:
        return None, None


def _put_state(state, sha, token, acct="main"):
    """寫孤兒分支真相源 slots/{acct}.json（樂觀鎖：sha 不符=409 → 呼叫者重讀重算；commit 帶 [skip ci]）。"""
    a = (acct or state.get("acct") or "main").strip() or "main"
    branch = _branch()
    path = _acct_path(a)
    state["updated"] = int(time.time())
    n_slots = len(state.get("slots") or [])
    n_leases = len(state.get("leases") or [])
    msg = (f"slots: {n_slots}s+{n_leases}l active@{a} [skip ci]"
           if n_leases else f"slots: {n_slots} active [skip ci]")
    payload = {
        "message": msg,
        "content": base64.b64encode(json.dumps(state, ensure_ascii=False).encode()).decode(),
        "branch": branch,
    }
    if sha:
        payload["sha"] = sha
    try:
        r = _req("PUT", f"{API}/repos/{REPO}/contents/{path}", token, payload)
        return r.status_code in (200, 201), r.status_code
    except Exception:
        return False, 0


def _call_get_state(token, acct="main"):
    """呼叫 _get_state，相容既有 1 參數 mock（lambda tok: ...）。"""
    a = (acct or "main").strip() or "main"
    if a == "main":
        return _get_state(token)
    try:
        return _get_state(token, a)
    except TypeError:
        return _get_state(token)


def _call_put_state(state, sha, token, acct="main"):
    """呼叫 _put_state，相容既有 3 參數 mock（lambda st, sha, tok: ...）。"""
    a = (acct or "main").strip() or "main"
    if a == "main":
        return _put_state(state, sha, token)
    try:
        return _put_state(state, sha, token, a)
    except TypeError:
        return _put_state(state, sha, token)


def _sweep(state):
    now = time.time()
    state["slots"] = [s for s in state.get("slots", []) if s.get("exp", 0) > now]
    if "leases" in state or state.get("leases"):
        state["leases"] = [x for x in state.get("leases", []) if x.get("exp", 0) > now]
    return state


def peek_leases(token, acct="main"):
    """唯讀查詢指定帳號當前有效活躍租約清單；API 故障回 None。"""
    if not token:
        return None
    a = (acct or "main").strip() or "main"
    state, _ = _call_get_state(token, a)
    if state is None:
        return None
    state = _sweep(state)
    return [x for x in state.get("leases", []) if x.get("acct", a) == a]


def peek_slots(token, acct="main"):
    """唯讀查詢指定帳號當前有效活躍槽位清單（含異主租約等效佔槽）；API 故障回 None。"""
    if not token:
        return None
    a = (acct or "main").strip() or "main"
    state, _ = _call_get_state(token, a)
    if state is None:
        return None
    state = _sweep(state)
    rows = [s for s in state.get("slots", []) if s.get("acct", "main") == a]
    for le in state.get("leases", []):
        if le.get("acct", a) != a:
            continue
        cnt = max(1, int(le.get("slots_reserved") or 1))
        for idx in range(cnt):
            rows.append({
                "slot": f"L{idx + 1}",
                "owner": le.get("owner"),
                "acct": a,
                "lease_id": le.get("lease_id"),
                "exp": le.get("exp", 0),
                "is_lease": True,
            })
    return rows


def claim(owner, media, token, wait_min=10, ttl=300, log=None, acct="main", poll_s=15):
    """佔一槽（slot 模式：per-account 池、尊重他主租約保留快車道、非 409 PUT 退避＋deadline 降級）。
    成功→slot_id（如 'o1'）；池滿逾時或 API 異常→None（呼叫者降級直上）。"""
    if not owner or not token:
        return None
    a = (acct or "main").strip() or "main"
    poll = max(1.0, float(poll_s)) if poll_s else 15.0
    deadline = time.time() + max(0.0, float(wait_min)) * 60.0
    n_max = _slots_for(a)
    put_errs = 0
    max_put_errs = 4
    while True:
        state, sha = _call_get_state(token, a)
        if state is None:
            return None                      # API 故障→降級（絕不阻塞）
        state = _sweep(state)
        used = {s.get("slot") for s in state["slots"]
                if s.get("acct", "main") == a}
        other_leased = sum(
            int(le.get("slots_reserved") or 0)
            for le in state.get("leases", [])
            if le.get("acct", a) == a and le.get("owner") != owner
        )
        eff_avail = n_max - len(used) - other_leased
        free = [n for n in range(1, n_max + 1) if n not in used] if eff_avail > 0 else []
        if free:
            now = time.time()
            ttl_eff = int(ttl if ttl and ttl > 0 else CLAIM_TTL)
            slot = {"slot": free[0], "owner": owner, "acct": a,
                    "media": str(media)[:40],
                    "at": int(now), "exp": int(now + ttl_eff)}
            state["slots"].append(slot)
            ok, code = _call_put_state(state, sha, token, a)
            if ok:
                sid = f"{owner[0]}{slot['slot']}"
                if log:
                    cnt = len([s for s in state["slots"] if s.get("acct", "main") == a]) + other_leased
                    log(f"slot claim {sid}@{a} ({cnt}/{n_max})")
                return sid
            if code == 409:
                rem = deadline - time.time()
                if rem <= 0:
                    if log:
                        log(f"slot claim 409 timeout@{a} — degrade to direct")
                    return None
                time.sleep(min(2.0, rem))    # 樂觀鎖衝突→重讀重算
                continue
            put_errs += 1
            if log:
                log(f"slot claim put err http={code} ({put_errs}/{max_put_errs})@{a}")
            rem = deadline - time.time()
            if code in (401, 403, 404) or put_errs >= max_put_errs or rem <= 0:
                if log:
                    log(f"slot claim degrade (http={code} errs={put_errs})@{a}")
                return None
            time.sleep(min(float(min(2 * put_errs, 15)), rem))
            continue
        now = time.time()
        if now >= deadline:
            if log:
                log(f"slots full {n_max}/{n_max}@{a} after {wait_min}m — degrade to direct")
            return None
        sleep_s = min(poll, deadline - now)
        if log:
            log(f"slots full, waiting {int(round(sleep_s))}s ({len(used) + other_leased}/{n_max}@{a})")
        time.sleep(sleep_s)


def update_exp(owner, sid, ttl, token, acct="main", log=None):
    """在 post() 真正回 200 後重新錨定槽位 TTL（帶 409 樂觀鎖重試，最多 4 次）。"""
    if not owner or not token or not sid:
        return False
    a = (acct or "main").strip() or "main"
    ttl_eff = int(ttl if ttl and ttl > 0 else CLAIM_TTL)
    for attempt in range(4):
        state, sha = _call_get_state(token, a)
        if state is None:
            return False
        state = _sweep(state)
        target = None
        for s in state["slots"]:
            if (s.get("owner") == owner
                    and s.get("acct", "main") == a
                    and f"{owner[0]}{s.get('slot')}" == sid):
                target = s
                break
        if target is None:
            return False
        now = time.time()
        target["anchored_at"] = int(now)
        target["exp"] = int(now + ttl_eff)
        ok, code = _call_put_state(state, sha, token, a)
        if ok:
            if log:
                log(f"slot anchor {sid}@{a} exp +{ttl_eff}s")
            return True
        if code == 409 and attempt < 3:
            time.sleep(1.0 + 0.5 * attempt)
            continue
        if log:
            log(f"slot anchor err {sid}@{a} http={code}")
        return False
    return False


def release(owner, sid, token, log=None, acct="main"):
    """立即釋放槽位（create 失敗或感測器確認處理完成時呼叫；帶 409 重試最多 4 次，並順帶清理過期條目）。"""
    if not owner or not token or not sid:
        return False
    a = (acct or "main").strip() or "main"
    for attempt in range(4):
        state, sha = _call_get_state(token, a)
        if state is None:
            return False
        had_sid = any(
            s.get("owner") == owner
            and s.get("acct", "main") == a
            and f"{owner[0]}{s.get('slot')}" == sid
            for s in state.get("slots", [])
        )
        if not had_sid:
            return True
        state = _sweep(state)
        state["slots"] = [s for s in state["slots"]
                          if not (s.get("owner") == owner
                                  and s.get("acct", "main") == a
                                  and f"{owner[0]}{s.get('slot')}" == sid)]
        ok, code = _call_put_state(state, sha, token, a)
        if ok:
            if log:
                cnt = len([s for s in state["slots"] if s.get("acct", "main") == a])
                log(f"slot release {sid}@{a} ({cnt}/{_slots_for(a)})")
            return True
        if code == 409 and attempt < 3:
            time.sleep(1.0 + 0.5 * attempt)
            continue
        if log:
            log(f"slot release err {sid}@{a} http={code}")
        return False
    return False


def acquire_lease(owner, token, acct="main", ttl=LEASE_TTL, slots_requested=None,
                  wait_min=5, poll_s=15, log=None):
    """回填引擎粗粒度租約（lease 模式：開班取 1 次、每 10m renew、結束 release）。
    main 上限硬鎖 4/5（永遠保留 1 條快車道給 tf-engine/htf-engine）；fleet6591 可租 5/5。
    成功→lease dict；逾時或 API 異常→None（呼叫者降級直上，但本機仍守 lease_cap_for(acct)）。"""
    if not owner or not token:
        return None
    a = (acct or "main").strip() or "main"
    cap = lease_cap_for(a)
    n_max = _slots_for(a)
    req_slots = cap if slots_requested is None else max(1, min(int(slots_requested), cap))
    ttl_eff = int(ttl if ttl and ttl > 0 else LEASE_TTL)
    poll = max(1.0, float(poll_s)) if poll_s else 15.0
    deadline = time.time() + max(0.0, float(wait_min)) * 60.0
    put_errs = 0
    max_put_errs = 4

    while True:
        state, sha = _call_get_state(token, a)
        if state is None:
            return None
        state.setdefault("leases", [])
        state = _sweep(state)
        other_leased = sum(
            int(le.get("slots_reserved") or 1)
            for le in state["leases"]
            if le.get("acct", a) == a and le.get("owner") != owner
        )
        avail = cap - other_leased
        if avail >= 1:
            now = time.time()
            granted = min(req_slots, avail)
            lease_id = f"L-{owner}-{int(now)}-{os.getpid() % 10000}"
            state["leases"] = [
                le for le in state["leases"]
                if not (le.get("owner") == owner and le.get("acct", a) == a)
            ]
            rec = {
                "lease_id": lease_id,
                "owner": owner,
                "acct": a,
                "slots_reserved": granted,
                "at": int(now),
                "renewed_at": int(now),
                "exp": int(now + ttl_eff),
            }
            state["leases"].append(rec)
            ok, code = _call_put_state(state, sha, token, a)
            if ok:
                if log:
                    log(f"slot lease acquire {lease_id}@{a} ({granted}/{n_max}, cap={cap}, ttl={ttl_eff}s)")
                return {
                    "lease_id": lease_id,
                    "owner": owner,
                    "acct": a,
                    "slots": granted,
                    "cap": cap,
                    "exp": rec["exp"],
                }
            if code == 409:
                rem = deadline - time.time()
                if rem <= 0:
                    if log:
                        log(f"slot lease 409 timeout@{a} — degrade")
                    return None
                time.sleep(min(2.0, rem))
                continue
            put_errs += 1
            if log:
                log(f"slot lease put err http={code} ({put_errs}/{max_put_errs})@{a}")
            rem = deadline - time.time()
            if code in (401, 403, 404) or put_errs >= max_put_errs or rem <= 0:
                return None
            time.sleep(min(float(min(2 * put_errs, 15)), rem))
            continue

        now = time.time()
        if now >= deadline:
            if log:
                log(f"slot lease busy ({other_leased}/{cap}@{a}) after {wait_min}m — degrade")
            return None
        sleep_s = min(poll, deadline - now)
        if log:
            log(f"slot lease busy, waiting {int(round(sleep_s))}s ({other_leased}/{cap}@{a})")
        time.sleep(sleep_s)


def renew_lease(owner, lease_id, token, acct="main", ttl=LEASE_TTL, log=None):
    """續約現有回填租約（帶 409 樂觀鎖重試，最多 4 次）。"""
    if not owner or not token or not lease_id:
        return False
    a = (acct or "main").strip() or "main"
    ttl_eff = int(ttl if ttl and ttl > 0 else LEASE_TTL)
    for attempt in range(4):
        state, sha = _call_get_state(token, a)
        if state is None:
            return False
        state.setdefault("leases", [])
        state = _sweep(state)
        target = None
        for le in state["leases"]:
            if le.get("owner") == owner and le.get("lease_id") == lease_id and le.get("acct", a) == a:
                target = le
                break
        if target is None:
            return False
        now = time.time()
        target["renewed_at"] = int(now)
        target["exp"] = int(now + ttl_eff)
        ok, code = _call_put_state(state, sha, token, a)
        if ok:
            if log:
                log(f"slot lease renew {lease_id}@{a} exp +{ttl_eff}s")
            return True
        if code == 409 and attempt < 3:
            time.sleep(1.0 + 0.5 * attempt)
            continue
        if log:
            log(f"slot lease renew err {lease_id}@{a} http={code}")
        return False
    return False


def release_lease(owner, lease_id, token, acct="main", log=None):
    """釋放回填租約（帶 409 重試最多 4 次，冪等且順帶清理過期條目）。"""
    if not owner or not token or not lease_id:
        return False
    a = (acct or "main").strip() or "main"
    for attempt in range(4):
        state, sha = _call_get_state(token, a)
        if state is None:
            return False
        leases = state.get("leases") or []
        had = any(
            le.get("owner") == owner and le.get("lease_id") == lease_id and le.get("acct", a) == a
            for le in leases
        )
        if not had:
            return True
        state = _sweep(state)
        state["leases"] = [
            le for le in state.get("leases", [])
            if not (le.get("owner") == owner and le.get("lease_id") == lease_id and le.get("acct", a) == a)
        ]
        ok, code = _call_put_state(state, sha, token, a)
        if ok:
            if log:
                log(f"slot lease release {lease_id}@{a}")
            return True
        if code == 409 and attempt < 3:
            time.sleep(1.0 + 0.5 * attempt)
            continue
        if log:
            log(f"slot lease release err {lease_id}@{a} http={code}")
        return False
    return False


def _managed_accounts():
    try:
        p = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                         "policies", "policies.json")
        with open(p, encoding="utf-8") as f:
            accts = (json.load(f).get("allocation") or {}).get("managed_accounts") or []
        if accts:
            return list(dict.fromkeys(["main"] + [str(a) for a in accts]))
    except Exception:
        pass
    return ["main", "fleet6591"]


def status(token=None, accts=None):
    """分帳審計視圖（讀孤兒分支 SLOTS_BRANCH 下各帳 slots/{acct}.json，只讀不寫）。→ bool ok"""
    token = token or os.environ.get("GH_TOKEN") or os.environ.get("GH_PAT") or ""
    if not token:
        print("[slots] 無 token（GH_TOKEN/GH_PAT）")
        return False
    acct_list = list(accts) if accts else _managed_accounts()
    now = time.time()
    total_s = 0
    total_l = 0
    any_ok = False
    for a in acct_list:
        state, _ = _call_get_state(token, a)
        if state is None:
            print(f"[slots] {a}: 不可讀（branch={_branch()}）")
            continue
        any_ok = True
        state = _sweep(state)
        rows = [s for s in state.get("slots", []) if s.get("acct", a) == a]
        leases = [le for le in state.get("leases", []) if le.get("acct", a) == a]
        n_max = _slots_for(a)
        total_s += len(rows)
        total_l += len(leases)
        print(f"[slots] {a} ({_branch()}): {len(rows)}/{n_max} slots, {len(leases)} lease(s) (lease_cap={lease_cap_for(a)})")
        for s in sorted(rows, key=lambda x: x.get("slot", 0)):
            print(f"    slot #{s.get('slot')} owner={s.get('owner')} "
                  f"media={s.get('media', '')} exp +{int(s.get('exp', 0) - now)}s")
        for le in leases:
            print(f"    lease {le.get('lease_id')} owner={le.get('owner')} "
                  f"reserved={le.get('slots_reserved')} exp +{int(le.get('exp', 0) - now)}s")
    if not any_ok:
        print("[slots] state 不可讀")
        return False
    print(f"[slots] total={total_s} slots + {total_l} leases｜branch={_branch()}（per-account 分檔）")
    return True


if __name__ == "__main__":
    import sys
    sys.exit(0 if status() else 1)
