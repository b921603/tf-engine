# The Tim Ferriss Show — Multi-Channel Podcast Archive Engine (`tf-engine`)

**高忠實度多頻道 Podcast 自動同步與跨倉去重巡檢引擎（GitHub Actions 免費 Runner 版）**

持續追蹤 *The Tim Ferriss Show* 官方 RSS（`https://rss.art19.com/tim-ferriss-show`），以每 100 集為一個區段頻道自動歸檔（目前 9 頻道 `#001-100` … `#801-900`，896+ 集／1,930+ 篇分片），並承擔跨倉重複分片巡刪（`dedup-patrol`）與 `pit-status/1` 協議回報。

---

## 設計目的與不可動搖不變式

1. **多頻道區段架構（存量 `main` 帳號）**：
   - 每 100 集自動歸入對應區段頻道 `The Tim Ferriss Show #001-100` … `#801-900`，並綁入平台分組 `Tim Ferriss Show`（最新區段置頂、頻道內最新集置頂、單集分片正序 `1/n → n/n`）。
2. **誠實記帳（絕不偽造遺失集數）**：
   - 官方已永久下架且無音檔之集數（如 `#519 Françoise Bourzat`，記於 `recovered/audio_lost.json`）誠實排除不偽造；`pit_report.py` 以 `recovered/tfs_catalog.json ∪ live RSS` 計算分母並僅扣除目錄內遺失條目，確保 `#890+` 新集納管且 `completion <= 1.0`。
3. **16 kbps 單聲道全鏈一致與快取衛生**：
   - `TFS_AUDIO_BITRATE=16k` 同時生效於主轉檔與 >60 分鐘分段；所有音訊暫存改放 `/tmp/tfs_audio` 並在每集結束後刪除主檔與全部分段，不進 `state/` 快取。
4. **零上傳快速跳過**：
   - 當所有 RSS 集均已在 `done.json` 時，`bootstrap`、`reconcile_done`、`ct_cache` 與 `display order fix` 均直接跳過 9 頻道全掃，大幅降低 Runner 時長與 WAF 壓力。
5. **跨倉共用核心層、槽位協作與去重**：
   - 內含與 `routines`、`htf-engine` 三倉位元組 100% 一致的 `media_core.py`、`ntfy.py` 與 `eudic_slots.py` v3（由 B1/B2 同步閘守衛）；純編輯 POST 不佔用 600s 音訊轉碼槽位。
   - `dedup_patrol.py` 依 delta-guard + Layer-3 範圍縮窄巡刪同名重複分片，並透過 `media_core.is_processing_box()` 嚴格跳過任何處理中項目防止殭屍槽洩漏。

---

## Workflows

| Workflow | 觸發方式 | 說明 |
|---|---|---|
| `tff-sync` (`.github/workflows/sync.yml`) | 每 4 小時 `:27` + 手動 | TCP BBR → fail-fast pyflakes/unittest → 頻道檢查 → `bootstrap` → `sync --newest` → 有上傳才跑順序修復 → `subsync` 字幕收尾 → 清除暫存 → `pit_report.py` → commit `trail/`。 |
| `dedup-patrol` (`.github/workflows/dedup.yml`) | 每 12 小時 + `tff-sync` 完成後 + 手動 | delta-guard + 30m 冷卻驅動的同名重複分片巡刪（含殭屍槽防護）。 |
| `tff-audit` (`.github/workflows/audit.yml`) | 每月 2 日 `05:03 UTC` + 手動 | 直接全分頁掃描全部 TFF 頻道活體清單與編輯頁，稽核封面、導讀、可見時間戳與 LRC 漂移。 |
| `tff-keepalive` (`.github/workflows/keepalive.yml`) | 每 6 小時 + 手動 | 心跳 commit（`[skip ci]`）＋靜音 ntfy 存活回報。 |
| `tff-login` (`.github/workflows/login.yml`) | 手動 | 帳密重登並加密更新會話 Cookie Secret。 |
| `tff-probe` (`.github/workflows/probe.yml`) | 手動 | 驗證 auth 與頻道清單。 |
| `tff-rotate` (`.github/workflows/rotate.yml`) | 僅手動（已停排程） | 早期封面輪換安全閥；實測封面已持久留存，已停排程以消除槽位爭搶。 |

---

## Secrets 契約

| Secret | 必要性 | 用途 |
|---|---|---|
| `EUDIC_COOKIE` | 必要 | 目標平台登入會話 Cookie（失效時自動重登並寫回）。 |
| `EUDIC_USER` / `EUDIC_PASS` | 必要 | 自動重登與 `tff-login` 憑證。 |
| `GH_PAT` | 必要 | 寫回會話 Secret、跨倉槽位協調、跨倉讀取 `routines` 狀態。 |
| `NTFY_TOPIC` | 建議 | 失敗告警、去重／稽核報告與靜音 keepalive。 |
| `NTFY_PROGRESS_TOPIC` | 可選 | 新集同步與字幕完成進度通知。 |

---

## 本機檢查

```bash
python3 -m pyflakes tfs_engine.py dedup_patrol.py pit_report.py media_core.py ntfy.py eudic_slots.py
python3 -m unittest discover -s tests -v
python3 pit_report.py
```

更多架構與設計脈絡見 `docs/DESIGN.md` 與中樞倉 [`routines/MECHANISMS.md`](https://github.com/b921603/routines/blob/main/MECHANISMS.md)。
