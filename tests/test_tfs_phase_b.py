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


if __name__ == "__main__":
    unittest.main()
