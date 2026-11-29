from __future__ import annotations

import contextlib
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest


PROJECT = Path(__file__).resolve().parents[1]
WORKER = """
from contextlib import contextmanager
from importlib import import_module
from pathlib import Path
import sys

module = import_module(sys.argv[1])
ready = Path(sys.argv[2])
real_lock = module.index_writer_lock

@contextmanager
def paused_lock(db):
    with real_lock(db):
        ready.touch()
        if not sys.stdin.readline():
            raise RuntimeError("Test did not release the writer")
        yield

module.index_writer_lock = paused_lock
raise SystemExit(module.main(sys.argv[3:]))
"""


class IndexWriterLockTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        corpus = root / "corpus"
        corpus.mkdir()
        old = corpus / "old.txt"
        old.write_text("An archivist recorded a bronze bell.", encoding="utf-8")
        (corpus / "kept.txt").write_text(
            "A traveller described a historic bridge.", encoding="utf-8"
        )
        self.db = root / "index.sqlite3"
        self.lock = root / "index.sqlite3.writer.lock"
        self.ready = root / "writer-ready"
        self.log = root / "index.log"
        self.index = [str(corpus), "--db", str(self.db), "--log", str(self.log)]
        self.prune = ["prune-missing-files", "--db", str(self.db)]
        self.assert_ok(self.run_command("build_index", self.index))
        old.unlink()
        self.assert_ok(self.run_command("taira_search", self.prune))
        self.confirm = [*self.prune, "--confirm-delete"]
        self.guard = ["hold-edition-index-lock", "--db", str(self.db)]

    def run_command(self, module, args):
        return subprocess.run(
            [sys.executable, "-X", "utf8", "-m", module, *args],
            cwd=PROJECT, capture_output=True, text=True, encoding="utf-8",
            timeout=15,
        )

    def assert_ok(self, result):
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    @contextlib.contextmanager
    def paused_writer(self, module, args):
        with subprocess.Popen(
            [sys.executable, "-X", "utf8", "-c", WORKER, module, str(self.ready), *args],
            cwd=PROJECT, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True, encoding="utf-8",
        ) as process:
            try:
                deadline = time.monotonic() + 15
                while not self.ready.exists():
                    if process.poll() is not None:
                        self.fail(process.communicate()[0])
                    if time.monotonic() >= deadline:
                        self.fail("Writer did not acquire the index lock")
                    time.sleep(0.02)
                yield process
            finally:
                if process.poll() is None:
                    process.kill()
                process.communicate(timeout=15)
                self.ready.unlink(missing_ok=True)

    def assert_busy(self, module, args):
        db_before = self.db.read_bytes()
        log_before = self.log.read_bytes()
        result = self.run_command(module, args)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn("Индекс занят другой операцией записи", result.stderr)
        self.assertEqual(self.db.read_bytes(), db_before)
        self.assertEqual(self.log.read_bytes(), log_before)
        return result

    def finish_writer(self, process):
        output, _ = process.communicate("continue\n", timeout=15)
        self.assertEqual(process.returncode, 0, output)

    @contextlib.contextmanager
    def edition_guard(self):
        output = self.db.with_name("guard-output.txt")
        with output.open("w", encoding="utf-8") as stream, subprocess.Popen(
            [sys.executable, "-X", "utf8", "-m", "taira_search", *self.guard],
            cwd=PROJECT, stdin=subprocess.PIPE, stdout=stream,
            stderr=subprocess.STDOUT, text=True, encoding="utf-8",
        ) as process:
            def expect(marker, count=1):
                deadline = time.monotonic() + 15
                while True:
                    lines = output.read_text(encoding="utf-8").splitlines()
                    if process.poll() is not None or time.monotonic() >= deadline:
                        self.fail(f"Guard did not report {marker}: {lines}")
                    if lines.count(marker) == count:
                        return
                    time.sleep(0.02)

            try:
                expect("INDEX_LOCK_ACQUIRED")
                yield process, expect
            finally:
                if process.poll() is None:
                    process.kill()
                process.wait(timeout=15)

    def test_active_writers_prevent_edition_start(self):
        for module, args in (("build_index", self.index), ("taira_search", self.confirm)):
            with self.subTest(module=module), self.paused_writer(module, args):
                result = self.assert_busy("taira_search", self.guard)
                self.assertNotIn("INDEX_LOCK_ACQUIRED", result.stdout)

    def test_edition_holds_lock_across_searches_and_releases_on_finish(self):
        with self.edition_guard() as (guard, expect):
            for i, term in enumerate(("bronze", "bridge"), 1):
                result = self.run_command(
                    "taira_search", ["search", "--db", str(self.db), "--query", term]
                )
                self.assert_ok(result)
                self.assertIn(term, result.stdout)
                self.assert_busy("build_index", self.index)
                self.assert_busy("taira_search", self.confirm)
                guard.stdin.write("status\n")
                guard.stdin.flush()
                expect("INDEX_LOCK_HELD", i)
            guard.communicate("finish\n", timeout=15)
            self.assertEqual(guard.returncode, 0)
        self.assertTrue(self.lock.is_file())
        self.assert_ok(self.run_command("taira_search", self.confirm))
        self.assert_ok(self.run_command("build_index", self.index))

    def test_edition_releases_lock_on_kill_or_controller_disconnect(self):
        for kill in (True, False):
            with self.subTest(kill=kill), self.edition_guard() as (guard, _):
                self.assert_busy("build_index", self.index)
                if kill:
                    guard.kill()
                else:
                    guard.stdin.close()
                self.assertNotEqual(guard.wait(timeout=15), 0)
            self.assertTrue(self.lock.is_file())
            self.assert_ok(self.run_command("build_index", self.index))

    def test_parallel_indexers_cover_regular_rebuild_and_targeted_modes(self):
        with self.paused_writer("build_index", self.index) as owner:
            for mode in ([], ["--rebuild"], ["--only-file", "kept.txt"]):
                with self.subTest(mode=mode):
                    self.assert_busy("build_index", [*self.index, *mode])
            self.assert_ok(self.run_command("build_index", [*self.index, "--scan-only"]))
            self.finish_writer(owner)

    def test_indexing_blocks_confirmed_cleanup(self):
        with self.paused_writer("build_index", [*self.index, "--rebuild"]) as owner:
            self.assert_busy("taira_search", self.confirm)
            self.finish_writer(owner)

    def test_cleanup_blocks_indexing_and_second_cleanup(self):
        with self.paused_writer("taira_search", self.confirm) as owner:
            self.assert_busy("taira_search", self.confirm)
            self.assert_busy("build_index", self.index)
            self.finish_writer(owner)

    def test_killed_writer_releases_lock_and_operations_run_sequentially(self):
        with self.paused_writer("build_index", self.index) as owner:
            self.assert_busy("taira_search", self.confirm)
            owner.kill()
            owner.communicate(timeout=15)
            self.assertNotEqual(owner.returncode, 0)
        self.assertTrue(self.lock.is_file())
        self.assert_ok(self.run_command("taira_search", self.confirm))
        self.assert_ok(self.run_command("build_index", [*self.index, "--only-file", "kept.txt"]))
        with contextlib.closing(sqlite3.connect(self.db)) as connection:
            self.assertEqual(
                connection.execute("SELECT relative_path FROM files").fetchall(),
                [("kept.txt",)],
            )
        self.assertTrue(self.lock.is_file())
