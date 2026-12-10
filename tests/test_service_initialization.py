"""Initialize checkpoint storage before publishing a run; never execute it."""

import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from local_factory.service import get_run, setup_project, start_run


class ServiceInitializationTests(unittest.TestCase):
    def test_start_initializes_wal_before_exposing_run_without_executing_graph(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "project"
            setup_project(root, "A bounded requirement", demo=True)
            database = root / ".factory/state/checkpoints.sqlite"
            self.assertFalse(database.exists())
            with patch("local_factory.agents.make_worker") as worker:
                run_id = start_run(root, "One bounded task", worker="demo")
                worker.assert_not_called()
            with sqlite3.connect(database) as connection:
                self.assertEqual("wal", connection.execute("PRAGMA journal_mode").fetchone()[0])
                self.assertEqual(0, connection.execute("SELECT count(*) FROM checkpoints").fetchone()[0])
                self.assertEqual(0, connection.execute("SELECT count(*) FROM writes").fetchone()[0])
            state = get_run(root, run_id)
            self.assertEqual("queued", state["status"])
            self.assertFalse(state["active"])
            self.assertFalse(state["pending"])
            self.assertEqual(["created"], [item["kind"] for item in state["activity"]])
            self.assertFalse(state["approval"])


if __name__ == "__main__":
    unittest.main()
