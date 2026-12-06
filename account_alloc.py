#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""account_alloc — 頻道→帳號分配機制（2026-12-05 用戶裁示）

兩條硬裁示：
  1. 機制決定新頻道歸屬哪個帳號（政策面 = policies.json → allocation）
  2. 已在維護的頻道鎖原帳號（grandfather，不可自動改派——僅 manual 明示可動）

模型：帳號 = 憑證單元（SVC_USER/SVC_PASS env）× 槽位池（平台 per-account ≤5 併發）
      × 頻道歸屬單位（跨帳號不能互傳，MoveMedia2NewChannel 僅同帳內）。
真相源：state/channel_accounts.json（GitHub Contents API 樂觀鎖——eudic_slots 同族）。
自我修復：resolve() 遇未映射 cid 且呼叫者帶當前帳號 → 就地 grandfather
      （引擎日常跑一輪即把清單補齊，免一次性大枚舉依賴）。

CLI：
  python3 podcast/account_alloc.py status
  python3 podcast/account_alloc.py backfill             # 枚舉 env 帳號全部頻道→grandfather（CI 用）
  python3 podcast/account_alloc.py assign <cid> <acct> [--source S] [--origin manual]

env：GH_TOKEN（state 讀寫；GH_PAT 本地備援）、SVC_USER/SVC_PASS（backfill 枚舉當前帳）、
     FLEET_SVC_USER/FLEET_SVC_PASS（可選——有則一併枚舉艦隊頻道）。
P2 運行時契約（引擎側）：resolve(cid) → creds_env(acct) → login_as(acct) → slots.claim(acct)。
"""
import json
import os
import sys
import time

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

API = "https://api.github.com"
REPO_SLUG = "b921603/routines"   # 真相源固定本倉（同 eudic_slots——他倉 run 的
                                 # GITHUB_REPOSITORY 是自身 slug，不可作真相源）
PATH = "state/channel_accounts.json"
POLICY_FILE = os.path.join(_REPO, "policies", "policies.json")

_DEFAULT_POLICY = {
    "grandfather_cutoff": "2026-12-05",
    "grandfather_immutable": True,
    "main_admits_new": False,
    "default_new": "fleet6591",
    "fleet_cap_channels": 4,
    "fail_open_to_main": True,
    "slots_per_account": 5,
}


def log(m):
    print(f"[alloc] {m}", flush=True)


def _token():
    return os.environ.get("GH_TOKEN") or os.environ.get("GH_PAT") or ""


def _api(method, url, token, payload=None, timeout=40):
    import requests
    h = {"Authorization": f"token {token}",
         "Accept": "application/vnd.github+json"}
    if method == "GET":
        return requests.get(url, headers=h, timeout=timeout)
    return requests.put(url, headers=h, json=payload, timeout=timeout)


def load(token=None):
    """→ (state|None, sha|None)；None=None = API 故障（呼叫者降級）。"""
    token = token or _token()
    if not token:
        return None, None
    try:
        r = _api("GET", f"{API}/repos/{REPO_SLUG}/contents/{PATH}", token)
        if r.status_code == 404:
            return {"v": 1, "accounts": {}, "channels": {}, "updated": 0}, None
        if r.status_code != 200:
            return None, None
        j = r.json()
        import base64
        body = json.loads(base64.b64decode(j.get("content") or "").decode() or "{}")
        body.setdefault("v", 1)
        body.setdefault("accounts", {})
        body.setdefault("channels", {})
        return body, j.get("sha")
    except Exception as ex:
        log(f"load err: {str(ex)[:80]}")
        return None, None


def save(state, sha, token=None, msg="alloc: update"):
    """樂觀鎖寫入；409 → 重讀重算由呼叫者循環（這裡做3次自動重試）。"""
    import base64
    token = token or _token()
    if not token:
        log("save skipped：無 token")
        return False
    for i in range(3):
        state["updated"] = int(time.time())
        payload = {
            "message": msg,
            "content": base64.b64encode(
                json.dumps(state, ensure_ascii=False, indent=1).encode()).decode(),
        }
        if sha:
            payload["sha"] = sha
        try:
            r = _api("PUT", f"{API}/repos/{REPO_SLUG}/contents/{PATH}", token, payload)
            if r.status_code in (200, 201):
                return True
            if r.status_code == 409:
                st2, sha2 = load(token)
                if st2 is None:
                    return False
                # 合併：遠端新頻道保留 + 本地本次變更（以本地 channels 為準覆蓋同鍵）
                st2["channels"].update(state.get("channels", {}))
                st2["accounts"].update(state.get("accounts", {}))
                state, sha = st2, sha2
                continue
            log(f"save http {r.status_code}: {(r.text or '')[:100]}")
            return False
        except Exception as ex:
            log(f"save err: {str(ex)[:80]}")
            time.sleep(2 + 2 * i)
    return False


def _ntfy(title, body, prio=4):
    """ntfy JSON publish（同 ob ntfy 三契約：根路徑 POST＋topic 入 body＋priority=int）。"""
    n = os.environ.get("NTFY_URL", "")
    if not n:
        return
    try:
        import requests
        topic = n.rstrip("/").rsplit("/", 1)[-1]
        root = n.rstrip("/").rsplit("/", 1)[0] + "/"
        r = requests.post(root, timeout=30,
                          json={"topic": topic, "title": title, "message": body,
                                "priority": int(prio), "tags": ["podcast"]})
        if r.status_code != 200:
            log(f"ntfy HTTP {r.status_code}: {(r.text or '')[:60]}")
    except Exception as ex:
        log(f"ntfy err: {str(ex)[:60]}")


def policy():
    try:
        with open(POLICY_FILE, encoding="utf-8") as f:
            p = json.load(f).get("allocation") or {}
        merged = dict(_DEFAULT_POLICY)
        merged.update(p)
        return merged
    except Exception:
        return dict(_DEFAULT_POLICY)


def creds_env(acct):
    """P2 契約：帳號 → 憑證 env 鍵名。main=既有、其他=SVC_USER__{ACCT}。"""
    if not acct or acct == "main":
        return "SVC_USER", "SVC_PASS"
    up = acct.upper()
    return f"SVC_USER__{up}", f"SVC_PASS__{up}"


def resolve(cid, current=None, source=""):
    """映射查詢；未映射且帶 current → 就地 grandfather（self-heal）。→ acct|None"""
    if not cid:
        return None
    st, sha = load()
    if st is None:
        log("state 不可讀——降級用 current")
        return current
    hit = st["channels"].get(cid)
    if hit:
        return hit.get("acct")
    if not current:
        return None
    st["channels"][cid] = {
        "acct": current, "source": source or "unknown",
        "origin": "grandfather", "at": time.strftime("%F %T"),
    }
    if save(st, sha, msg=f"alloc: grandfather {cid[:8]} → {current}"):
        log(f"self-heal: {cid[:8]} → {current}")
    else:
        log(f"self-heal 寫入失敗（仍回 {current}）: {cid[:8]}")
    return current


def record(cid, acct, source="manual", origin="manual"):
    """直接寫一筆映射（建頻落帳／manual 改派用）。→ bool"""
    st, sha = load()
    if st is None:
        log("record: state 不可讀——跳過")
        return False
    st["channels"][cid] = {"acct": acct, "source": source,
                           "origin": origin, "at": time.strftime("%F %T")}
    return save(st, sha, msg=f"alloc: {cid[:8]} → {acct} ({origin})")


def assign_new(source=""):
    """新頻道分配政策（policies#allocation）。→ acct|str"""
    pol = policy()
    st, sha = load()
    if st is None:
        # 降級：不擋生產線
        log("state 不可讀——fail-open main")
        return "main"
    counts = {}
    for c in st["channels"].values():
        counts[c.get("acct", "main")] = counts.get(c.get("acct", "main"), 0) + 1
    # 軍艦候選：非 main、啟用中、未達 cap
    cap = int(pol.get("fleet_cap_channels") or 4)
    fleets = [a for a in st.get("accounts", {})
              if a != "main" and not st["accounts"][a].get("disabled")]
    fleets.sort(key=lambda a: (counts.get(a, 0), a))
    for a in fleets:
        if counts.get(a, 0) < cap:
            log(f"assign_new({source}) → {a}（{counts.get(a, 0)}/{cap}）")
            return a
    if pol.get("fail_open_to_main", True):
        log(f"assign_new({source}) → 艦隊滿/無 → fail-open main（{counts.get('main', 0)} 集）")
        _ntfy("頻道分配：艦隊滿→fail-open main",
              f"fleet cap={cap} 已滿、無其他可用艦（各艦頻道數 {counts}）。"
              f"新頻道暫落 main——請走擴編 SOP 開新艦（account-fleet）。", 4)
        return "main"
    raise RuntimeError("無可用帳號且 fail_open=false")


def backfill():
    """枚舉當前 env 帳號（＋可選 FLEET_*）的全部頻道 → grandfather 入簿。"""
    import ob_update as OB
    st, sha = load()
    if st is None:
        log("state 不可讀——中止")
        return 1
    added = 0

    def enum_once(acct):
        nonlocal added
        OB.login()                       # 讀當前 SVC_USER/SVC_PASS（或 PODCAST_COOKIE）
        r = OB.req("GET", f"{OB.BASE}/ting/GetPrivateChannels",
                   headers={"X-Requested-With": "XMLHttpRequest"}, timeout=45)
        cl = (r.json() or {}).get("channelList") or {}
        seen = 0
        for key, lst in cl.items():
            if not isinstance(lst, list):
                continue
            for c in lst:
                cid = c.get("Id")
                if not cid:
                    continue
                seen += 1
                if cid in st["channels"]:
                    continue
                st["channels"][cid] = {
                    "acct": acct, "source": "backfill",
                    "origin": "grandfather", "at": time.strftime("%F %T"),
                    "name": c.get("Name") or "",
                }
                added += 1
        log(f"  {acct}: 枚舉 {seen} 頻道（新增映射 {added}）")

    enum_once("main")
    if os.environ.get("FLEET_SVC_USER"):
        os.environ["SVC_USER"] = os.environ["FLEET_SVC_USER"]
        os.environ["SVC_PASS"] = os.environ.get("FLEET_SVC_PASS", "")
        enum_once("fleet6591")
    st["_last_backfill"] = time.strftime("%F %T")
    if added or True:
        ok = save(st, sha, msg=f"alloc: grandfather backfill (+{added})")
        log(f"backfill 完成：新增 {added}，save={'ok' if ok else 'FAIL'}")
    return 0 if added >= 0 else 1


def status():
    st, sha = load()
    if st is None:
        log("state 不可讀（無 GH_TOKEN/GH_PAT？）")
        return 1
    pol = policy()
    print(f"state: {PATH} | updated={st.get('updated')} | "
          f"last_backfill={st.get('_last_backfill', '(never)')}")
    print(f"policy: default_new={pol['default_new']} cap={pol['fleet_cap_channels']} "
          f"main_admits_new={pol['main_admits_new']} grandfather_immutable={pol['grandfather_immutable']}")
    counts, orig, src = {}, {}, {}
    for cid, v in st["channels"].items():
        a = v.get("acct", "?")
        counts[a] = counts.get(a, 0) + 1
        o = v.get("origin", "?")
        orig[o] = orig.get(o, 0) + 1
        s = v.get("source", "?")
        src[s] = src.get(s, 0) + 1
    print("accounts:", st.get("accounts"))
    print("channels/ acct:", counts)
    print("channels/ origin:", orig)
    print("channels/ source:", src)
    print(f"total mapped: {len(st['channels'])}")
    return 0


def main():
    args = sys.argv[1:]
    if not args or args[0] == "status":
        return status()
    if args[0] == "backfill":
        return backfill()
    if args[0] == "assign" and len(args) >= 3:
        cid, acct = args[1], args[2]
        source, origin = "manual", "manual"
        if "--source" in args:
            source = args[args.index("--source") + 1]
        if "--origin" in args:
            origin = args[args.index("--origin") + 1]
        ok = record(cid, acct, source=source, origin=origin)
        log(f"assign {cid[:8]} → {acct} ({origin}) save={'ok' if ok else 'FAIL'}")
        return 0 if ok else 1
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main())
