"""
eudic_slots.py v2 — 歐路帳號級上傳槽位統御層（跨 repo 共享）

背景（T-063 實證 2026-11-23）：Eusoft 平台 per-account 併發處理進程 ≤5；
滿時 create 被拒「你已有 5 个资源进程在上传…」。三個上傳源（tf-engine/htf-engine/
routines podcast）同帳號盲跑→窗口重疊→create=FAIL。

v2（2026-12-05 P2，用戶「開工」）：**槽位池 per-account**——每帳各 N（policy#allocation
slots_per_account，預設5）＝多帳總容量翻倍。條目帶 acct；**無 acct 舊條目＝main 池**
（既有呼叫者不帶 acct＝v1 行為完全一致，生產零變動）。頻道歸屬機制見 account_alloc.py。

機制：真相源=本 repo 的 state/upload_slots.json（GitHub Contents API 樂觀鎖）。
上傳前 claim 一槽 → create → release。claim 帶 TTL（崩潰自動過期）。
三防線：①claim 層（本模組，把撞擊機率降到趨零）②平台拒絕（兜底）
       ③各源自帶槽位感知退避（60-90s×k，已在 T-029 後部署）
降級原則：統御層故障（API 403/網路）→ 直接上傳，絕不阻塞生產線。
"""
import base64, json, os, time

REPO = "b921603/routines"
PATH = "state/upload_slots.json"
N_SLOTS = 5
CLAIM_TTL = 3600          # claim 1 小時自動過期（崩潰不洩漏槽位）
API = "https://api.github.com"


def _slots_for(acct):
    """每帳池深：policies#allocation.slots_per_account（讀不到→預設5）。"""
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
    """寫真相源（樂觀鎖：sha 不符=409 → 呼叫者重讀重算）。"""
    import base64 as b64
    state["updated"] = int(time.time())
    payload = {"message": f"slots: {len(state['slots'])} active",
               "content": b64.b64encode(json.dumps(state, ensure_ascii=False).encode()).decode()}
    if sha:
        payload["sha"] = sha
    r = _req("PUT", f"{API}/repos/{REPO}/contents/{PATH}", token, payload)
    return r.status_code in (200, 201), r.status_code


def _sweep(state):
    now = time.time()
    state["slots"] = [s for s in state.get("slots", []) if s.get("exp", 0) > now]
    return state


def claim(owner, media, token, wait_min=10, ttl=300, log=None, acct="main"):
    """佔一槽（v2：per-account 池；預設 acct=main＝v1 行為）。成功→slot_id（如 't3'）；
    該帳池滿等待 wait_min 後仍滿→None（呼叫者降級直上）。
    ttl=create 後平台實際處理時長估計（純轉碼 240s／AI 字幕 600s）——到點自動釋放，
    故成功上傳後**不需主動 release**（release 僅用於 create 失敗的立即歸還）。"""
    dl = 60 if log is None else 60
    deadline = time.time() + wait_min * 60
    n_max = _slots_for(acct)
    while True:
        state, sha = _get_state(token)
        if state is None:
            return None                      # API 故障→降級（絕不阻塞）
        state = _sweep(state)
        used = {s.get("slot") for s in state["slots"]
                if s.get("acct", "main") == acct}
        free = [n for n in range(1, n_max + 1) if n not in used]
        if free:
            ttl_eff = int(ttl if ttl and ttl > 0 else CLAIM_TTL)
            slot = {"slot": free[0], "owner": owner, "acct": acct,
                    "media": str(media)[:40],
                    "at": int(time.time()), "exp": int(time.time() + ttl_eff)}
            state["slots"].append(slot)
            ok, code = _put_state(state, sha, token)
            if ok:
                sid = f"{owner[0]}{slot['slot']}"
                if log:
                    log(f"slot claim {sid}@{acct} "
                        f"({len([s for s in state['slots'] if s.get('acct', 'main') == acct])}/{n_max})")
                return sid
            if code == 409:
                time.sleep(2)                # 樂觀鎖衝突→重讀重算
            continue
        if time.time() >= deadline:
            if log: log(f"slots full {n_max}/{n_max}@{acct} after {wait_min}m — degrade to direct")
            return None
        if log:
            log(f"slots full, waiting 60s ({len(used)}/{n_max}@{acct})")
        time.sleep(dl)


def release(owner, sid, token, log=None, acct="main"):
    """立即釋放槽位（create 失敗時用；成功上傳者讓 TTL 自動過期）。v2：acct 參與配對。"""
    state, sha = _get_state(token)
    if state is None:
        return False
    before = len(state["slots"])
    state["slots"] = [s for s in state["slots"]
                      if not (s.get("owner") == owner
                              and s.get("acct", "main") == acct
                              and f"{owner[0]}{s.get('slot')}" == sid)]
    if len(state["slots"]) == before:
        return True
    ok, _ = _put_state(state, sha, token)
    if ok and log:
        log(f"slot release {sid}@{acct} "
            f"({len([s for s in state['slots'] if s.get('acct', 'main') == acct])}"
            f"/{_slots_for(acct)})")
    return ok


def status(token=None):
    """分帳審計視圖（2026-12-05 用戶：雙帳號槽位不共用→各帳各一堆審計）。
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
