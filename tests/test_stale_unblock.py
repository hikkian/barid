"""BARIDFIX3: expired leases past stale_unblock_minutes stop blocking quiet/noisy/resource, while lane stays held."""
import datetime as dt
import importlib.util
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RB = ROOT / "skills" / "barid" / "scripts" / "barid.py"


class StaleUnblockTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.board = Path(self.tmp.name) / ".barid" / "board.json"
        self.board.parent.mkdir()
        spec = importlib.util.spec_from_file_location("stale_unblock_barid", RB)
        self.rb = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = self.rb
        spec.loader.exec_module(self.rb)
        d = self.rb.new_board("test", [("a", "Lane A"), ("b", "Lane B")])
        d["resources"] = {"gpu": {"label": "GPU", "exclusive": True}}
        self.rb.save(self.board, d)

    def _add(self, iid, lane, **kw):
        item = {"id": iid, "lane": lane, "title": iid, "text": "work", **kw}
        self.rb.mutate(self.board, lambda d: self.rb.op_add(d, self.rb.HUMAN, item))

    def _set_lease_offset(self, iid, minutes_from_now):
        until = (self.rb.now_dt() + dt.timedelta(minutes=minutes_from_now)).isoformat()
        def _upd(d):
            it = self.rb.get_item(d, iid)
            it["claim"]["lease_until"] = until
        self.rb.mutate(self.board, _upd)

    def test_stale_over_threshold_unblocks_quiet_and_resource_but_keeps_lane(self):
        self._add("A1", "a", quiet=True, uses=["gpu"])
        self._add("B1", "b", noisy=True, uses=["gpu"])
        self._add("A2", "a")
        self.rb.claim_task(self.board, self.rb.Actor("agent", "sess-a"), "A1")
        # Expire lease 45 minutes ago (past default 30-minute threshold)
        self._set_lease_offset("A1", -45)

        d = self.rb.load(self.board)
        comp = {c["id"]: c for c in self.rb.compute(d)}
        self.assertTrue(comp["A1"]["stale_unblocked"])
        # B1 is no longer blocked by quiet or gpu from A1
        self.assertEqual(comp["B1"]["state"], "ready")
        self.assertEqual(comp["B1"]["conflicts"], [])
        # A2 in the same lane is still blocked by lane
        self.assertEqual(comp["A2"]["state"], "blocked")
        self.assertEqual(comp["A2"]["conflicts"][0]["why"], "lane")

        # Claiming B1 succeeds without --force
        self.rb.claim_task(self.board, self.rb.Actor("agent", "sess-b"), "B1")
        self.assertEqual(self.rb.get_item(self.rb.load(self.board), "B1")["status"], "running")

    def test_live_and_recently_expired_lease_still_blocks(self):
        self._add("A1", "a", quiet=True, uses=["gpu"])
        self._add("B1", "b", noisy=True, uses=["gpu"])
        self.rb.claim_task(self.board, self.rb.Actor("agent", "sess-a"), "A1")

        # Live lease blocks
        comp = {c["id"]: c for c in self.rb.compute(self.rb.load(self.board))}
        self.assertEqual(comp["B1"]["state"], "blocked")

        # Expired only 10 minutes ago (< 30 min threshold): still blocks
        self._set_lease_offset("A1", -10)
        comp = {c["id"]: c for c in self.rb.compute(self.rb.load(self.board))}
        self.assertFalse(comp["A1"]["stale_unblocked"])
        self.assertEqual(comp["B1"]["state"], "blocked")
        with self.assertRaises(self.rb.RBError):
            self.rb.claim_task(self.board, self.rb.Actor("agent", "sess-b"), "B1")

    def test_heartbeat_restores_block(self):
        self._add("A1", "a", quiet=True, uses=["gpu"])
        self._add("B1", "b", noisy=True, uses=["gpu"])
        self.rb.claim_task(self.board, self.rb.Actor("agent", "sess-a"), "A1")
        self._set_lease_offset("A1", -60)
        comp = {c["id"]: c for c in self.rb.compute(self.rb.load(self.board))}
        self.assertEqual(comp["B1"]["state"], "ready")

        # Heartbeat renews lease -> block returns
        self.rb.mutate(self.board, lambda d: self.rb.op_heartbeat(d, self.rb.Actor("agent", "sess-a"), "A1"))
        comp = {c["id"]: c for c in self.rb.compute(self.rb.load(self.board))}
        self.assertFalse(comp["A1"]["stale_unblocked"])
        self.assertEqual(comp["B1"]["state"], "blocked")

    def test_list_digest_and_stale_lease_event_no_duplicates(self):
        self._add("A1", "a", quiet=True)
        self.rb.claim_task(self.board, self.rb.Actor("agent", "sess-old"), "A1")
        self._set_lease_offset("A1", -45)

        p_list = subprocess.run([sys.executable, str(RB), "--board", str(self.board), "list"],
                                capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(p_list.returncode, 0, p_list.stderr)
        self.assertIn("stale, не блокирует", p_list.stdout)

        p_dig1 = subprocess.run([sys.executable, str(RB), "--board", str(self.board), "digest"],
                                capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(p_dig1.returncode, 0, p_dig1.stderr)
        self.assertIn("stale, не блокирует", p_dig1.stdout)
        self.assertIn("карточка A1, сессия sess-old, аренда истекла в ", p_dig1.stdout)

        # Second digest does not duplicate the stale-lease event
        subprocess.run([sys.executable, str(RB), "--board", str(self.board), "digest"],
                       capture_output=True, text=True, encoding="utf-8")
        events = [e for e in self.rb.load(self.board)["events"] if e.get("action") == "stale-lease"]
        self.assertEqual(len(events), 1)
        self.assertIn("карточка A1, сессия sess-old, аренда истекла в ", events[0]["detail"])


if __name__ == "__main__":
    unittest.main()
