"""Offline checks for starting the pipeline at a user-supplied CSV."""

import csv
import json
import os
import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import domain_limits
import limited_collection
import oa_collect
import oa_download
import pubmed_fetch
import runner
from oa_sources import Access


class CsvEntryTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.csv = self.root / "input.csv"
        self.archive = self.root / "archive"
        self.start = ["--csv", str(self.csv), "--sources-dir", str(self.archive)]
        patches = ExitStack()
        self.addCleanup(patches.close)
        patches.enter_context(patch.object(oa_download, "WORKSPACE", self.root))
        patches.enter_context(patch.object(oa_collect, "WORKSPACE", self.root))
        patches.enter_context(patch.object(pubmed_fetch, "fetch_pubmed", side_effect=AssertionError("PubMed called")))
        self.chrome = patches.enter_context(patch.object(oa_collect, "collect_remaining", return_value=(None, {})))

    def test_directory_lock_rejects_overlap_and_releases_after_error(self):
        with self.assertRaises(InterruptedError):
            with limited_collection.directory_lock(self.root):
                with self.assertRaisesRegex(RuntimeError, "已有运行中的实例"):
                    with limited_collection.directory_lock(self.root):
                        self.fail("Second lock acquired")
                raise InterruptedError
        with limited_collection.directory_lock(self.root):
            pass

    def run_dir(self):
        directory, = (self.root / "runs").iterdir()
        return directory

    def test_stage_two_preserves_nonconsecutive_serials_on_resume(self):
        self.csv.write_text("serial_no,title,doi\n261,Sample,10.1158/ccr-24-1690\n", encoding="utf-8-sig")
        original = self.csv.read_bytes()
        self.chrome.side_effect = [KeyboardInterrupt(), (None, {})]
        with patch.object(oa_download, "find_openalex", return_value={"10.1158/ccr-24-1690": Access("no")}) as search:
            self.assertEqual(runner.main([*self.start, "--start-module", "2", "--institution", "szu"]), 130)
            run = self.run_dir()
            self.assertEqual(self.csv.read_bytes(), original)
            self.assertEqual((run / pubmed_fetch.DEFAULT_OUTPUT).read_bytes(), original)
            self.assertEqual(self.chrome.call_args.args[0], run / oa_download.MISSING_CSV_NAME)
            self.csv.unlink()
            self.assertEqual(runner.main(["--resume", str(run)]), 0)
            search.assert_called_once()
            self.assertEqual(self.chrome.call_args.kwargs["institution"], "szu")
            self.assertEqual(self.chrome.call_count, 2)

    def test_default_csv_entry_numbers_rows_only_in_snapshot(self):
        self.csv.write_text("title,doi\nOne,10.1234/one\n\nTwo,10.1234/two\n")
        with patch.object(oa_download, "find_openalex", return_value={"10.1234/one": Access(), "10.1234/two": Access()}):
            self.assertEqual(runner.main(self.start), 0)
        with self.chrome.call_args.args[0].open(encoding="utf-8-sig") as file:
            self.assertEqual([r["serial_no"] for r in csv.DictReader(file)], ["1", "2"])
        self.assertNotIn("serial_no", self.csv.read_text())
        self.assertEqual(self.chrome.call_args.kwargs["institution"], "fudan")

    def test_stage_three_never_restarts_upstream(self):
        self.csv.write_text("serial_no,title,doi\n34,Example,10.1234/demo\n")
        with patch.object(oa_download, "download_open_access", side_effect=AssertionError("stage 2 called")):
            self.assertEqual(runner.main([*self.start, "--start-module", "3"]), 0)
            run = self.run_dir()
            self.assertEqual(self.chrome.call_args.kwargs["policy"].path, domain_limits.DEFAULT_POLICY)
            self.assertEqual(json.loads((run / "run.json").read_text())["domain_limits"]["path"],
                             str(domain_limits.DEFAULT_POLICY))
            snapshot = run / oa_download.MISSING_CSV_NAME
            self.assertEqual(snapshot.read_bytes(), self.csv.read_bytes())
            self.assertEqual(self.chrome.call_args.args[0], snapshot)
            self.assertEqual(self.chrome.call_args.kwargs["output"], run / oa_collect.REMAINING_CSV_NAME)
            self.assertEqual(json.loads((run / "run.json").read_text())["start_module"], 3)
            self.assertEqual(runner.main(["--resume", str(run)]), 0)
            snapshot.write_text("changed")
            self.assertEqual(runner.main(["--resume", str(run)]), 1)
            self.assertEqual(self.chrome.call_count, 2)

    def test_openalex_key_priority_and_resume(self):
        self.csv.write_text("serial_no,title,doi\n4,Example,10.1234/demo\n")
        console = StringIO()

        def request(url, *args, **kwargs):
            if "first-key" in url:
                raise OSError(f"Lookup failed: {url}")
            return {"results": []}

        with (
            patch.dict(os.environ, {"OPENALEX_API_KEY": "environment-key"}),
            patch("oa_sources._json", side_effect=request) as lookup,
            redirect_stdout(console), redirect_stderr(console),
        ):
            self.assertEqual(runner.main([*self.start, "--openalex-api-key", "first-key"]), 1)
            run = self.run_dir()
            self.assertEqual(runner.main(["--resume", str(run), "--openalex-api-key", "second-key"]), 0)
            self.assertEqual(oa_download.main([*self.start, "--openalex-api-key", "standalone-key"]), 0)
            self.assertEqual(oa_download.main(self.start), 0)
        keys = [parse_qs(urlsplit(call.args[0]).query)["api_key"][0] for call in lookup.call_args_list]
        self.assertEqual(keys, ["first-key", "second-key", "standalone-key", "environment-key"])
        for key in keys:
            self.assertNotIn(key, console.getvalue())
            self.assertNotIn(key, (run / "run.json").read_text())

    def test_invalid_entry(self):
        with redirect_stderr(StringIO()):
            for args in (["--query", "x", "--start-module", "2"], [*self.start, "--limit", "1"],
                         [*self.start, "--resume", str(self.root)], [*self.start, "--output", "ignored.csv"]):
                with self.assertRaises(SystemExit) as error:
                    runner.main(args)
                self.assertEqual(error.exception.code, 2)
            self.csv.write_text("title,doi\nOne,10.1234/one\n")
            self.assertEqual(runner.main([*self.start, "--start-module", "3"]), 1)
            self.chrome.assert_not_called()
