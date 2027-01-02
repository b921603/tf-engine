import calendar
import json
import os
import re
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("EUDIC_COOKIE", "smoke=dummy")
os.environ.setdefault("EUDIC_USER", "smoke")
os.environ.setdefault("EUDIC_PASS", "smoke")

import tfs_engine as T
import dedup_patrol as D

REPO = Path(__file__).resolve().parent.parent
PATROL_BANNED = re.compile(
    r"(RSS|同步|AI ?字幕|AI ?逐字稿|逐字稿|搬运|搬運|uploadprivatemedia|needAISubtitle|官方同步)"
)


class _Resp:
    def __init__(self, status_code=200, text="", headers=None):
        self.status_code = status_code
        self.text = text
        self.headers = headers or {}

    def json(self):
        return json.loads(self.text)


class TestTfsPhaseB(unittest.TestCase):
    def test_descriptions_have_zero_banned_words(self):
        self.assertIsNone(PATROL_BANNED.search(T.TFS_DESC))
        self.assertIsNone(PATROL_BANNED.search(T.TFS_GROUP_DESC))
        self.assertNotIn("搬運", T.TFS_GROUP_DESC)
        self.assertNotIn("RSS", T.TFS_DESC)

    def test_banned_check_bool_and_dict(self):
        with mock.patch.object(T, "req_json", return_value=False):
            self.assertFalse(T._banned_check("The Tim Ferriss Show #901-1000"))
        with mock.patch.object(T, "req_json", return_value=True):
            self.assertTrue(T._banned_check("bad"))
        with mock.patch.object(T, "req_json", return_value={"success": False}):
            self.assertTrue(T._banned_check("bad2"))
        with mock.patch.object(T, "req_json", return_value={"success": True}):
            self.assertFalse(T._banned_check("ok"))
        with mock.patch.object(T, "req_json", side_effect=T.AuthError("expired")):
            with self.assertRaises(T.AuthError):
                T._banned_check("ok")

    def test_req_retries_transient_5xx_429_but_never_500(self):
        calls = []

        def fake_request(method, url, **kw):
            calls.append((method, url))
            if len(calls) < 3:
                return _Resp(502 if len(calls) == 1 else 429, "upstream busy")
            return _Resp(200, '{"ok": true}')

        with mock.patch.object(T.SES, "request", side_effect=fake_request), \
             mock.patch.object(T.time, "sleep"):
            T._last_req[0] = 0.0
            r = T.req("GET", f"{T.EUDIC}/ting/GetPrivateChannels", tries=4)
            self.assertEqual(r.status_code, 200)
            self.assertEqual(len(calls), 3)

        calls.clear()

        def fake_500(method, url, **kw):
            calls.append((method, url))
            return _Resp(500, "async create 500")

        with mock.patch.object(T.SES, "request", side_effect=fake_500), \
             mock.patch.object(T.time, "sleep"):
            T._last_req[0] = 0.0
            r = T.req("POST", f"{T.EUDIC}/ting/uploadprivatemedia", tries=4)
            self.assertEqual(r.status_code, 500)
            self.assertEqual(len(calls), 1)

    def test_req_json_recovers_from_empty_body_and_502(self):
        seq = [
            _Resp(200, ""),
            _Resp(200, "   \n  "),
            _Resp(200, "null"),
            _Resp(200, '{"code": 500, "msg": "waf busy"}'),
            _Resp(502, "<html>502</html>"),
            _Resp(200, '{"channelList": {"UploadedChannels": []}}'),
        ]
        with mock.patch.object(T, "req", side_effect=seq) as m_req, \
             mock.patch.object(T.time, "sleep"):
            res = T.req_json("GET", f"{T.EUDIC}/ting/GetPrivateChannels",
                             tries=6, expect_key="channelList")
            self.assertEqual(res["channelList"]["UploadedChannels"], [])
            self.assertEqual(m_req.call_count, 6)

    def test_dedup_empty_cooldown_env_defaults_safely(self):
        with tempfile.TemporaryDirectory() as td:
            base_file = os.path.join(td, "dedup_baseline.json")
            Path(base_file).write_text(json.dumps({"last_full": "2026-12-10 00:00:00"}), encoding="utf-8")
            with mock.patch.object(D, "BASELINE", base_file), \
                 mock.patch.object(D, "tff_latest_and_cids", return_value=("2026-12-10 00:00:00", set())), \
                 mock.patch.object(D, "ob_latest", return_value="2026-12-12 00:00:00"), \
                 mock.patch.object(D, "ob_pit_in_progress", return_value=False), \
                 mock.patch.dict(os.environ, {"DEDUP_COOLDOWN_S": ""}):
                d = D._deltas()
            self.assertEqual(d["cooldown_s"], 1800)

    def test_ensure_channels_cover_fallback_and_verify(self):
        rss = [{"title": "#901 Guest Name", "url": "https://example.com/901.mp3", "image": ""}]
        ch_before = [{"Id": f"cid-{i}", "Name": f"The Tim Ferriss Show #{i:03d}-{i+99:03d}", "Thumb": "https://cdn/ok.jpg"}
                     for i in range(1, 901, 100)]
        ch_after_no_thumb = ch_before + [
            {"Id": "cid-901", "Name": "The Tim Ferriss Show #901-1000", "Thumb": "https://cdn/default.png"}
        ]
        ch_after_with_thumb = ch_before + [
            {"Id": "cid-901", "Name": "The Tim Ferriss Show #901-1000", "Thumb": "https://cdn/real_cover.jpg"}
        ]
        list_seq = [ch_before, ch_after_no_thumb, ch_after_no_thumb, ch_after_with_thumb]
        post_calls = []

        def fake_req(method, url, **kw):
            post_calls.append((url, kw.get("data")))
            if "CreatePrivateChannel" in url:
                if kw["data"].get("thumb"):
                    return _Resp(200, '{"success":false,"message":"thumb rejected"}')
                return _Resp(200, '{"success":true}')
            if "UpdatePrivateChannel" in url:
                return _Resp(200, '{"success":true}')
            return _Resp(200, '{"success":true}')

        with mock.patch.object(T, "rss_items", return_value=rss), \
             mock.patch.object(T, "channel_list", side_effect=list_seq), \
             mock.patch.object(T, "_banned_check", return_value=False), \
             mock.patch.object(T, "_upload_channel_cover", side_effect=["fid-1", "fid-2"]), \
             mock.patch.object(T, "req", side_effect=fake_req), \
             mock.patch.object(T, "ensure_group") as m_grp, \
             mock.patch.object(T.time, "sleep"):
            made = T.ensure_channels(dry=False)

        self.assertEqual(made, ["The Tim Ferriss Show #901-1000"])
        m_grp.assert_called_once()
        create_calls = [d for u, d in post_calls if "CreatePrivateChannel" in u]
        self.assertEqual(len(create_calls), 2)
        self.assertEqual(create_calls[0]["thumb"], "fid-1")
        self.assertEqual(create_calls[1]["thumb"], "")
        upd_calls = [d for u, d in post_calls if "UpdatePrivateChannel" in u]
        self.assertEqual(len(upd_calls), 1)
        self.assertEqual(upd_calls[0]["channelId"], "cid-901")
        self.assertEqual(upd_calls[0]["thumb"], "fid-2")

    def test_ensure_channels_unverified_create_not_appended(self):
        rss = [{"title": "#901 Guest", "url": "https://example.com/901.mp3", "image": ""}]
        ch_before = [{"Id": f"cid-{i}", "Name": f"The Tim Ferriss Show #{i:03d}-{i+99:03d}"}
                     for i in range(1, 901, 100)]
        with mock.patch.object(T, "rss_items", return_value=rss), \
             mock.patch.object(T, "channel_list", side_effect=[ch_before, ch_before]), \
             mock.patch.object(T, "_banned_check", return_value=False), \
             mock.patch.object(T, "_upload_channel_cover", return_value=""), \
             mock.patch.object(T, "req", return_value=_Resp(200, '{"success":true}')), \
             mock.patch.object(T, "ensure_group"), \
             mock.patch.object(T.time, "sleep"):
            made = T.ensure_channels(dry=False)
        self.assertEqual(made, [])

    def test_ensure_group_rng_supports_1001_plus(self):
        chans = [
            {"Id": "c1", "Name": "The Tim Ferriss Show #001-100"},
            {"Id": "c9", "Name": "The Tim Ferriss Show #901-1000"},
            {"Id": "c10", "Name": "The Tim Ferriss Show #1001-1100"},
        ]
        grp = {"Id": "g1", "Name": T.TFS_GROUP, "TotalMediaCount": 1, "Thumb": "https://cdn/ok.jpg"}
        posted = []

        def fake_req(method, url, **kw):
            posted.append((url, kw.get("data")))
            return _Resp(200, '{"success":true}')

        with mock.patch.object(T, "req_json", return_value={"channelList": {"UploadedChannels": [grp]}}), \
             mock.patch.object(T, "channel_list", return_value=chans), \
             mock.patch.object(T, "req", side_effect=fake_req):
            T.ensure_group()

        self.assertEqual(len(posted), 1)
        self.assertIn("AddChannelsToPrivateGroup", posted[0][0])
        ids = [v for k, v in posted[0][1] if k == "channelIds"]
        self.assertEqual(ids, ["c10", "c9", "c1"])

    def test_enforce_group_order_brackets_then_fallbacks(self):
        grp = {"Id": "g1", "Name": T.TFS_GROUP}
        html_page = (
            '<div class="dragBox"><span class="media_id" data="c1"></span></div>'
            '<div class="dragBox"><span class="media_id" data="c2"></span></div>'
        )
        order_posts = []

        def fake_req(method, url, **kw):
            if "GetPrivateChannelInfos" in url:
                return _Resp(200, html_page)
            if "OrderUserGroupChannels" in url:
                order_posts.append((kw.get("data"), kw.get("headers")))
                if len(order_posts) == 1:
                    return _Resp(200, '{"success":true}')
            return _Resp(200, '{"success":true}')

        with mock.patch.object(T, "req_json", return_value={"channelList": {"UploadedChannels": [grp]}}), \
             mock.patch.object(T, "tfs_channels", return_value=[(1, 100, "c1"), (101, 200, "c2")]), \
             mock.patch.object(T, "req", side_effect=fake_req), \
             mock.patch.object(T, "ntfy"), \
             mock.patch.object(T.time, "sleep"):
            T.enforce_group_order()

        self.assertEqual(len(order_posts), 1)
        self.assertEqual(order_posts[0][0], [("groupId", "g1"), ("channelIds[]", "c2"), ("channelIds[]", "c1")])

        # Fallback path: brackets fails -> dupkeys fails -> json succeeds
        order_posts.clear()

        def fake_req_fb(method, url, **kw):
            if "GetPrivateChannelInfos" in url:
                return _Resp(200, html_page)
            if "OrderUserGroupChannels" in url:
                order_posts.append((kw.get("data"), kw.get("headers")))
                if len(order_posts) < 3:
                    return _Resp(200, '{"success":false}')
                return _Resp(200, '{"success":true}')
            return _Resp(200, '{"success":true}')

        with mock.patch.object(T, "req_json", return_value={"channelList": {"UploadedChannels": [grp]}}), \
             mock.patch.object(T, "tfs_channels", return_value=[(1, 100, "c1"), (101, 200, "c2")]), \
             mock.patch.object(T, "req", side_effect=fake_req_fb), \
             mock.patch.object(T, "ntfy"), \
             mock.patch.object(T.time, "sleep"):
            T.enforce_group_order()

        self.assertEqual(len(order_posts), 3)
        self.assertEqual(order_posts[0][0][1][0], "channelIds[]")
        self.assertEqual(order_posts[1][0][1][0], "channelIds")
        self.assertEqual(json.loads(order_posts[2][0]), {"groupId": "g1", "channelIds": ["c2", "c1"]})
        self.assertEqual(order_posts[2][1], {"Content-Type": "application/json"})

    def test_dedup_cooldown_skip_and_no_swallowed_delta(self):
        src = (REPO / "dedup_patrol.py").read_text(encoding="utf-8")
        self.assertIn("calendar.timegm", src)
        self.assertNotIn("time.mktime", src)

        with tempfile.TemporaryDirectory() as td:
            base_file = os.path.join(td, "dedup_baseline.json")
            rep_file = os.path.join(td, "dup_report.json")
            now_s = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(time.time() - 300))
            init_base = {
                "last_full": now_s,
                "tff_ts": "2026-12-10 00:00:00",
                "ob_ts": "2026-12-12 10:00:00",
                "last_scan_at": now_s,
            }
            with open(base_file, "w", encoding="utf-8") as f:
                json.dump(init_base, f)

            # Case 1: ob_pit_in_progress=True, no real delta, within 1800s cooldown -> cooldown-skip, last_scan_at preserved
            with mock.patch.object(D, "BASELINE", base_file), \
                 mock.patch.object(D, "art_path", side_effect=lambda name: os.path.join(td, name)), \
                 mock.patch.object(D, "tff_latest_and_cids", return_value=("2026-12-10 00:00:00", set())), \
                 mock.patch.object(D, "ob_latest", return_value="2026-12-12 10:00:00"), \
                 mock.patch.object(D, "ob_pit_in_progress", return_value=True), \
                 mock.patch.object(D, "scan_channel") as m_scan, \
                 mock.patch.dict(os.environ, {"DEDUP_COOLDOWN_S": "1800", "DEDUP_FORCE": "", "DEDUP_FULL": ""}):
                D.patrol()
                m_scan.assert_not_called()
            rep = json.loads(Path(rep_file).read_text(encoding="utf-8"))
            self.assertEqual(rep["mode"], "cooldown-skip")
            saved_base = json.loads(Path(base_file).read_text(encoding="utf-8"))
            self.assertEqual(saved_base["last_scan_at"], now_s)

            # Case 2: real ob_ts change within cooldown -> MUST scan (never swallow real delta!)
            with mock.patch.object(D, "BASELINE", base_file), \
                 mock.patch.object(D, "art_path", side_effect=lambda name: os.path.join(td, name)), \
                 mock.patch.object(D, "tff_latest_and_cids", return_value=("2026-12-10 00:00:00", set())), \
                 mock.patch.object(D, "ob_latest", return_value="2026-12-12 14:00:00"), \
                 mock.patch.object(D, "ob_pit_in_progress", return_value=True), \
                 mock.patch.object(D, "canonical_mids", return_value=(set(), 0)), \
                 mock.patch.object(D, "ob_channels", return_value=["ob-cid-1"]), \
                 mock.patch.object(D, "scan_channel", return_value=([("Ep 1", "m1")], {})) as m_scan, \
                 mock.patch.object(D, "ntfy"), \
                 mock.patch.object(D.time, "sleep"), \
                 mock.patch.dict(os.environ, {"DEDUP_COOLDOWN_S": "1800", "DEDUP_FORCE": "", "DEDUP_FULL": ""}):
                D.patrol()
                m_scan.assert_called_once_with("ob-cid-1")
            saved_base2 = json.loads(Path(base_file).read_text(encoding="utf-8"))
            self.assertEqual(saved_base2["ob_ts"], "2026-12-12 14:00:00")
            self.assertGreaterEqual(
                calendar.timegm(time.strptime(saved_base2["last_scan_at"], "%Y-%m-%d %H:%M:%S")),
                calendar.timegm(time.strptime(now_s, "%Y-%m-%d %H:%M:%S")),
            )

            # Case 3: DEDUP_FORCE=1 bypasses cooldown
            with mock.patch.object(D, "BASELINE", base_file), \
                 mock.patch.object(D, "art_path", side_effect=lambda name: os.path.join(td, name)), \
                 mock.patch.object(D, "tff_latest_and_cids", return_value=("2026-12-10 00:00:00", set())), \
                 mock.patch.object(D, "ob_latest", return_value="2026-12-12 14:00:00"), \
                 mock.patch.object(D, "ob_pit_in_progress", return_value=True), \
                 mock.patch.object(D, "canonical_mids", return_value=(set(), 0)), \
                 mock.patch.object(D, "ob_channels", return_value=["ob-cid-1"]), \
                 mock.patch.object(D, "scan_channel", return_value=([("Ep 1", "m1")], {})) as m_scan, \
                 mock.patch.object(D, "ntfy"), \
                 mock.patch.object(D.time, "sleep"), \
                 mock.patch.dict(os.environ, {"DEDUP_COOLDOWN_S": "1800", "DEDUP_FORCE": "1", "DEDUP_FULL": ""}):
                D.patrol()
                m_scan.assert_called_once_with("ob-cid-1")

            # Case 4: delta-skip does NOT overwrite last_scan_at
            before_last_scan = json.loads(Path(base_file).read_text(encoding="utf-8"))["last_scan_at"]
            with mock.patch.object(D, "BASELINE", base_file), \
                 mock.patch.object(D, "art_path", side_effect=lambda name: os.path.join(td, name)), \
                 mock.patch.object(D, "tff_latest_and_cids", return_value=("2026-12-10 00:00:00", set())), \
                 mock.patch.object(D, "ob_latest", return_value="2026-12-12 14:00:00"), \
                 mock.patch.object(D, "ob_pit_in_progress", return_value=False), \
                 mock.patch.object(D, "scan_channel") as m_scan, \
                 mock.patch.dict(os.environ, {"DEDUP_COOLDOWN_S": "1800", "DEDUP_FORCE": "", "DEDUP_FULL": ""}):
                D.patrol()
                m_scan.assert_not_called()
            after_last_scan = json.loads(Path(base_file).read_text(encoding="utf-8"))["last_scan_at"]
            self.assertEqual(after_last_scan, before_last_scan)

    def test_ensure_channel_cover_falls_back_from_channelId_to_id(self):
        ch_no = [{"Id": "cid-x", "Name": "The Tim Ferriss Show #901-1000", "Thumb": ""}]
        ch_ok = [{"Id": "cid-x", "Name": "The Tim Ferriss Show #901-1000", "Thumb": "https://cdn/ok.jpg"}]
        calls = []

        def fake_req(method, url, **kw):
            calls.append(kw.get("data"))
            if "channelId" in (kw.get("data") or {}):
                return _Resp(200, '{"success":false}')
            return _Resp(200, '{"success":true}')

        with mock.patch.object(T, "channel_list", side_effect=[ch_no, ch_no, ch_ok]), \
             mock.patch.object(T, "req", side_effect=fake_req):
            ok = T.ensure_channel_cover("cid-x", "The Tim Ferriss Show #901-1000", pre_fid="fid-pre")
        self.assertTrue(ok)
        self.assertEqual(len(calls), 2)
        self.assertIn("channelId", calls[0])
        self.assertIn("id", calls[1])

    def test_workflow_hardening(self):
        sync_yml = (REPO / ".github/workflows/sync.yml").read_text(encoding="utf-8")
        self.assertIn('cron: "27 */4 * * *"', sync_yml)
        self.assertNotIn('cron: "57 * * * *"', sync_yml)
        self.assertIn("unittest discover -s tests", sync_yml)

        dedup_yml = (REPO / ".github/workflows/dedup.yml").read_text(encoding="utf-8")
        self.assertIn('cron: "15 2,14 * * *"', dedup_yml)
        self.assertNotIn("tff-keepalive", dedup_yml)
        self.assertIn('"tff-sync"', dedup_yml)

        ka_yml = (REPO / ".github/workflows/keepalive.yml").read_text(encoding="utf-8")
        self.assertIn("[skip ci]", ka_yml)
        self.assertIn("for i in 1 2 3", ka_yml)
        self.assertIn("exit 1", ka_yml)

    def test_is_processing_box_and_dedup_zombie_slot_guard(self):
        # 1) HTML badge parser accuracy (including title false-positive guard)
        self.assertTrue(T.is_processing_box(
            '<a class="rl-title" title="Ep 1"></a><span class="badge">正在处理</span>'
        ))
        self.assertTrue(T.is_processing_box(
            '<a class="rl-title" title="Ep 1"></a><div class="status">正在处理</div>'
        ))
        self.assertFalse(T.is_processing_box(
            '<a class="rl-title" title="Ep 1"></a><span class="badge">处理完成</span>'
        ))
        self.assertFalse(T.is_processing_box(
            '<a class="rl-title" title="Episode about 正在处理">Episode about 正在处理</a><span class="badge">处理完成</span>'
        ))
        self.assertTrue(T.is_processing_box(
            '<a class="rl-title" title="Episode about 处理完成">Episode about 处理完成</a><span class="badge">正在处理</span>'
        ))
        self.assertTrue(T.is_processing_box(
            '<a class="rl-title" title="Episode about 处理完成">Episode about 处理完成</a><div class="status">正在处理</div>'
        ))
        self.assertFalse(T.is_processing_box(
            '<a class="rl-title" title="Episode about 正在处理">Episode about 正在处理</a>'
        ))

        # 2) raw_list(with_status=True) + dedup_patrol NEVER deletes a '正在处理' item
        html_page = (
            '<div class="dragBox"><a class="rl-title" title="#900 Test Ep"></a>'
            '<div class="media_id" data="m-proc"></div><span class="badge">正在处理</span></div>'
            '<div class="dragBox"><a class="rl-title" title="#900 Test Ep"></a>'
            '<div class="media_id" data="m-done-1"></div><span class="badge">处理完成</span></div>'
            '<div class="dragBox"><a class="rl-title" title="#900 Test Ep"></a>'
            '<div class="media_id" data="m-done-2"></div><span class="badge">处理完成</span></div>'
        )
        deleted_mids = []
        with tempfile.TemporaryDirectory() as td:
            base_file = os.path.join(td, "dedup_baseline.json")
            rep_file = os.path.join(td, "dup_report.json")
            Path(base_file).write_text(json.dumps({"last_full": "2026-12-10 00:00:00"}), encoding="utf-8")

            def fake_req(method, url, **kw):
                if "page=0" in url and "sortby=0" in url:
                    return _Resp(200, html_page)
                return _Resp(200, "")

            with mock.patch.object(T, "req", side_effect=fake_req), \
                 mock.patch.object(T.time, "sleep"), \
                 mock.patch.object(D, "BASELINE", base_file), \
                 mock.patch.object(D, "art_path", side_effect=lambda name: os.path.join(td, name)), \
                 mock.patch.object(D, "DELETE_MODE", True), \
                 mock.patch.object(D, "tff_latest_and_cids", return_value=("2026-12-13 01:00:00", {"cid-900"})), \
                 mock.patch.object(D, "ob_latest", return_value="2026-12-12 00:00:00"), \
                 mock.patch.object(D, "ob_pit_in_progress", return_value=False), \
                 mock.patch.object(D, "tfs_channels", return_value=[(801, 900, "cid-900")]), \
                 mock.patch.object(D, "ob_channels", return_value=[]), \
                 mock.patch.object(D, "canonical_mids", return_value=(set(), 0)), \
                 mock.patch.object(D, "delete_media", side_effect=lambda m: deleted_mids.append(m) or True), \
                 mock.patch.object(D, "ntfy"), \
                 mock.patch.object(D.time, "sleep"), \
                 mock.patch.dict(os.environ, {"DEDUP_FULL": "0", "DEDUP_FORCE": "1"}):
                D.patrol()

            rep = json.loads(Path(rep_file).read_text(encoding="utf-8"))
            # Should keep m-done-1 (first non-processing copy), delete m-done-2, and NEVER delete m-proc
            self.assertEqual(deleted_mids, ["m-done-2"])
            self.assertNotIn("m-proc", deleted_mids)
            self.assertEqual(rep["skipped_processing"], 1)
            self.assertEqual(rep["deleted"], 1)
            # Because skipped_processing > 0, baseline tff_ts/ob_ts must NOT advance so next run revisits
            saved_b = json.loads(Path(base_file).read_text(encoding="utf-8"))
            self.assertNotEqual(saved_b.get("tff_ts"), "2026-12-13 01:00:00")

    def test_eudic_slots_v3_hardening(self):
        import eudic_slots as ES
        # 1) _put_state commits with [skip ci]
        captured = {}

        def fake_req(method, url, token, payload=None, timeout=40):
            captured["payload"] = payload
            return _Resp(200, "{}")

        with mock.patch.object(ES, "_req", side_effect=fake_req):
            ok, code = ES._put_state({"v": 1, "slots": []}, "sha0", "tok")
        self.assertTrue(ok)
        self.assertEqual(code, 200)
        self.assertIn("[skip ci]", captured["payload"]["message"])

        # 2) claim() degrades cleanly on non-409 PUT failure (no infinite tight loop)
        put_calls = []
        with mock.patch.object(ES, "_get_state", return_value=({"v": 1, "slots": []}, "sha1")), \
             mock.patch.object(ES, "_put_state", side_effect=lambda *a: put_calls.append(1) or (False, 422)), \
             mock.patch.object(ES.time, "sleep"):
            sid = ES.claim("tff", "m1", "tok", wait_min=5, ttl=300, poll_s=15)
        self.assertIsNone(sid)
        self.assertLessEqual(len(put_calls), 4)

        # 3) release() retries 409 up to 4 times and succeeds
        rel_puts = [(False, 409), (False, 409), (True, 200)]
        with mock.patch.object(ES, "_get_state", side_effect=lambda t: (
            {"v": 1, "slots": [{"slot": 1, "owner": "tff", "acct": "main", "exp": time.time() + 300}]}, "sha"
        )), \
             mock.patch.object(ES, "_put_state", side_effect=rel_puts), \
             mock.patch.object(ES.time, "sleep"):
            self.assertTrue(ES.release("tff", "t1", "tok", acct="main"))

        # 4) release() sweeps already-expired zombie slots on write
        rel_written = []
        with mock.patch.object(ES, "_get_state", return_value=(
            {"v": 1, "slots": [
                {"slot": 1, "owner": "tff", "acct": "main", "exp": time.time() + 300},
                {"slot": 2, "owner": "ob", "acct": "main", "exp": time.time() - 60},
            ]}, "sha"
        )), \
             mock.patch.object(ES, "_put_state", side_effect=lambda st, sha, tok: rel_written.append(json.loads(json.dumps(st))) or (True, 200)):
            self.assertTrue(ES.release("tff", "t1", "tok", acct="main"))
        self.assertEqual(rel_written[-1]["slots"], [])

        # 5) update_exp() anchors TTL with 409 retry
        upd_puts = [(False, 409), (True, 200)]
        saved_states = []

        def fake_put(st, sha, tok):
            saved_states.append(json.loads(json.dumps(st)))
            return upd_puts.pop(0)

        with mock.patch.object(ES, "_get_state", side_effect=lambda t: (
            {"v": 1, "slots": [{"slot": 2, "owner": "tff", "acct": "main", "exp": time.time() + 50}]}, "sha"
        )), \
             mock.patch.object(ES, "_put_state", side_effect=fake_put), \
             mock.patch.object(ES.time, "sleep"):
            self.assertTrue(ES.update_exp("tff", "t2", 420, "tok", acct="main"))
        self.assertGreaterEqual(saved_states[-1]["slots"][0]["exp"], int(time.time()) + 400)

    def test_shared_media_core_and_ntfy_delegation(self):
        import media_core as MC
        import ntfy as NTFY

        # 1) tfs_engine uses shared media_core & ntfy
        self.assertIs(T._MC, MC)
        self.assertIs(T._NTFY, NTFY)

        # 2) Anti-spoofing badge parser + edit page parser work cleanly via media_core
        self.assertFalse(MC.is_processing_box('<div class="dragBox"><a class="rl-title" title="正在处理特辑">正在处理特辑</a></div>'))
        self.assertTrue(MC.is_processing_box('<div class="dragBox"><span class="badge">正在处理</span></div>'))
        info = MC.parse_edit_page(
            '<input class="media_name" value="Ep 1">'
            '<textarea id="media_textarea">[00:01.00]hello&#xA;</textarea>'
            '<textarea class="add_channel_textarea_last">Great ep</textarea>'
            '<div class="ueditor_text"><p>Intro</p></div>'
            '<img class="channel_img_img_last" data-src="https://cdn/cover.jpg">'
            '<div class="text_add_img_last" data-fileid="fid-123"></div>'
        )
        self.assertEqual(info["title"], "Ep 1")
        self.assertEqual(info["lrc"], "[00:01.00]hello\n")
        self.assertEqual(info["desc"], "Great ep")
        self.assertEqual(info["intros"], "<p>Intro</p>")
        self.assertEqual(info["intros_html"], "<p>Intro</p>")
        self.assertEqual(info["thumb_fid"], "fid-123")
        self.assertEqual(info["thumb_fileid"], "fid-123")

        # 3) ntfy resolves primary/progress lanes, supports split_ntfy_url, and retries transient errors (0s, 2s, 5s)
        with mock.patch.dict(os.environ, {"NTFY_TOPIC": "primary-topic", "NTFY_PROGRESS_TOPIC": "prog-topic"}, clear=True):
            self.assertEqual(NTFY.resolve_lane_url(progress=False), "primary-topic")
            self.assertEqual(NTFY.resolve_lane_url(progress=True), "prog-topic")
            self.assertEqual(NTFY.split_ntfy_url("primary-topic"), ("https://ntfy.sh/", "primary-topic"))

        sleeps = []
        seq = iter([
            NTFY.requests.ConnectionError("reset"),
            _Resp(503, "busy"),
            _Resp(200, '{"id":"ok"}'),
        ])
        def fake_ntfy_post(url, **kw):
            self.assertEqual(kw.get("timeout"), 15)
            nxt = next(seq)
            if isinstance(nxt, Exception):
                raise nxt
            return nxt
        with mock.patch.object(NTFY.requests, "post", side_effect=fake_ntfy_post):
            ok = NTFY.send("t", "b", url="https://ntfy.sh/test-topic", sleep=lambda s: sleeps.append(s))
        self.assertTrue(ok)
        self.assertEqual(sleeps, [2, 5])

    def test_eudic_upload_compresses_oversized_thumb(self):
        import io as _io
        import random as _rnd
        from PIL import Image
        import media_core as MC

        rng = _rnd.Random(31)
        im = Image.frombytes("RGB", (1200, 1200), bytes(rng.getrandbits(8) for _ in range(1200 * 1200 * 3)))
        buf = _io.BytesIO()
        im.save(buf, "PNG")
        big_png = buf.getvalue()
        self.assertGreater(len(big_png), 2_097_152)

        seen = []
        with mock.patch.object(
            T,
            "req",
            side_effect=lambda m, u, **k: (seen.append(k["files"]["file"]), _Resp(200, '{"success":true,"fileId":"tfs-fid"}'))[1],
        ):
            fid = T.eudic_upload("thumb", "ep.png", big_png, "image/png")
        self.assertEqual(fid, "tfs-fid")
        fname, data, mime = seen[0]
        self.assertEqual(fname, "ep.jpg")
        self.assertEqual(mime, "image/jpeg")
        self.assertLessEqual(len(data), MC.MAX_THUMB_BYTES)

    def test_prep_audio_handles_non_utf8_ffmpeg_stderr(self):
        import subprocess as _sp
        import sys as _sys

        real_run = _sp.run
        probe_py = (
            "import sys; sys.stderr.buffer.write("
            "b'Metadata:\\n  comment: bad \\xc2\\x00 tag\\n  Duration: 00:45:12.34, start: 0.0\\n')"
        )

        def fake_run(cmd, *a, **kw):
            return real_run([_sys.executable, "-c", probe_py], *a, **kw)

        with tempfile.TemporaryDirectory() as td:
            conv = os.path.join(td, "ep1_32k.mp3")
            with open(conv, "wb") as f:
                f.write(b"\x00" * 20_000)
            with mock.patch.object(T, "_audio_tmp_dir", return_value=td), \
                 mock.patch.object(T, "ffpath", return_value="/usr/bin/ffmpeg"), \
                 mock.patch.object(_sp, "run", side_effect=fake_run):
                parts = T.prep_audio("https://example.com/a.mp3", "ep1")
        self.assertEqual(parts, [(conv, 0, 45 * 60 + 12)])

    def test_eudic_slots_v4_slots_state_and_main_fast_lane(self):
        import base64 as _b64
        import eudic_slots as ES

        calls = []

        def fake_req(method, url, token, payload=None, timeout=40):
            calls.append((method, url, payload))
            if method == "GET":
                body = {"v": 2, "acct": "main", "slots": [], "leases": [
                    {"lease_id": "L-ob-1", "owner": "ob", "acct": "main", "slots_reserved": 4, "exp": time.time() + 600}
                ]}
                return _Resp(200, json.dumps({"sha": "s1", "content": _b64.b64encode(json.dumps(body).encode()).decode()}))
            return _Resp(200, "{}")

        with mock.patch.object(ES, "_req", side_effect=fake_req):
            sid = ES.claim("tff", "ep1.mp3", "tok", wait_min=0, ttl=600)
        self.assertIsNotNone(sid)
        self.assertIn("/contents/slots/main.json?ref=slots-state", calls[0][1])
        self.assertIn("/contents/slots/main.json", calls[1][1])
        self.assertEqual(calls[1][2]["branch"], "slots-state")
        self.assertEqual(ES.lease_cap_for("main"), 4)
        self.assertEqual(ES.lease_cap_for("fleet6591"), 5)

    def test_html_unescape_norm_text_and_group_matching(self):
        import media_core as MC

        self.assertEqual(MC.norm_text("Sean Carroll&#39;s Mindscape"), MC.norm_text("Sean Carroll's Mindscape"))
        self.assertNotIn("39", MC.norm_text("Sean Carroll&#39;s"))

        old_grp = T.TFS_GROUP
        T.TFS_GROUP = "Tim's Show"
        updated_names = []
        bound = []

        def fake_req(method, url, **kw):
            if "UpdatePrivateChannel" in url:
                updated_names.append((kw.get("data") or {}).get("name"))
                return _Resp(200, '{"success":true}')
            if "AddChannelsToPrivateGroup" in url:
                bound.append(kw.get("data"))
                return _Resp(200, '{"success":true}')
            return _Resp(200, '{"success":true}')

        try:
            grp_html = {"Id": "g-esc", "Name": "Tim&#39;s Show", "TotalMediaCount": 0, "Thumb": ""}
            grp_ok = {"Id": "g-esc", "Name": "Tim&#39;s Show", "TotalMediaCount": 0, "Thumb": "https://cdn/ok.jpg"}
            with mock.patch.object(T, "req_json", side_effect=[
                {"channelList": {"UploadedChannels": [grp_html]}},
                {"channelList": {"UploadedChannels": [grp_ok]}},
            ]), \
                 mock.patch.object(T, "_upload_channel_cover", return_value="fid-1"), \
                 mock.patch.object(T, "channel_list", return_value=[{"Id": "c1", "Name": "The Tim Ferriss Show #001-100"}]), \
                 mock.patch.object(T, "req", side_effect=fake_req):
                T.ensure_group()
            self.assertEqual(updated_names, ["Tim's Show"])
            self.assertEqual(len(bound), 1)
        finally:
            T.TFS_GROUP = old_grp

    def test_audit_channel_sharding_disjoint_and_full_coverage(self):
        chans = [(i * 100 + 1, (i + 1) * 100, f"cid-{i}") for i in range(9)]

        # 2-shard partition: disjoint, union == 100% of 9 channels (5 + 4)
        s0 = T._shard_channels(chans, 0, 2)
        s1 = T._shard_channels(chans, 1, 2)
        self.assertEqual(len(s0), 5)
        self.assertEqual(len(s1), 4)
        self.assertEqual(set(s0) & set(s1), set())
        self.assertEqual(set(s0) | set(s1), set(chans))

        # 3-shard partition: disjoint, union == 100%
        parts3 = [T._shard_channels(chans, idx, 3) for idx in range(3)]
        flat3 = [c for p in parts3 for c in p]
        self.assertEqual(len(flat3), len(chans))
        self.assertEqual(set(flat3), set(chans))

        # Single-shard default backward compatibility
        self.assertEqual(T._shard_channels(chans, 0, 1), chans)

        # More shards than channels yields empty tail shards cleanly
        parts12 = [T._shard_channels(chans, idx, 12) for idx in range(12)]
        self.assertEqual(sum(len(p) for p in parts12), 9)
        self.assertEqual(parts12[11], [])

        # Env resolution & validation
        with mock.patch.dict(os.environ, {"AUDIT_SHARD_INDEX": "1", "AUDIT_SHARD_TOTAL": "2"}, clear=False):
            self.assertEqual(T._resolve_audit_shard(), (1, 2))
            self.assertEqual(T._resolve_audit_shard(0, 2), (0, 2))
        with mock.patch.dict(os.environ, {"AUDIT_SHARD_INDEX": "", "AUDIT_SHARD_TOTAL": ""}, clear=False):
            self.assertEqual(T._resolve_audit_shard(), (0, 1))
        with self.assertRaises(ValueError):
            T._resolve_audit_shard(0, 0)
        with self.assertRaises(ValueError):
            T._resolve_audit_shard(2, 2)
        with self.assertRaises(ValueError):
            T._resolve_audit_shard(-1, 2)

    def test_job_audit_sharded_and_single_report_and_stdout(self):
        import io as _io
        from contextlib import redirect_stdout

        all_chans = [
            (1, 100, "cid-0"),
            (101, 200, "cid-1"),
            (201, 300, "cid-2"),
        ]
        scan_map = {
            "cid-0": [
                ("#001 Clean", "aaaa1111-0000-0000-0000-000000000001", False),
                ("#002 Drift", "bbbb2222-0000-0000-0000-000000000002", True),
            ],
            "cid-1": [
                ("#101 VisTs", "cccc3333-0000-0000-0000-000000000003", False),
            ],
            "cid-2": [
                ("#201 Missing", "dddd4444-0000-0000-0000-000000000004", False),
            ],
        }
        pad = "x" * 3200
        page_map = {
            ("cid-0", "aaaa1111-0000-0000-0000-000000000001"): (200, "CLEAN" + pad),
            ("cid-0", "bbbb2222-0000-0000-0000-000000000002"): (200, "DRIFT" + pad),
            ("cid-1", "cccc3333-0000-0000-0000-000000000003"): (200, "VISTS" + pad),
            ("cid-2", "dddd4444-0000-0000-0000-000000000004"): (404, ""),
        }

        def fake_parse(txt):
            if txt.startswith("CLEAN"):
                return {"lrc": "\n".join(f"[00:0{i}.00]Line {i}" for i in range(6)), "desc": f"Ok {T.MARK}"}
            if txt.startswith("DRIFT"):
                return {"lrc": "[00:00.00]Short", "desc": "Missing marker"}
            return {"lrc": "[00:00.00]00:00 00:01\n[00:01.00]Hi", "desc": f"Ok {T.MARK}"}

        with tempfile.TemporaryDirectory() as td:
            Path(os.path.join(td, "rotate_cache.json")).write_text(json.dumps({
                "#001 Clean": {"lrc": "\n".join(f"[00:0{i}.00]Line {i}" for i in range(6))},
                "#002 Drift": {"lrc": "\n".join(f"[00:0{i}.00]Line {i}" for i in range(10))},
            }), encoding="utf-8")

            # Shard 0 of 2 -> channels cid-0 and cid-2; writes audit_shard_0.json
            buf0 = _io.StringIO()
            with mock.patch.object(T, "art_path", side_effect=lambda name: os.path.join(td, name)), \
                 mock.patch.object(T, "tfs_channels", return_value=all_chans), \
                 mock.patch.object(T, "_scan_channel_live", side_effect=lambda c: scan_map[c]), \
                 mock.patch.object(T, "get_edit_page", side_effect=lambda c, m: page_map[(c, m)]), \
                 mock.patch.object(T, "parse_edit_page", side_effect=fake_parse), \
                 mock.patch.object(T, "ntfy"), \
                 mock.patch.object(T.time, "sleep"), \
                 redirect_stdout(buf0):
                res0 = T.job_audit(shard_index=0, shard_total=2)

            p0 = Path(os.path.join(td, "audit_shard_0.json"))
            self.assertTrue(p0.exists())
            d0 = json.loads(p0.read_text(encoding="utf-8"))
            self.assertEqual(d0["shard"], {"index": 0, "total": 2})
            self.assertEqual(set(d0["channels"].keys()), {
                "The Tim Ferriss Show #001-100", "The Tim Ferriss Show #201-300"
            })
            self.assertEqual(d0["summary"]["counts"], {
                "missing": 1, "no_cover": 1, "lrc_drift": 1, "visible_ts": 0, "no_desc": 1,
            })
            self.assertFalse(d0["summary"]["truncated"])
            self.assertEqual(res0["summary"]["bad_total"], 4)
            out0 = buf0.getvalue()
            self.assertIn("audit[0/2] summary: checked=2/3 truncated=False bad=4", out0)
            self.assertIn("bbbb2222 | #002 Drift | want=10 got=1", out0)
            self.assertIn("dddd4444 | #201 Missing | http=404", out0)

            # Shard 1 of 2 -> channel cid-1; writes audit_shard_1.json
            buf1 = _io.StringIO()
            with mock.patch.object(T, "art_path", side_effect=lambda name: os.path.join(td, name)), \
                 mock.patch.object(T, "tfs_channels", return_value=all_chans), \
                 mock.patch.object(T, "_scan_channel_live", side_effect=lambda c: scan_map[c]), \
                 mock.patch.object(T, "get_edit_page", side_effect=lambda c, m: page_map[(c, m)]), \
                 mock.patch.object(T, "parse_edit_page", side_effect=fake_parse), \
                 mock.patch.object(T, "ntfy"), \
                 mock.patch.object(T.time, "sleep"), \
                 redirect_stdout(buf1):
                res1 = T.job_audit(shard_index=1, shard_total=2)

            p1 = Path(os.path.join(td, "audit_shard_1.json"))
            self.assertTrue(p1.exists())
            d1 = json.loads(p1.read_text(encoding="utf-8"))
            self.assertEqual(list(d1["channels"].keys()), ["The Tim Ferriss Show #101-200"])
            self.assertEqual(d1["summary"]["counts"]["visible_ts"], 1)
            self.assertEqual(d1["visible_ts"][0]["mid"], "cccc3333")
            self.assertEqual(res0["total_live"] + res1["total_live"], 4)

            # Default single shard (0/1) -> backward-compatible audit.json
            with mock.patch.object(T, "art_path", side_effect=lambda name: os.path.join(td, name)), \
                 mock.patch.object(T, "tfs_channels", return_value=all_chans), \
                 mock.patch.object(T, "_scan_channel_live", side_effect=lambda c: scan_map[c]), \
                 mock.patch.object(T, "get_edit_page", side_effect=lambda c, m: page_map[(c, m)]), \
                 mock.patch.object(T, "parse_edit_page", side_effect=fake_parse), \
                 mock.patch.object(T, "ntfy"), \
                 mock.patch.object(T.time, "sleep"), \
                 mock.patch.dict(os.environ, {"AUDIT_SHARD_INDEX": "", "AUDIT_SHARD_TOTAL": ""}, clear=False):
                res_all = T.job_audit()

            self.assertTrue(Path(os.path.join(td, "audit.json")).exists())
            self.assertEqual(res_all["total_live"], 4)
            self.assertEqual(res_all["checked"], 3)
            self.assertEqual(res_all["summary"]["bad_total"], 5)

    def test_audit_workflow_sharded_matrix_cache_and_artifact(self):
        yml = (REPO / ".github/workflows/audit.yml").read_text(encoding="utf-8")
        self.assertIn("fail-fast: false", yml)
        self.assertIn("shard: [0, 1]", yml)
        self.assertIn("timeout-minutes: 60", yml)
        self.assertIn("--shard-index ${{ matrix.shard }} --shard-total 2", yml)
        self.assertIn("actions/cache/save@v5", yml)
        self.assertIn("actions/upload-artifact@v4", yml)
        self.assertIn("retention-days: 14", yml)
        self.assertIn("state/audit_shard_${{ matrix.shard }}.json", yml)


if __name__ == "__main__":
    unittest.main()
