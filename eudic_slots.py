"""
eudic_slots.py v3 — 歐路帳號級上傳槽位統御層（跨 repo 共享）

背景（T-063 實證 2026-11-23）：Eusoft 平台 per-account 併發處理進程 ≤5；
滿時 create 被拒「你已有 5 个资源进程在上传…」。三個上傳源（tf-engine/htf-engine/
routines podcast）同帳號盲跑→窗口重疊→create=FAIL。

v2（2026-12-05 P2）：槽位池 per-account——每帳各 N（policy#allocation
slots_per_account，預設 5）＝多帳總容量翻倍。條目帶 acct；無 acct 舊條目＝main 池。

v3（2026-12-13 Stage #2）：
  1. 修復 claim() 非 409 PUT 失敗無限緊迴圈（計次退避＋檢查 deadline＋乾淨降級）。
  2. release() 補上 409 樂觀鎖重試（最多 4 次），防止併發搶寫漏釋放槽位。
  3. _put_state() commit message 加 [skip ci]，消除高頻槽位寫入觸發多餘 CI。
  4. claim() 支援可調 poll_s=15；新增 update_exp() 讓 TTL 在 post() 回 200 後起算
     （消滅 175s 相位漂移）；新增唯讀 peek_slots() 供背壓控制器察覺他倉佔用。

機制：真相源=本 repo 的 state/upload_slots.json（GitHub Contents API 樂觀鎖）。
降級原則：統御層故障（API 403/網路）→ 直接上傳，絕不阻塞生產線。
"""
import base64
import json
import os
import time

REPO = "b921603/routines"
PATH = "state/upload_slots.json"
N_SLOTS = 5
CLAIM_TTL = 3600          # claim 1 小時自動過期（崩潰不洩漏槽位）
API = "https://api.github.com"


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


def _req(method, url, token, payload=None, timeout=40):
    import requests
    h = {"Authorization": f"token {token}", "Accept": "application/vnd.github+json"}
    if method == "GET":
        r = requests.get(url, headers=h, timeout=timeout)
    else:
        r = requests.put(url, headers=h, json=payload, timeout=timeout)
    return r


def _get_state(token):
    """讀真相源；404=檔案未建（視為空）。回 (state, sha|None) 或 (None, None)=API 故障。"""
    try:
        r = _req("GET", f"{API}/repos/{REPO}/contents/{PATH}", token)
        if r.status_code == 404:
            return {"v": 1, "slots": [], "updated": int(time.time())}, None
        if r.status_code != 200:
            return None, None
        j = r.json()
        body = json.loads(base64.b64decode(j.get("content") or "").decode() or "{}")
        body.setdefault("v", 1)
        body.setdefault("slots", [])
        return body, j.get("sha")
    except Exception:
        return None, None


def _put_state(state, sha, token):
    """寫真相源（樂觀鎖：sha 不符=409 → 呼叫者重讀重算；commit 帶 [skip ci]）。"""
    state["updated"] = int(time.time())
    payload = {
        "message": f"slots: {len(state['slots'])} active [skip ci]",
        "content": base64.b64encode(json.dumps(state, ensure_ascii=False).encode()).decode(),
    }
    if sha:
        payload["sha"] = sha
    try:
        r = _req("PUT", f"{API}/repos/{REPO}/contents/{PATH}", token, payload)
        return r.status_code in (200, 201), r.status_code
    except Exception:
        return False, 0


def _sweep(state):
    now = time.time()
    state["slots"] = [s for s in state.get("slots", []) if s.get("exp", 0) > now]
    return state


def peek_slots(token, acct="main"):
    """唯讀查詢指定帳號當前有效活躍槽位清單；API 故障回 None。"""
    if not token:
        return None
    state, _ = _get_state(token)
    if state is None:
        return None
    state = _sweep(state)
    return [s for s in state.get("slots", []) if s.get("acct", "main") == acct]


def claim(owner, media, token, wait_min=10, ttl=300, log=None, acct="main", poll_s=15):
    """佔一槽（v3：per-account 池、可調 poll_s、非 409 PUT 退避＋deadline 降級）。
    成功→slot_id（如 'o1'）；池滿逾時或 API 異常→None（呼叫者降級直上）。"""
    if not owner or not token:
        return None
    poll = max(1.0, float(poll_s)) if poll_s else 15.0
    deadline = time.time() + max(0.0, float(wait_min)) * 60.0
    n_max = _slots_for(acct)
    put_errs = 0
    max_put_errs = 4
    while True:
        state, sha = _get_state(token)
        if state is None:
            return None                      # API 故障→降級（絕不阻塞）
        state = _sweep(state)
        used = {s.get("slot") for s in state["slots"]
                if s.get("acct", "main") == acct}
        free = [n for n in range(1, n_max + 1) if n not in used]
        if free:
            now = time.time()
            ttl_eff = int(ttl if ttl and ttl > 0 else CLAIM_TTL)
            slot = {"slot": free[0], "owner": owner, "acct": acct,
                    "media": str(media)[:40],
                    "at": int(now), "exp": int(now + ttl_eff)}
            state["slots"].append(slot)
            ok, code = _put_state(state, sha, token)
            if ok:
                sid = f"{owner[0]}{slot['slot']}"
                if log:
                    cnt = len([s for s in state["slots"] if s.get("acct", "main") == acct])
                    log(f"slot claim {sid}@{acct} ({cnt}/{n_max})")
                return sid
            if code == 409:
                rem = deadline - time.time()
                if rem <= 0:
                    if log:
                        log(f"slot claim 409 timeout@{acct} — degrade to direct")
                    return None
                time.sleep(min(2.0, rem))    # 樂觀鎖衝突→重讀重算
                continue
            put_errs += 1
            if log:
                log(f"slot claim put err http={code} ({put_errs}/{max_put_errs})@{acct}")
            rem = deadline - time.time()
            if code in (401, 403, 404) or put_errs >= max_put_errs or rem <= 0:
                if log:
                    log(f"slot claim degrade (http={code} errs={put_errs})@{acct}")
                return None
            time.sleep(min(float(min(2 * put_errs, 15)), rem))
            continue
        now = time.time()
        if now >= deadline:
            if log:
                log(f"slots full {n_max}/{n_max}@{acct} after {wait_min}m — degrade to direct")
            return None
        sleep_s = min(poll, deadline - now)
        if log:
            log(f"slots full, waiting {int(round(sleep_s))}s ({len(used)}/{n_max}@{acct})")
        time.sleep(sleep_s)


def update_exp(owner, sid, ttl, token, acct="main", log=None):
    """在 post() 真正回 200 後重新錨定槽位 TTL（帶 409 樂觀鎖重試，最多 4 次）。"""
    if not owner or not token or not sid:
        return False
    ttl_eff = int(ttl if ttl and ttl > 0 else CLAIM_TTL)
    for attempt in range(4):
        state, sha = _get_state(token)
        if state is None:
            return False
        state = _sweep(state)
        target = None
        for s in state["slots"]:
            if (s.get("owner") == owner
                    and s.get("acct", "main") == acct
                    and f"{owner[0]}{s.get('slot')}" == sid):
                target = s
                break
        if target is None:
            return False
        now = time.time()
        target["anchored_at"] = int(now)
        target["exp"] = int(now + ttl_eff)
        ok, code = _put_state(state, sha, token)
        if ok:
            if log:
                log(f"slot anchor {sid}@{acct} exp +{ttl_eff}s")
            return True
        if code == 409 and attempt < 3:
            time.sleep(1.0 + 0.5 * attempt)
            continue
        if log:
            log(f"slot anchor err {sid}@{acct} http={code}")
        return False
    return False


def release(owner, sid, token, log=None, acct="main"):
    """立即釋放槽位（create 失敗或感測器確認处理完成時呼叫；帶 409 重試最多 4 次，並順帶清理過期條目）。"""
    if not owner or not token or not sid:
        return False
    for attempt in range(4):
        state, sha = _get_state(token)
        if state is None:
            return False
        had_sid = any(
            s.get("owner") == owner
            and s.get("acct", "main") == acct
            and f"{owner[0]}{s.get('slot')}" == sid
            for s in state.get("slots", [])
        )
        if not had_sid:
            return True
        state = _sweep(state)
        state["slots"] = [s for s in state["slots"]
                          if not (s.get("owner") == owner
                                  and s.get("acct", "main") == acct
                                  and f"{owner[0]}{s.get('slot')}" == sid)]
        ok, code = _put_state(state, sha, token)
        if ok:
            if log:
                cnt = len([s for s in state["slots"] if s.get("acct", "main") == acct])
                log(f"slot release {sid}@{acct} ({cnt}/{_slots_for(acct)})")
            return True
        if code == 409 and attempt < 3:
            time.sleep(1.0 + 0.5 * attempt)
            continue
        if log:
            log(f"slot release err {sid}@{acct} http={code}")
        return False
    return False


def status(token=None):
    """分帳審計視圖（雙帳號槽位不共用→各帳各一堆審計）。
    只讀不寫；過期條目本地 sweep 不落盤。→ bool ok"""
    token = token or os.environ.get("GH_TOKEN") or os.environ.get("GH_PAT") or ""
    if not token:
        print("[slots] 無 token（GH_TOKEN/GH_PAT）")
        return False
    state, _ = _get_state(token)
    if state is None:
        print("[slots] state 不可讀")
        return False
    state = _sweep(state)
    now = time.time()
    by = {}
    for s in state.get("slots", []):
        by.setdefault(s.get("acct", "main"), []).append(s)
    total = 0
    for a in sorted(set(list(by) + ["main"])):
        rows = by.get(a, [])
        n_max = _slots_for(a)
        total += len(rows)
        print(f"[slots] {a}: {len(rows)}/{n_max} active")
        for s in sorted(rows, key=lambda x: x.get("slot", 0)):
            print(f"    #{s.get('slot')} owner={s.get('owner')} "
                  f"media={s.get('media', '')} exp +{int(s.get('exp', 0) - now)}s")
    print(f"[slots] total={total} active｜per-account 分堆（池互不共用，總容量=各帳和）")
    return True


if __name__ == "__main__":
    import sys
    sys.exit(0 if status() else 1)
