"""clear_queue entries popped by this round must not be resurrected by its own save."""
import unittest
import tests  # noqa: F401  # in-memory store
from travian import store
from travian.modules import farm_list as module


def _cq():
    return store.load()["automations"]["farm_list"]["rules"].get("clear_queue") or {}


class ClearQueueSaveMergeTests(unittest.TestCase):
    def _seed(self, queue):
        def m(data):
            data.setdefault("automations", {}).setdefault("farm_list", {})["rules"] = {"clear_queue": dict(queue)}
        store.update(m)

    def test_popped_entry_stays_popped(self):
        self._seed({"707:1:1": {"queued_at": 100.0, "attempted_at": 0}, "707:2:2": {"queued_at": 100.0, "attempted_at": 0}})
        state = {"clear_queue": dict(_cq()), "_round_started_at": 200.0}
        state["clear_queue"].pop("707:1:1")
        module._save_rules_now(state)
        self.assertEqual(set(_cq()), {"707:2:2"})
        self.assertNotIn("_round_started_at", store.load()["automations"]["farm_list"]["rules"])

    def test_entry_queued_by_other_writer_after_snapshot_is_kept(self):
        self._seed({"707:1:1": {"queued_at": 100.0, "attempted_at": 0}})
        state = {"clear_queue": {}, "_round_started_at": 200.0}
        self._seed({"707:1:1": {"queued_at": 100.0, "attempted_at": 0}, "707:3:3": {"queued_at": 300.0, "attempted_at": 0}})
        module._save_rules_now(state)
        self.assertEqual(set(_cq()), {"707:3:3"})


if __name__ == "__main__":
    unittest.main()
