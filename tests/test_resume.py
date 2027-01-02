"""Offline recovery checks for the runner and module 2."""

import csv
import os
import unittest
from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch

import oa_collect
import oa_download
import pubmed_fetch
import runner
from oa_sources import Access, Source


PDF = b"%PDF-1.4\narticle\n%%EOF\n"


class ResumeTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def test_range_and_safe_restart(self):
        pdf = self.root / "test.pdf"
        part = pdf.with_suffix(".part")
        tag = pdf.with_suffix(".etag")
        url = "https://example.org/test.pdf"

        def response(status, body, **headers):
            return nullcontext(SimpleNamespace(status_code=status, headers=headers, iter_content=lambda: iter(body)))

        def interrupted():
            yield PDF[:7]
            raise KeyboardInterrupt()

        def fetch():
            oa_download._fetch_pdf(url, pdf, 10, Event())

        with patch.object(oa_download, "get", return_value=response(200, interrupted(), ETag='"v1"')):
            with self.assertRaises(KeyboardInterrupt):
                fetch()
        self.assertFalse(pdf.exists())
        self.assertEqual(part.read_bytes(), PDF[:7])
        total = len(PDF)
        for scenario in ("continue", "changed", "wrong offset", "weak"):
            with self.subTest(scenario=scenario):
                pdf.unlink(missing_ok=True)
                part.write_bytes(PDF[:7])
                tag.write_text('W/"v1"' if scenario == "weak" else '"v1"')
                responses = []
                if scenario in ("continue", "wrong offset"):
                    start = 7 if scenario == "continue" else 4
                    responses.append(response(206, [PDF[start:]], **{"Content-Range": f"bytes {start}-{total-1}/{total}"}))
                responses.append(response(200, [PDF], ETag='"v2"'))
                with patch.object(oa_download, "get", side_effect=responses) as get:
                    fetch()
                headers = get.call_args_list[0].kwargs["headers"]
                if scenario == "weak":
                    self.assertNotIn("Range", headers)
                else:
                    self.assertEqual(headers["Range"], "bytes=7-")
                    self.assertEqual(headers["If-Range"], '"v1"')
                if scenario == "wrong offset":
                    self.assertNotIn("Range", get.call_args.kwargs["headers"])
                self.assertEqual(pdf.read_bytes(), PDF)
                self.assertFalse(part.exists())
                self.assertFalse(tag.exists())

    def test_interrupted_stage_two_report_is_not_a_completion_marker(self):
        workspace = self.root / "project"
        archive = self.root / "papers"
        result = dict(records=[dict(pmid="11", title="Paper", source="Journal", doi="10.1234/test1")],
                      matched_count=1, fetched_count=1)
        access = Access("yes", sources=(Source("https://example.org/one.pdf"),))

        def interrupted():
            yield PDF[:9]
            raise KeyboardInterrupt()

        first = SimpleNamespace(status_code=200, headers={"ETag": '"article"'},
                                iter_content=interrupted)
        second = SimpleNamespace(status_code=206, headers={"Content-Range": f"bytes 9-{len(PDF)-1}/{len(PDF)}"},
                                 iter_content=lambda: iter([PDF[9:]]))
        with (
            patch.object(oa_download, "WORKSPACE", workspace),
            patch.object(pubmed_fetch, "fetch_pubmed", return_value=result) as fetch,
            patch.object(oa_download, "find_openalex", return_value={"10.1234/test1": access}),
            patch.object(oa_download, "get", side_effect=[nullcontext(first), nullcontext(second)]) as get,
        ):
            self.assertEqual(runner.main(["--query", "sample", "--sources-dir", str(archive)]), 130)
            run = next((workspace / "runs").iterdir())
            self.assertTrue((run / oa_download.MISSING_CSV_NAME).is_file())
            self.assertFalse(list(archive.rglob("*.pdf")))
            self.assertEqual(runner.main(["--resume", str(run)]), 0)
            self.assertEqual(get.call_args.kwargs["headers"]["Range"], "bytes=9-")
            self.assertEqual(next(archive.rglob("*.pdf")).read_bytes(), PDF)
            self.assertFalse(list(run.rglob("*.part")))
            fetch.assert_called_once()

    def test_resume_after_chrome_interrupt(self):
        workspace = self.root / "project"
        archive = self.root / "papers"
        # This test exercises recovery, so remove real-time intervals and isolate quota history.
        config = self.root / "fast.json"
        config.write_text('{"version":1,"global":{"min_gap_seconds":0},"unknown":{"min_gap_seconds":0}}')
        records = [dict(pmid=str(i), title=f"Paper {i}", source="Journal", doi=f"10.1234/test{i}")
                   for i in (1, 2, 3)]
        result = dict(records=records, matched_count=3, fetched_count=3)

        def lookup(dois, timeout, **options):
            return {doi: Access("yes", sources=(Source("https://example.org/test.pdf"),))
                    if doi.endswith("1") else Access("no") for doi in dois}

        def collect(browser, doi, resolver, destination, **options):
            if doi.endswith("test3") and not interrupted.is_set():
                interrupted.set()
                raise KeyboardInterrupt()
            destination.write_bytes(PDF)
            return destination

        interrupted = Event()
        with (
            patch.dict(os.environ, XDG_STATE_HOME=str(self.root)),
            patch.object(oa_download, "WORKSPACE", workspace),
            patch.object(oa_collect, "WORKSPACE", workspace),
            patch.object(pubmed_fetch, "fetch_pubmed", return_value=result) as fetch,
            patch.object(oa_download, "find_openalex", side_effect=lookup) as search,
            patch.object(oa_download, "_fetch_pdf", side_effect=lambda url, pdf, *args: pdf.write_bytes(PDF)),
            patch.object(oa_collect, "isolated_collection_tabs", return_value=nullcontext([SimpleNamespace(browser=object())])),
            patch.object(oa_collect, "collect_article", side_effect=collect) as browser,
        ):
            self.assertEqual(runner.main(["--query", "sample", "--sources-dir", str(archive), "--collect",
                                          "--domain-limits", str(config), "--collect-workers", "1", "--collect-interval", "0"]), 130)
            run = next((workspace / "runs").iterdir())
            resume = ["--resume", str(run), "--page-timeout", "165"]
            self.assertEqual(len(list(archive.rglob("*.pdf"))), 2)
            self.assertEqual(runner.main(resume), 0)
            self.assertEqual(runner.main(resume), 0)
            self.assertEqual(len(list(archive.rglob("*.pdf"))), 3)
            with (run / oa_collect.REMAINING_CSV_NAME).open(encoding="utf-8-sig") as report:
                self.assertEqual(list(csv.DictReader(report)), [])
            self.assertEqual([call.kwargs["page_timeout"] for call in browser.call_args_list], [120, 120, 165])
            self.assertEqual([call.args[1][-1] for call in browser.call_args_list], ["2", "3", "3"])
            self.assertEqual(search.call_count, 1)
            next(archive.rglob("1-*.pdf")).unlink()
            self.assertEqual(runner.main(resume), 0)
            self.assertEqual(search.call_count, 2)
            self.assertEqual(len(list(archive.rglob("*.pdf"))), 3)
            (run / pubmed_fetch.DEFAULT_OUTPUT).write_text("changed")
            self.assertEqual(runner.main(resume), 1)
            fetch.assert_called_once()
