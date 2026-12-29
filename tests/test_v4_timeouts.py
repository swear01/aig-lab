from collections import Counter
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from harness.v4.timeouts import annotate, snapshot, sustained


class Audit(unittest.TestCase):
    def test_burst(self):
        counts = Counter({1: 8, 2: 5, 4: 12})
        limits = dict(per_minute=5, consecutive_minutes=2)
        self.assertTrue(sustained(counts, 2, limits))
        self.assertFalse(sustained(counts, 4, limits))

    def test_read_only_join(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "pool-hosts.json").write_text('[{"prefix":"r","pool":"p"}]')
            (root / "p").mkdir()
            task = "p-t01-1-1"
            (root / "log").write_text(f"2026-01-01 11:12:13,000 WARNING {task}: BackendError('POST /exec/fff/start: timed out')\n")
            (root / "api").write_text('"POST /v1.41/exec/fff/start HTTP/1.1" 200 0 "" ""\n')
            with closing(sqlite3.connect(root / "state.db")) as db, db:
                db.execute("CREATE TABLE tasks(id,state,cpu,oom)")
                db.execute("CREATE TABLE jobs(task,key,state,exit)")
                db.execute("INSERT INTO tasks VALUES(?,?,?,?)", (task,"closed",1.5,0))
                db.execute("INSERT INTO jobs VALUES(?,?,?,?)", (task,"unique","done",0))
            (root / "p" / (task+".jsonl")).write_text('{"type":"tool","result":"BackendError private"}\n{"type":"result"}\n')
            data = annotate(root, snapshot(root, root / "api"))
            row = data["tasks"][task]
            self.assertEqual(row["timeouts"][0]["http"], {"200": 1})
            self.assertEqual(row["events"]["flags"], {"suspect": 1})
            self.assertNotIn("private", json.dumps(data))

    def test_missing_and_partial(self):
        from unittest.mock import patch
        from harness.v4.timeouts import watch
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            log = root / "log"
            log.write_text("other timed out\ninvalid ERROR line\n2026-01-01 11:12:13,000 WARNING p.x: BackendError('POST /exec/fff/start: timed out')\n2026-01-01 11:12:")
            (root / "pool-hosts.json").write_text("[]")
            with closing(sqlite3.connect(root / "state.db")) as db, db:
                db.execute("CREATE TABLE tasks(id,state,cpu,oom)")
                db.execute("CREATE TABLE jobs(task,key,state,exit)")
            row = annotate(root, snapshot(root, log))["tasks"]["p.x"]
            self.assertIsNone(row["state"])
            self.assertFalse(row["events"]["complete"])

            def finish(*args):
                with log.open("a") as out:
                    out.write("14,000 ERROR failure\n")

            with patch("harness.v4.timeouts.time.time", return_value=0), patch(
                "harness.v4.timeouts.select.select", side_effect=finish):
                with patch("builtins.print") as output:
                    watch(log, dict(per_minute=5, consecutive_minutes=2))
                    output.assert_called_once_with("broker error")
