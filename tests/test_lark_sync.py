"""Offline regression tests: python3 tests/test_lark_sync.py"""
import fcntl
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "core"))
import agent_inbox as inbox
from lark_sync import LarkReader, QuotaExceeded


def page(start, end, token=""):
    return {"messages": [
        {"message_id": f"om_{i}", "chat_id": "oc_test", "sender": {"id": "ou_other"},
         "create_time": "1797218000000", "content": "test",
         "mentions": [{"id": "ou_bot"}] if i == 0 else []}
        for i in range(start, end)
    ], "has_more": bool(token), "page_token": token}


class SyncTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        def use(mock):
            self.addCleanup(mock.stop)
            return mock.start()
        use(patch.multiple(inbox, INBOX_DIR=root, INBOX_PATH=root/"inbox.jsonl",
                           STATE_PATH=root/"state.json", LOCK_PATH=root/".lock", CONFIG_PATH=root/"config.json"))
        use(patch.object(inbox, "_notify_new_messages"))
        use(patch.object(inbox.inbox_profile, "profile", return_value={"assistant_name": "bot"}))
        self.clock = use(patch.object(inbox.time, "time", return_value=1797218100))
        store = inbox.inbox_store
        init, connect = store.init_db, store.connect_db
        use(patch.multiple(store, INBOX_DIR=root, LEGACY_JSONL_PATH=inbox.INBOX_PATH,
                           init_db=lambda: init(root / "inbox.db"),
                           connect_db=lambda db_path=root / "inbox.db": connect(db_path)))
        self.write = use(patch.object(store, "upsert_messages", wraps=store.upsert_messages))
        self.request = use(patch.object(LarkReader, "request"))
        self.cfg = {"lark": {"chats": [{"chat_id": "oc_test"}], "self_bot_ids": ["ou_bot"],
                            "external_bot_replies": True, "self_open_id": "ou_me"}}

        inbox._save_state_unlocked({"lark_seen": {"chat:oc_test": []},
                                    "health": {"lark": {"updated_ts": self.clock.return_value - 300}}})

    def run_poll(self):
        return inbox.poll_lark_once(self.cfg, inbox.SyncMode.SCHEDULED)

    def state(self):
        return inbox._load_state_unlocked()["lark_sync"]

    def test_pause(self):
        self.cfg["lark"]["enabled"] = False
        self.assertEqual(self.run_poll(), (0, []))
        self.request.assert_not_called()

    def test_multi_page_duplicate_mention_and_replay(self):
        self.request.side_effect = [page(0, 50, "next"), page(49, 73)]
        self.assertEqual(self.run_poll(), (73, []))
        rows = inbox._load_inbox_unlocked()
        self.assertTrue(rows[0]["watcher_done"])
        self.assertFalse(rows[0]["acked"])
        self.assertIn("--page-token", self.request.call_args.args)
        self.request.side_effect = [page(0, 73)]
        self.assertEqual(inbox.poll_lark_once(self.cfg), (0, []))
        self.assertEqual(len(inbox._load_inbox_unlocked()), 73)

    def test_failure_preserves_cursor_and_retries(self):
        self.request.side_effect = [page(0, 1, "next"), RuntimeError("offline")]
        self.assertTrue(self.run_poll()[1])
        prior = self.state()["through"]["chat:oc_test"]
        self.assertLess(prior, self.clock.return_value)
        self.clock.return_value += 180
        self.request.side_effect = [{"items": [], "has_more": False}, page(0, 2)]
        self.assertEqual(self.run_poll(), (2, []))
        self.assertEqual(self.state()["through"]["chat:oc_test"], self.clock.return_value)

    def test_db_failure(self):
        self.request.return_value = page(0, 2)
        before = inbox._load_state_unlocked()
        self.write.side_effect = RuntimeError("disk full")
        with self.assertRaises(RuntimeError):
            self.run_poll()
        self.assertLess(self.state()["through"]["chat:oc_test"], self.clock.return_value)
        self.assertEqual(inbox._load_state_unlocked()["lark_seen"], before["lark_seen"])
        self.assertEqual(self.state()["through"], {"chat:oc_test": before["health"]["lark"]["updated_ts"]})

    def test_quota_blocks_until_next_month(self):
        self.request.side_effect = QuotaExceeded()
        self.assertTrue(self.run_poll()[1])
        self.assertTrue(self.run_poll()[1])
        self.assertEqual(self.request.call_count, 1)
        self.clock.return_value += 31*86400
        self.request.side_effect = [page(0, 2)]
        self.assertEqual(self.run_poll(), (2, []))

    def test_missing_search_hit_healed_by_history(self):
        self.request.side_effect = [page(0, 0), {"items": [], "has_more": False}, page(0, 1)]
        self.run_poll()
        old = self.state()["through"]
        self.clock.return_value += 180
        self.assertEqual(self.run_poll(), (0, []))
        self.assertEqual(self.state()["through"], old)
        self.clock.return_value += 3600
        self.assertEqual(self.run_poll(), (1, []))

    def test_private_cache_and_unresolved_fallback(self):
        self.cfg["lark"]["users"] = [{"open_id": "ou_a"}, {"open_id": "ou_b"}]
        self.request.side_effect = [{"p2p_chats": [
            {"chatter_id1": "ou_me", "chatter_id2": "ou_a", "chat_id": "oc_a"}]},
            page(0, 0), page(0, 0), page(0, 0),
            {"items": [{"id": "om_1", "meta_data": {"chat_id": "oc_a"}}], "has_more": False},
            page(0, 0)]
        self.assertEqual(self.run_poll(), (0, []))
        self.assertIn("--user-id", self.request.call_args.args)
        self.clock.return_value += 180
        self.assertEqual(self.run_poll(), (0, []))
        self.assertIn("oc_a", self.request.call_args.args)
        self.assertEqual(self.request.call_count, 6)

    def test_repeated_token_cannot_commit(self):
        self.request.side_effect = [page(0, 1, "x"), page(1, 2, "x")]
        self.assertTrue(self.run_poll()[1])
        self.assertEqual(self.state()["retry"], ["chat:oc_test"])


    def test_initial_baseline_and_legacy_interval(self):
        inbox.STATE_PATH.unlink()
        self.cfg["lark"]["poll_interval_sec"] = 12
        self.request.side_effect = [page(0, 3), {"items": [], "has_more": False}, page(0, 4)]
        self.assertEqual(self.run_poll(), (0, []))
        self.clock.return_value += 180
        self.assertEqual(self.run_poll(), (0, []))
        self.assertIn("/open-apis/im/v1/messages/search", self.request.call_args.args)
        self.assertEqual(inbox.poll_lark_once(self.cfg), (1, []))
        self.assertEqual(inbox._load_inbox_unlocked()[0]["uid"], "lark:om_3")

    def test_ws_and_history_race(self):
        event = {"chat_type": "group", "chat_id": "oc_test", "message_id": "om_1",
                 "sender_id": "ou_other", "content": "test"}

        def during_fetch(*args):
            self.assertEqual(inbox.ingest_lark_ws_event(event, self.cfg), 1)
            return page(1, 3)

        self.request.side_effect = during_fetch
        self.assertEqual(self.run_poll(), (1, []))
        self.assertEqual(inbox.ingest_lark_ws_event(dict(event, message_id="om_2"), self.cfg), 0)
        self.assertEqual(len(inbox._load_inbox_unlocked()), 2)
        self.assertEqual(len(inbox.inbox_store.get_messages_by_uids(["lark:om_1", "lark:om_2"])), 2)

    def test_concurrent_manual_sync(self):
        with (inbox.INBOX_DIR / ".lark-poll.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertTrue(inbox.poll_lark_once(self.cfg)[1])
        self.request.assert_not_called()

    def test_search_permission_error_does_not_advance(self):
        self.request.side_effect = [page(0, 0), RuntimeError("permission denied")]
        self.run_poll()
        before = self.state()["through"]
        self.clock.return_value += 180
        self.assertTrue(self.run_poll()[1])
        self.assertEqual(before, self.state()["through"])
        self.assertEqual(self.request.call_count, 2)

    def test_previous_day_is_not_fresh(self):
        self.assertLess(inbox.message_time({"create_time": "2026-12-12 18:35"}),
                        self.clock.return_value - 86400)


class ReaderTest(unittest.TestCase):
    @patch("lark_sync.subprocess.run")
    def test_quota_response(self, run):
        run.return_value = subprocess.CompletedProcess([], 1, "", '{"error":{"code":99991403}}')
        with self.assertRaises(QuotaExceeded):
            LarkReader({}, {}).request("im")

    @patch("lark_sync.subprocess.run")
    def test_idle_batch(self, run):
        run.return_value = subprocess.CompletedProcess([], 0, '{"ok":true,"data":{"items":[],"has_more":false}}', "")
        reader = LarkReader({}, {})
        chats = {f"oc_{i}": f"chat:oc_{i}" for i in range(37)}
        self.assertEqual(reader.changed(chats, {}, 1000, 1600), set())
        self.assertEqual(reader.calls, 1)
        self.assertEqual(run.call_count, 1)

    @patch("lark_sync.subprocess.run")
    def test_cross_chat_rejected(self, run):
        run.return_value = subprocess.CompletedProcess([], 0,
            '{"ok":true,"data":{"messages":[{"chat_id":"oc_x","message_id":"om_0"}],"has_more":false}}', "")
        with self.assertRaisesRegex(RuntimeError, "unexpected chat"):
            LarkReader({}, {}).history(["--chat-id", "oc_y"], 1000, 1600)


if __name__ == "__main__":
    unittest.main()
