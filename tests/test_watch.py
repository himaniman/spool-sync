"""MQTT watcher state machine: python -m unittest discover -s tests"""
import unittest
from pathlib import Path

from spool_sync.watch import Watcher

SERIAL = "PRINTER1"
GREY = {"id": 1, "filamentName": "PLA Lite", "color": "#8C8B8CFF", "inPrinter": True, "devId": SERIAL}


def w():
    return Watcher(Path("nonexistent"), tg=None)


class WatchTest(unittest.TestCase):
    def test_local_print_finish_reminds_once(self):
        x = w()
        full = {"gcode_state": "RUNNING", "print_type": "local", "task_id": "0",
                "subtask_name": "grin tank hp.gcode.3mf", "mc_percent": 98}
        self.assertIsNone(x.on_report(SERIAL, full, lambda: [GREY]))
        text = x.on_report(SERIAL, {"gcode_state": "FINISH", "mc_percent": 100}, lambda: [GREY])  # delta only
        self.assertIn("«grin tank hp» с флешки закончилась", text)
        self.assertIn("PLA Lite серая", text)
        self.assertIsNone(x.on_report(SERIAL, {"gcode_state": "FINISH"}, lambda: [GREY]))

    def test_local_print_failed_says_percent(self):
        x = w()
        x.on_report(SERIAL, {"gcode_state": "RUNNING", "print_type": "local", "task_id": "0",
                             "subtask_name": "x.gcode.3mf", "mc_percent": 37})
        self.assertIn("остановлена на 37 %", x.on_report(SERIAL, {"gcode_state": "FAILED"}, lambda: []))

    def test_cloud_print_is_left_to_sync(self):
        x = w()
        x.on_report(SERIAL, {"gcode_state": "RUNNING", "print_type": "cloud", "task_id": "1437818303",
                             "subtask_name": "павук"})
        self.assertIsNone(x.on_report(SERIAL, {"gcode_state": "FINISH"}, lambda: [GREY]))

    def test_finish_seen_first_after_connect_is_quiet(self):
        x = w()
        self.assertIsNone(x.on_report(SERIAL, {"gcode_state": "FINISH", "print_type": "local", "task_id": "0"}))

    def test_external_slot_and_print_state_changes_are_journaled(self):
        seen = []
        x = Watcher(Path("nonexistent"), tg=None, on_event=lambda *e: seen.append(e))
        tray = {"id": "254", "tray_type": "PLA", "remain": 0, "tray_weight": "0"}
        x.on_report(SERIAL, {"gcode_state": "IDLE", "vt_tray": tray})
        x.on_report(SERIAL, {"vt_tray": dict(tray)})  # unchanged: nothing
        x.on_report(SERIAL, {"vt_tray": {**tray, "tray_type": "ASA"}, "gcode_state": "PREPARE",
                             "print_type": "cloud", "task_id": "7", "subtask_name": "pot"})
        self.assertEqual([k for _, k, _ in seen], ["vt_tray", "gcode_state", "vt_tray", "gcode_state"])
        self.assertEqual(seen[2][2], "tray_type 'PLA'→'ASA'")
        self.assertEqual(seen[3][2], "IDLE→PREPARE cloud task 7 pot")

    def test_a_failing_journal_does_not_break_the_reminder(self):
        def boom(*_):
            raise RuntimeError("db")
        x = Watcher(Path("nonexistent"), tg=None, on_event=boom)
        x.on_report(SERIAL, {"gcode_state": "RUNNING", "print_type": "local", "task_id": "0",
                             "subtask_name": "a.gcode.3mf", "vt_tray": {"remain": 0}})
        self.assertIn("«a» с флешки закончилась", x.on_report(SERIAL, {"gcode_state": "FINISH"}, lambda: []))


if __name__ == "__main__":
    unittest.main()
