"""Offline quota and Chrome dispatch tests. Never contact a publisher."""
import csv
import io
import json
import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from tempfile import TemporaryDirectory
from unittest.mock import patch

import domain_limits as limits
import oa_collect
import runner
from fudan_login import FUDAN

SITE = "example.org"
PDF = b"%PDF-1.7\n%%EOF\n"


class LimitsTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        env = patch.dict(os.environ, XDG_STATE_HOME=tmp.name, XDG_CONFIG_HOME=tmp.name)
        env.start()
        self.addCleanup(env.stop)
        self.now = 1700000000
        self.path = self.root / "limits.json"
        self.cfg = {
            "version": 1, "max_idle_seconds": 0,
            "global": {"min_gap_seconds": 0},
            "default": {"min_gap_seconds": 0, "windows": []},
            "accounts": {a: {"id": "user-"+a, "institution": "fudan"} for a in "abc"},
            "sites": {SITE: {"aliases": ["www.example.org", "pdf.example.org"],
                             "account_order": list("abc"), "per_account": {
                                 "count": "successful_pdf", "windows": [{"max": 1, "seconds": 86400}]}}},
            "journals": {"123": SITE}
        }
        self.ledger = self.make()

    def make(self, **selection):
        self.path.write_text(json.dumps(self.cfg))
        return limits.Ledger(limits.Policy(self.path, **selection), clock=lambda: self.now)

    def take(self, key, ledger=None, site=SITE):
        task = (ledger or self.ledger).claim(key, "123", site)
        self.assertIsInstance(task, limits.Attempt)
        task.start(self.root / (key+".pdf"))
        task.observe(site, confirmed=True)
        task.login(FUDAN)
        return task

    def test_reservation_failure_restart_and_rotation(self):
        held = self.take("one")
        self.assertIsInstance(self.ledger.claim("one", hint=SITE), limits.Wait)
        self.assertIsInstance(self.ledger.claim("two", hint=SITE), limits.Wait)
        held.finish("failed")
        for alias in "abc":
            task = self.take(alias, self.make())
            self.assertEqual(task.uid, "user-"+alias)
            task.finish("downloaded")
        self.assertEqual(self.ledger.claim("four", hint=SITE).until, self.now+86400)
        self.now += 86400
        self.assertEqual(self.take("four").uid,"user-a")

    def test_last_reservation_is_atomic(self):
        ledgers = [self.make() for _ in range(3)]
        with ThreadPoolExecutor(3) as pool:
            answers = list(pool.map(lambda l: l.claim(str(id(l)), hint=SITE), ledgers))
        self.assertEqual(sum(isinstance(a, limits.Attempt) for a in answers), 1)
        for a in answers:
            if isinstance(a, limits.Attempt):
                a.finish("cancelled")
        with self.ledger.transaction() as (db, _):
            self.assertEqual(db.execute("SELECT count(*) FROM attempts").fetchone()[0], 0)

    def test_alias_group_prediction_and_gap(self):
        self.cfg["groups"] = {"shared": {"min_gap_seconds": 10, "windows": [{"seconds": 60, "max": 2}]}}
        for host in (SITE, "other.org"):
            self.cfg["sites"].setdefault(host, {})["group"] = "shared"
        ledger = self.make()
        task = ledger.claim("test", "124")
        task.start(self.root/"x.pdf")
        task.observe("WWW.Example.org.", confirmed=True)
        task.observe("pdf.example.org", confirmed=True)
        task.finish("paid")
        self.assertEqual(ledger.claim("article", "124").until, self.now+10)
        self.now += 10
        task = self.take("test2", ledger, "other.org")
        task.finish("failed")
        self.assertEqual(ledger.claim("article", "124").until, self.now+50)
        self.now += 50
        self.assertEqual(ledger.claim("article", "124").site, SITE)

    def test_challenge_pause_ends_after_verification(self):
        task = self.take("a")
        task.observe(SITE, challenge=True)
        self.assertIsInstance(self.ledger.claim("b", hint=SITE), limits.Wait)
        task.observe(SITE)
        task.finish("deferred")
        self.assertIsInstance(self.make().claim("c", hint=SITE), limits.Attempt)

    def test_ovid_waits_for_lww_verification_before_starting_an_attempt(self):
        self.cfg["sites"]["ovid.com"] = {"aliases": ["www.ovid.com"]}
        self.cfg["sites"]["journals.lww.com"] = {"min_gap_seconds": 10}
        self.cfg["journals"]["7707904"] = "www.ovid.com"
        ledger = self.make()
        first = ledger.claim("first", "7707904")
        first.start(self.root / "first.pdf")
        first.observe("journals.lww.com", challenge=True)
        for i in range(3):
            self.now += 2
            wait = ledger.claim("next", "7707904")
            self.assertEqual(wait.reason, "人工验证")
        with ledger.transaction() as (db, now):
            self.assertEqual(db.execute("SELECT count(*) FROM attempts_log").fetchone()[0], 1)
        first.observe("www.ovid.com", confirmed=True)
        first.finish("deferred")
        # LWW's visit interval is independent of admission to the Ovid article site.
        second = ledger.claim("next", "7707904")
        self.assertEqual(second.site, "ovid.com")
        self.now += 4
        second.start(self.root / "next.pdf")
        second.observe("journals.lww.com", challenge=True)
        second.defer_verification("人工验证超时")
        second.finish("deferred")
        self.assertEqual(ledger.claim("third", "7707904").until, self.now + 300)
        self.now += 300
        self.assertIsInstance(ledger.claim("third", "7707904"), limits.Attempt)

    def test_fixed_windows_and_overflow(self):
        self.assertEqual(limits.usage([99,97,94], {"seconds":10,"max":2}, 100), (3,107))
        self.assertEqual(limits.usage([99,90], {"seconds":10,"max":2}, 100), (1,100))
        self.assertEqual(limits.usage([99,90], {"seconds":10,"max":2,"mode":"fixed"}, 100), (0,100))

    def test_stale_file_and_open_access(self):
        task = self.take("a")
        task.file.write_bytes(PDF)
        os.utime(task.file, (self.now, self.now))
        self.now += 100
        task2 = self.make().claim("b", hint=SITE)
        self.assertEqual(task2.uid, "user-b")
        task2.start(self.root/"b.pdf")
        task2.finish("downloaded")
        self.assertEqual(self.take("c").uid,"user-b")

    def test_quota_reload_preserves_attempts_and_successes(self):
        self.take("one").finish("downloaded")
        self.cfg["sites"][SITE]["per_account"]["windows"][0]["max"] = 2
        current = self.make()
        self.assertEqual(self.take("one",current).uid, "user-a")
        with current.transaction() as (db,now):
            self.assertEqual(db.execute("SELECT count(*) FROM successes").fetchone()[0],1)
            self.assertEqual(db.execute("SELECT count(*) FROM attempts WHERE scope=?", ("site:"+SITE,)).fetchone()[0],2)

    def test_account_filter_and_config_errors(self):
        self.assertEqual(self.take("one", self.make(account="c")).uid, "user-c")
        self.cfg["sites"][SITE]["aliases"].append("EXAMPLE.ORG.")
        with self.assertRaises(ValueError):
            self.make()
        del self.cfg["sites"][SITE]["aliases"]
        self.cfg["default"]["windows"] = [{"seconds":604801,"max":1}]
        with self.assertRaises(ValueError):
            self.make()

    def test_journal_order_is_applied_at_landing_and_shares_site_budget(self):
        from browser_pdf import PaidAccessError

        self.cfg["sites"][SITE]["journals"] = {
            "123": {"account_order": ["b", "a"]},
            "001a": {"account_order": []},
            "456": {},
        }
        ledger = self.make()
        first = ledger.claim("override", "123")
        self.assertEqual(first.uid, "")
        first.start(self.root / "a.pdf")
        first.observe("www.example.org", confirmed=True)
        self.assertEqual(first.uid, "user-b")
        first.login(FUDAN)
        first.finish("downloaded")
        self.assertEqual(self.take("shared", ledger).uid, "user-a")
        public = ledger.claim("open", "001A", SITE)
        public.start(self.root / "open.pdf")
        public.observe(SITE, confirmed=True)
        self.assertFalse(public.uid)
        with self.assertRaises(PaidAccessError):
            public.login(FUDAN)
        public.finish("paid")
        self.assertEqual(ledger.policy.roster(SITE, "456"), list("abc"))
        self.assertEqual(ledger.policy.roster(SITE, "missing"), list("abc"))

    def test_open_article_resolves_order_once_per_landing_and_checks_live_quota(self):
        self.cfg["sites"][SITE]["journals"] = {"123": {"account_order": ["b", "a"]}}
        ledger = self.make()
        policy = ledger.policy
        with patch.object(policy, "account_order", wraps=policy.account_order) as lookup:
            task = ledger.claim("public", "123", authenticated=False)
            task.start(self.root / "public.pdf")
            lookup.assert_not_called()
            task.observe("www.example.org", confirmed=True)
            task.observe("pdf.example.org", confirmed=True)
            lookup.assert_called_once_with(SITE, "123")
            self.assertFalse(task.uid)
            # Another worker consumes the first account's last download after landing.
            self.take("other", ledger).finish("downloaded")
            lookup.reset_mock()
            task.login(FUDAN)
            self.assertEqual(task.bound_uid, "user-a")
            task.finish("downloaded")
            lookup.assert_not_called()

    def test_journal_login_isolation_and_default_priority(self):
        self.cfg["sites"][SITE]["journals"] = {"123": {"account_order": ["b", "a"]}}
        ledger = self.make()
        task = ledger.claim("reuse", "123")
        task.start(self.root / "reuse.pdf")
        task.session_uid = "user-b"
        task.school = FUDAN.key
        task.observe(SITE, confirmed=True)
        self.assertEqual(task.bound_uid, "user-b")
        task.finish("downloaded")
        other = ledger.claim("default", "456", SITE)
        other.start(self.root / "default.pdf")
        other.session_uid = "user-b"
        other.school = FUDAN.key
        with self.assertRaises(limits.Deferred):
            other.observe(SITE, confirmed=True)
        self.assertTrue(other.switch_account)
        self.assertEqual(other.uid, "user-a")
        other.finish("deferred")

    def test_landing_domain_controls_journal_login(self):
        self.cfg["sites"][SITE]["journals"] = {"123": {"account_order": []}}
        self.cfg["sites"]["other.org"] = {"account_order": ["a"], "per_account":
                                           self.cfg["sites"][SITE]["per_account"]}
        ledger = self.make()
        task = ledger.claim("redirect", "123")
        task.start(self.root / "redirect.pdf")
        task.observe("other.org", confirmed=True)
        self.assertEqual(task.uid, "user-a")
        task.login(FUDAN)
        task.finish("downloaded")

    def test_empty_site_order_and_invalid_journal_accounts(self):
        self.cfg["sites"][SITE] = {"account_order": []}
        policy = self.make().policy
        self.assertEqual(policy.account_order(SITE, "123"), [])
        for invalid in (["ghost"], ["a", "a"], "a", None):
            self.cfg["sites"][SITE]["journals"] = {"123": {"account_order": invalid}}
            with self.assertRaises(ValueError):
                self.make()

    def test_runner_and_resume(self):
        self.cfg["sites"][SITE]["account_order"] = ["a"]
        self.make()
        csv_path = self.root / "papers.csv"
        csv_path.write_text("serial_no,title,doi,nlm_id,open_access\n8,A,10.1234/a,123,no\n9,B,10.1234/b,123,no\n")
        calls = []

        class Browser:
            browser = webvpn_session = None

            def __init__(self, port):
                pass

            def open(self):
                self.browser = True

            def close(self):
                self.browser = None

        def download(browser, doi, resolver, destination, **kwargs):
            task = limits.CURRENT.get()
            limits.page_event(dict(quotaHost="www.example.org", quotaArticle=True))
            calls.append(task.login(FUDAN).account_id)
            destination.write_bytes(PDF)
            limits.completed_pdf("https://pdf.example.org/file", "")
            return destination, False

        with (patch.object(oa_collect, "_BrowserLease", Browser),
              patch.object(oa_collect, "_download", download),
              patch.object(runner.oa_download, "WORKSPACE", self.root)):
            code = runner.main(["--csv",str(csv_path),"--start-module","3","--domain-limits",str(self.path),
                                "--collect-interval","0","--sources-dir",str(self.root/"archive")])
            self.assertEqual(code, 2)
            run = next((self.root/"runs").iterdir())
            csv_path.unlink()
            self.assertEqual(runner.main(["--resume",str(run)]), 2)
            self.assertEqual(calls, ["user-a"])
            self.assertIn("9,B", (run/"remaining.csv").read_text())
            self.cfg["sites"][SITE]["per_account"]["windows"][0]["max"] = 2
            self.path.write_text(json.dumps(self.cfg))
            self.assertEqual(runner.main(["--resume",str(run)]), 1)
            self.assertEqual(runner.main(["--resume",str(run),"--accept-limit-changes"]), 0)
            self.assertEqual(calls, ["user-a","user-a"])
            self.assertEqual(len((run/"remaining.csv").read_text().splitlines()), 1)
            self.assertTrue((run/"domain_report.csv").is_file())


    def test_atomic_last_of_100_and_no_rotation_on_school_pause(self):
        self.cfg["sites"][SITE]["per_account"]["windows"][0]["max"] = 100
        ledger = self.make()
        with ledger.transaction() as (db, now):
            db.executemany("INSERT INTO successes VALUES(?,?,?,?)",
                           [(SITE, "user-a", f"paper-{i}", now-60) for i in range(98)])
        for i in range(10):
            self.take("denied-"+str(i), ledger).finish("paid")
        self.take("99", ledger).finish("downloaded")
        held = self.take("100", ledger)
        self.assertIsInstance(ledger.claim("other", hint=SITE), limits.Wait)
        held.finish("failed")
        task = self.take("retry", ledger)
        self.assertEqual(task.uid, "user-a")
        task.finish("downloaded")
        next_task = self.take("next", ledger)
        self.assertEqual(next_task.uid, "user-b")
        next_task.signal("认证失败", school="fudan")
        next_task.finish("paid")
        self.assertIsInstance(ledger.claim("following", hint=SITE), limits.Wait)

    def test_site_isolation_and_open_success(self):
        self.cfg["sites"]["other.org"] = {k:v for k,v in self.cfg["sites"][SITE].items() if k != "aliases"}
        ledger = self.make()
        self.take("one", ledger).finish("downloaded")
        self.assertEqual(self.take("two", ledger, "other.org").uid,"user-a")
        self.assertEqual(ledger.claim("open", hint=SITE, authenticated=False).uid, "")

    def test_only_unsupported_browser_counts_toward_three_requeues(self):
        from limited_collection import Queue

        jobs = [({"item": i, "nlm_id": "123"}, str(i), str(i), "", "yes") for i in (1, 2)]
        queue = Queue(self.ledger, jobs, {1: {}, 2: {}}, lambda row: False)
        for i in range(5):
            job, task = queue.next()
            self.assertEqual(job, jobs[0])
            task.start(self.root / "first.pdf")
            queue.rows[0]["attempts"] += 1
            task.observe(SITE, confirmed=True)
            if i == 1:
                task.defer_verification("人工验证超时")
            else:
                token = limits.CURRENT.set(task)
                try:
                    with self.assertRaises(limits.Deferred):
                        limits.page_event(dict(quotaHost=SITE, unsupportedBrowser=True))
                finally:
                    limits.CURRENT.reset(token)
            task.finish("deferred")
            queue.done(job, task, "deferred")
            self.assertEqual(queue.pending, jobs if i < 4 else jobs[1:])
            self.now += 300
        self.assertEqual(queue.rows[0]["status"], "deferred")
        self.assertIn("浏览器不支持", queue.rows[0]["reason"])
        job, task = queue.next()
        self.assertEqual(job, jobs[1])
        task.finish("cancelled")

    def test_unsupported_browser_pauses_only_this_runs_site_for_five_minutes(self):
        task = self.take("unsupported")
        token = limits.CURRENT.set(task)
        try:
            with self.assertRaises(limits.Deferred):
                limits.page_event(dict(quotaHost="webvpn.fudan.edu.cn", challenge=True,
                                       unsupportedBrowser=True))
            self.assertTrue(task.waiting.wait_for_reset)
            self.assertEqual(task.waiting.until, self.now + 300)
            self.assertIn("浏览器不支持", task.waiting.reason)
            self.assertFalse(task.verifying)
        finally:
            limits.CURRENT.reset(token)
            task.finish("deferred")
        wait = self.ledger.claim("next", hint="www.example.org")
        self.assertEqual(wait.until, self.now + 300)
        self.assertTrue(wait.wait_for_reset)
        self.assertIsInstance(self.make().claim("restart", hint=SITE), limits.Attempt)
        self.now += 299
        self.assertIsInstance(self.ledger.claim("next", hint=SITE), limits.Wait)
        self.now += 1
        self.assertIsInstance(self.ledger.claim("next", hint=SITE), limits.Attempt)

    def test_consecutive_failures_pause_only_the_current_run_for_five_minutes(self):
        other = self.make()
        self.take("a").finish("failed")
        self.take("b").finish("failed")
        self.take("other", other).finish("failed")
        self.take("c").finish("failed")
        wait = self.ledger.claim("next", hint=SITE)
        self.assertEqual((wait.reason, wait.until), ("连续故障", self.now + 300))
        self.take("independent", other).finish("failed")
        self.take("restart", self.make()).finish("deferred")
        self.now += 299
        self.assertIsInstance(self.ledger.claim("next", hint=SITE), limits.Wait)
        self.now += 1
        self.assertIsInstance(self.ledger.claim("next", hint=SITE), limits.Attempt)

    def test_retired_pauses_are_cleared_without_affecting_other_reasons(self):
        with self.ledger.transaction() as (db, now):
            for scope, reason in [("site:"+SITE, "HTTP 429"), ("unknown", "站点拒绝访问，请人工核对"),
                                  ("school:fudan", "机构限流"), ("site:other.org", "连续故障"),
                                  ("school:szu", "机构认证失败")]:
                db.execute("INSERT INTO pauses VALUES(?,?,?)", (scope, reason, now+7200))
        with self.make().transaction() as (db, now):
            self.assertEqual(db.execute("SELECT scope,reason FROM pauses").fetchall(),
                             [("school:szu", "机构认证失败")])

    def test_route_conflict_and_unexpected_touch(self):
        self.cfg["sites"][SITE]["windows"] = [{"seconds":1000,"max":1}]
        ledger = self.make()
        self.take("first",ledger).finish("paid")
        task = ledger.claim("redirect", "777", hint="other.org")
        task.start(self.root/"redirect.pdf")
        task.observe("other.org", confirmed=True)
        self.now += 10
        with self.assertRaises(limits.Deferred):
            task.observe(SITE, confirmed=True)
        task.finish("deferred")
        with ledger.transaction() as (db,now):
            self.assertEqual(ledger.predict(db,"777",now), limits.UNKNOWN)
        self.assertEqual(ledger.claim("more",hint=SITE).until, self.now+990)
        self.assertEqual(ledger.claim("more",hint="other.org").site,"other.org")

    def test_unknown_jobs_run_together_and_learn_route(self):
        first = self.ledger.claim("one", "555")
        second = self.ledger.claim("two", "555")
        first.start(self.root / "one.pdf")
        second.start(self.root / "two.pdf")
        first.observe(SITE, confirmed=True)
        first.finish("paid")
        second.finish("failed")
        self.assertEqual(self.ledger.claim("three", "555").site, SITE)

    def test_verification_timeout_requeues_article_and_continues_at_other_site(self):
        from collections import Counter
        from threading import Condition
        from browser_pdf import VerificationTimeoutError
        from limited_collection import collect

        self.cfg["journals"]["456"] = "other.org"
        self.cfg["sites"]["other.org"] = {"account_order": ["a"], "per_account": self.cfg["sites"][SITE]["per_account"]}
        self.cfg["max_idle_seconds"] = 1
        ledger = self.make()
        policy = ledger.policy
        jobs = [(dict(item=i, nlm_id=journal), str(i), f"10.1234/{i}", "", "no")
                for i, journal in enumerate(["123", "123", "456"], 1)]
        calls = []
        counts = Counter()

        class Browser:
            browser = webvpn_session = None

            def __init__(self, port):
                pass

            def open(self):
                self.browser = object()

            def close(self):
                self.browser = None

        def download(browser, doi, resolver, destination, **kwargs):
            task = limits.CURRENT.get()
            calls.append(doi)
            task.observe(task.site, confirmed=True)
            task.login(FUDAN)
            if doi.endswith("/1") and calls.count(doi) <= 3:
                task.observe(SITE, challenge=True)
                raise VerificationTimeoutError("等待人机验证超时")
            destination.write_bytes(PDF)
            limits.completed_pdf("", "")
            return destination, False

        def wake(_):
            self.assertEqual(calls[1], "10.1234/3")
            self.now += 300

        changed = Condition()
        with patch.object(limits, "Ledger", return_value=ledger), \
                patch("limited_collection.Condition", return_value=changed), patch.object(changed, "wait", side_effect=wake):
            collect(policy, jobs, {i: {} for i in range(1, 4)}, self.root, self.root / "archive",
                    FUDAN, 1, 9222, (0, 0), counts, set(), True, Browser, download, 90)
        self.assertEqual(calls, ["10.1234/1", "10.1234/3", "10.1234/1", "10.1234/1", "10.1234/1", "10.1234/2"])
        self.assertEqual(counts["deferred"], 0)
        self.assertEqual(counts["downloaded"], 3)
        self.assertEqual(counts["failed"], 0)
        with (self.root / "article_report.csv").open(encoding="utf-8-sig", newline="") as report:
            rows = list(csv.DictReader(report))
        self.assertEqual([r["attempts"] for r in rows], ["4", "1", "1"])
        self.assertTrue(all(not r["reason"] and not r["next_at"] for r in rows))

    def test_workers_take_next_article_while_first_is_busy(self):
        from collections import Counter
        from threading import Event
        from limited_collection import collect

        self.cfg["sites"][SITE]["per_account"]["windows"][0]["max"] = 3
        policy = self.make().policy
        jobs = [(dict(item=i, nlm_id="123"), str(i), f"10.1234/{i}", "", "no") for i in range(3)]
        first_started, third_started = Event(), Event()
        browsers = {}

        class Browser:
            browser = webvpn_session = None

            def __init__(self, port):
                pass

            def open(self):
                self.browser = object()

            def close(self):
                self.browser = None

        def download(browser, doi, resolver, destination, **kwargs):
            task = limits.CURRENT.get()
            task.observe(SITE, confirmed=True)
            task.login(FUDAN)
            browsers[doi] = browser
            if doi.endswith("/0"):
                first_started.set()
                self.assertTrue(third_started.wait(5))
            elif doi.endswith("/1"):
                self.assertTrue(first_started.wait(5))
            else:
                third_started.set()
            destination.write_bytes(PDF)
            return destination, False

        counts = Counter()
        collect(policy, jobs, {i: {} for i in range(3)}, self.root, self.root / "archive",
                FUDAN, 2, 9222, (0, 0), counts, set(), True, Browser, download, 90)
        self.assertEqual(counts["downloaded"], 3)
        self.assertIsNot(browsers["10.1234/0"], browsers["10.1234/1"])
        self.assertIs(browsers["10.1234/1"], browsers["10.1234/2"])

    def test_pending_download_releases_predicted_and_redirected_articles(self):
        from limited_collection import Queue

        self.cfg["sites"][SITE]["min_gap_seconds"] = 30
        ledger = self.make(account="a")
        held = self.take("first", ledger)
        jobs = [({"item": i}, str(i), str(i), "", "no") for i in range(2)]
        queue = Queue(ledger, jobs, {0: {"pdf_url": "https://www.example.org/paper/0"}, 1: {}},
                      lambda row: False)
        job, task = queue.next()
        self.assertEqual(job[1], "1")
        self.assertEqual(queue.rows[0]["reason"], "等待在途下载结算")
        task.start(self.root / "second.pdf")
        with self.assertRaises(limits.Deferred):
            task.observe(SITE, confirmed=True)
        task.finish("deferred")
        queue.done(job, task, "deferred")
        self.assertEqual(queue.pending, jobs)
        self.assertEqual(queue.rows[1]["reason"], "等待在途下载结算")
        self.now += 30
        # Even after the site gap expires, a redirected job must wait for the held slot.
        self.assertIsNone(queue.next())
        self.assertEqual(queue.pending, jobs)
        held.finish("failed")
        job, task = queue.next()
        self.assertEqual(job[1], "0")
        task.finish("failed")
        queue.done(job, task, "failed")
        self.now += 30
        job, task = queue.next()
        self.assertEqual(job[1], "1")
        task.finish("cancelled")

    def test_article_page_rechecks_unlisted_destination_before_download(self):
        self.cfg["default"]["windows"] = [{"seconds": 3600, "max": 1}]
        ledger = self.make()
        for i in range(2):
            task = ledger.claim(str(i), "123", hint="other.org")
            self.assertEqual(task.predicted, SITE)
            task.start(self.root / f"{i}.pdf")
            token = limits.CURRENT.set(task)
            try:
                page = dict(quotaHost="unlisted.example.org", quotaArticle=True)
                if i == 0:
                    limits.page_event(page)
                    self.assertEqual(task.site, "unlisted.example.org")
                    task.finish("downloaded")
                else:
                    with self.assertRaises(limits.Deferred):
                        limits.page_event(page)
                    self.assertTrue(task.waiting.wait_for_reset)
                    task.finish("deferred")
            finally:
                limits.CURRENT.reset(token)

    def test_full_window_requeues_predicted_and_redirected_jobs(self):
        from limited_collection import Queue

        self.cfg["max_idle_seconds"] = 300
        self.cfg["sites"][SITE]["windows"] = [{"seconds": 3600, "max": 1}]
        ledger = self.make()
        self.take("used", ledger).finish("downloaded")
        jobs = [({"item": i, "nlm_id": journal}, str(i), str(i), "", "no")
                for i, journal in enumerate(["123", "555", "666"])]
        citations = {0: {"pdf_url": "https://academic.oup.com/paper/0"}, 1: {}, 2: {}}
        queue = Queue(ledger, jobs, citations, lambda row: False)
        job, task = queue.next()
        self.assertEqual(job[1], "1")
        self.assertEqual(queue.rows[0]["predicted"], SITE)
        self.assertEqual(queue.rows[0]["attempts"], 0)
        self.assertEqual(queue.rows[0]["reason"], "访问窗口")
        task.start(self.root / "redirect.pdf")
        queue.rows[1]["attempts"] += 1
        with self.assertRaises(limits.Deferred):
            task.observe(SITE, confirmed=True)
        task.finish("deferred")
        queue.done(job, task, "deferred")
        self.assertEqual(queue.rows[1]["actual"], SITE)
        self.assertEqual(queue.rows[1]["reason"], "访问窗口")
        self.assertEqual(queue.pending, jobs)
        other, work = queue.next()
        self.assertEqual(other[1], "2")
        work.finish("cancelled")
        queue.done(other, work, "cancelled")
        with ledger.transaction() as (db, now):
            self.assertEqual(db.execute("SELECT count(*) FROM attempts WHERE scope=?",
                                        ("site:" + SITE,)).fetchone()[0], 1)
            self.assertEqual(ledger.wait(db, "site:"+SITE, ledger.policy.sites[SITE], now).until,
                             self.now + 3600)

        self.now += 3600
        resumed, task = queue.next()
        self.assertEqual(resumed[1], "0")
        task.finish("cancelled")

    def test_success_quota_waits_past_idle_budget_and_rechecks(self):
        from limited_collection import Queue

        self.cfg["max_idle_seconds"] = 1
        ledger = self.make(account="a")
        self.take("used", ledger).finish("downloaded")
        jobs = [({"item": 0, "nlm_id": "123"}, "0", "next", "", "no")]
        queue = Queue(ledger, jobs, {0: {}}, lambda row: False)

        def reset(_):
            self.assertEqual(queue.rows[0]["reason"], "成功下载配额已满")
            self.assertEqual(queue.rows[0]["attempts"], 0)
            self.now += 86400

        with patch.object(queue.changed, "wait", side_effect=reset) as wait:
            job, task = queue.next()
        wait.assert_called_once()
        self.assertEqual(job, jobs[0])
        task.finish("cancelled")

    def test_ready_first_and_strict(self):
        from limited_collection import Queue
        self.cfg["journals"]["124"] = "other.org"
        jobs = [({"item":i, "nlm_id":journal}, str(i), str(i), "url", "yes")
                for i, journal in enumerate(["123","123","124"])]
        for order in ["strict","ready_first"]:
            self.cfg["order"] = order
            ledger = self.make()
            queue = Queue(ledger,jobs,{i:{} for i in range(3)},lambda row:False)
            job,task = queue.next()
            self.assertEqual(job[1],"0")
            task.start(self.root/"x.pdf")
            task.signal("休息",seconds=10)
            task.finish("failed")
            queue.done(job,task,"failed")
            chosen = queue.next()
            if order == "strict":
                self.assertIsNone(chosen)
            else:
                self.assertEqual(chosen[0][1],"2")
                chosen[1].finish("cancelled")
            self.now += 20

    def test_invalid_clock_and_concurrent_config(self):
        with self.ledger:
            self.cfg["max_idle_seconds"] = 1
            with self.assertRaises(RuntimeError):
                self.make()
        self.now -= 30
        with self.assertRaises(RuntimeError):
            self.ledger.claim("old",hint=SITE)

    def test_profile_isolation_and_no_password_in_manifest(self):
        from fudan_login import account_school, validate_accounts
        first,second = [account_school(FUDAN,"user-"+key).config for key in "ab"]
        self.assertNotEqual(first,second)
        first.parent.mkdir(parents=True, exist_ok=True)
        for path in [first,second]:
            path.write_text(json.dumps({"username":"same-id","password":"local-password"}))
        with self.assertRaises(RuntimeError):
            validate_accounts(self.ledger.policy)
        self.assertNotIn("local-password", json.dumps(self.ledger.policy.manifest()))

    def test_cjcrcn_uses_one_public_site_for_forecast_and_landing(self):
        for filename in ("domain_limits.json", "domain_limits.test.json"):
            policy = limits.Policy(Path(__file__).resolve().parents[1] / "config" / filename)
            site = policy.journals["9315242"]
            self.assertEqual(site, "article.cjcrcn.org")
            self.assertEqual(policy.host("www.cjcrcn.org"), site)
            self.assertEqual(policy.account_order(site), [])

    def test_sample_config(self):
        example = limits.Policy(Path(__file__).resolve().parents[1] / "domain_limits.example.json")
        self.assertEqual(example.host("WWW.ScienceDirect.com."), "sciencedirect.com")
        self.assertEqual(example.host("fake.sciencedirect.com"), "fake.sciencedirect.com")
        self.assertFalse(limits.publisher("doi.org", example))
        self.assertFalse(limits.publisher("webvpn.fudan.edu.cn", example))


    def test_only_one_process_reserves_last_success(self):
        import subprocess
        import sys

        self.ledger.path.unlink()
        # Each child has its own interpreter, SQLite connection and owner.
        script = """
import domain_limits,sys
ledger = domain_limits.Ledger(domain_limits.Policy(sys.argv[1]))
result = ledger.claim(sys.argv[2], hint=sys.argv[3])
print(type(result).__name__)
"""
        commands = [[sys.executable, "-c", script, str(self.path), str(i), SITE] for i in range(3)]
        with ThreadPoolExecutor(3) as pool:
            outcomes = list(pool.map(lambda args: subprocess.check_output(args, text=True).strip(), commands))
        self.assertEqual(sorted(outcomes), ["Attempt", "Wait", "Wait"])

    def test_aggregate_access_cap_precedes_account_transition(self):
        self.cfg["sites"][SITE]["windows"] = [{"seconds":3600,"max":1}]
        ledger = self.make()
        self.take("one", ledger).finish("downloaded")
        self.assertEqual(ledger.claim("two", hint=SITE).until, self.now+3600)
        self.now += 3600
        self.assertEqual(self.take("two", ledger).uid, "user-b")

    def test_different_journals_share_site_and_mismatch_releases_forecast(self):
        task = self.ledger.claim("10.1234/first", "777", hint="other.org")
        task.start(self.root / "first.pdf")
        task.observe("www.example.org", confirmed=True)
        task.finish("paid")
        with self.ledger.transaction() as (db, now):
            self.assertEqual(self.ledger.predict(db,"777",now), SITE)
            self.assertEqual(self.ledger.predict(db,"123",now), SITE)
            scopes = dict(db.execute("SELECT scope,count(*) FROM attempts GROUP BY scope"))
        self.assertNotIn("site:other.org", scopes)
        self.assertEqual(scopes["site:"+SITE], 1)

    def test_policy_change_does_not_release_active_owner(self):
        with self.ledger as first:
            task = self.take("test", first)
            self.cfg["max_idle_seconds"] = 7
            with self.assertRaises(RuntimeError):
                self.make()
            task.finish("failed")
        named = self.make(account="a")
        self.assertEqual(self.take("another",named).uid,"user-a")

    def test_bundled_policies_only_count_successful_pdfs(self):
        for path in (limits.DEFAULT_POLICY, limits.DEFAULT_POLICY.with_name("domain_limits.test.json")):
            policy = limits.Policy(path)
            for rule in [policy.default, *policy.groups.values(), *policy.sites.values()]:
                self.assertNotIn("windows", rule)
            for site, rule in policy.sites.items():
                if policy.account_order(site) == [] and "per_account" not in rule:
                    self.assertEqual(policy.roster(site), [])
                    continue
                self.assertTrue(rule["per_account"]["windows"])

    def test_summary_contains_no_tokens(self):
        task = self.take("secret-path")
        task.finish("paid")
        from collections import Counter
        self.ledger.report(self.root,[],Counter())
        summary = json.loads((self.root/"collection_summary.json").read_text())
        self.assertIsNone(summary["next_at"])
        with (self.root/"domain_report.csv").open(encoding="utf-8-sig",newline="") as stream:
            records = list(csv.DictReader(stream))
        self.assertTrue(any(r["alias"] == "a" and r["used"] == "0" for r in records))
        self.assertFalse(any(task.token in str(r) for r in records))


    def test_real_institution_entry_is_guarded_before_login(self):
        from unittest.mock import Mock
        from browser_pdf import PaidAccessError
        import institution_collect as access

        self.cfg["sites"][SITE]["aliases"].append("www.sciencedirect.com")
        self.cfg["sites"][SITE]["account_order"] = ["a"]
        ledger = self.make()
        browser = Mock(tab_ids=[])
        browser.get_tabs.return_value = []
        tab = Mock(url="https://www.sciencedirect.com/science/article/pii/example")
        pdf = self.root / "paper.pdf"
        task = ledger.claim("paper",hint=SITE)
        task.start(pdf)
        ctx = limits.CURRENT.set(task)
        try:
            with (patch.object(access,"open_new_tab",return_value=tab),
                  patch.object(access,"collect_pdf",side_effect=[PaidAccessError("paid"),pdf]),
                  patch.object(access,"_wait_for_publisher_access",return_value=tab) as login):
                result = access.collect_article(browser,"10.1234/x","https://doi.org/10.1234/x",pdf)
                self.assertEqual(result,pdf)
                self.assertEqual(login.call_args.kwargs["school"].account_id, "user-a")
                self.assertTrue(task.bound)
            task.finish("downloaded")
        finally:
            limits.CURRENT.reset(ctx)
        # A record marked open can still expose an institutional entry. Recheck there.
        task = ledger.claim("next",hint=SITE, authenticated=False)
        task.start(pdf)
        ctx = limits.CURRENT.set(task)
        try:
            with (patch.object(access,"open_new_tab",return_value=tab),
                  patch.object(access,"collect_pdf",side_effect=PaidAccessError("paid")),
                  patch.object(access,"_wait_for_publisher_access") as login):
                with self.assertRaises(limits.Deferred):
                    access.collect_article(browser,"10.1234/y","https://doi.org/10.1234/y",pdf)
                login.assert_not_called()
            task.finish("deferred")
        finally:
            limits.CURRENT.reset(ctx)


    def test_failure_keeps_last_domain_when_tab_disconnects(self):
        from limited_collection import report_failure

        class ClosedTab:
            @property
            def url(self):
                raise RuntimeError("tab closed")

        task = self.take("lost")
        task.current_domain = "webvpn.example.org"
        task.current_tab = ClosedTab()
        task.last_action = "通过复旦 WebVPN 打开文章"
        record = {"serial": "8"}
        with patch("sys.stderr", new_callable=io.StringIO) as stderr:
            report_failure(record, task, RuntimeError("窗口断开 https://example.org/path?token=secret"))
        task.finish("failed")
        self.assertEqual(record["current_domain"], "webvpn.example.org")
        self.assertNotIn("secret", record["error_message"])
        for field in ("current_domain", "last_action", "error_message"):
            self.assertIn(record[field], stderr.getvalue())

    def test_same_account_reuses_browser_across_deferral_and_failure_until_quota(self):
        from collections import Counter
        from limited_collection import collect
        from browser_pdf import ArticleMismatchError

        self.cfg["sites"][SITE]["per_account"]["windows"][0]["max"] = 2
        policy = self.make().policy
        jobs = [(dict(item=i, nlm_id="123"), str(i), f"10.1234/{i}", "", "no") for i in range(4)]
        jobs.insert(2, (dict(item=4, nlm_id="123"), "4", "10.1234/open", "", "yes"))
        sessions = []
        counts = Counter()

        class Browser:
            browser = webvpn_session = None

            def __init__(self, port):
                pass

            def open(self):
                self.browser = object()

            def close(self):
                self.browser = None

        def download(browser, doi, resolver, destination, **kwargs):
            task = limits.CURRENT.get()
            task.observe(SITE, confirmed=True)
            if doi.endswith("/open"):
                self.assertFalse(task.bound)
                self.assertEqual(task.session_uid, "user-a")
            elif not task.bound:
                task.login(FUDAN)
            sessions.append((browser, task.bound_uid))
            if len(sessions) == 1:
                raise ArticleMismatchError("wrong DOI")
            if len(sessions) == 2:
                limits.note_action("Wiley PDF", SimpleNamespace(url="https://login.example.org/page?token=secret"))
                raise ValueError("invalid PDF") from TimeoutError("PDF 未开始传输，等待 60 秒")
            destination.write_bytes(PDF)
            limits.completed_pdf("", "")
            return destination, False

        collect(policy, jobs, {i: {} for i in range(5)}, self.root, self.root / "archive",
                FUDAN, 1, 9222, (0, 0), counts, set(), True, Browser, download, 90)
        self.assertEqual(counts["failed"], 1)
        self.assertEqual(counts["downloaded"], 4)
        with (self.root / "article_report.csv").open(encoding="utf-8-sig", newline="") as file:
            rows = list(csv.DictReader(file))
        self.assertEqual(rows[0]["current_domain"], "login.example.org")
        self.assertEqual(rows[0]["last_action"], "Wiley PDF")
        self.assertIn("TimeoutError: PDF 未开始传输，等待 60 秒", rows[0]["error_message"])
        self.assertIn("ValueError: invalid PDF", rows[0]["error_message"])
        self.assertFalse(rows[1]["error_message"])
        self.assertEqual([uid for _, uid in sessions], ["user-a"] * 3 + ["", "user-a", "user-b"])
        self.assertTrue(all(browser is sessions[0][0] for browser, _ in sessions[:5]))
        self.assertIsNot(sessions[4][0], sessions[5][0])

    def test_downloaded_then_archive_failed_uses_local_file_on_resume(self):
        from limited_collection import collect
        from collections import Counter

        # The successful institutional PDF consumes the last slot before the index write.
        self.ledger.path.unlink()
        self.cfg["sites"][SITE]["account_order"] = ["a"]
        self.cfg["journals"] = {"123": SITE}
        self.path.write_text(json.dumps(self.cfg))
        policy = limits.Policy(self.path)
        row = dict(item=1, title="Test paper", doi="10.1234/example", nlm_id="123",
                   pmid="", pmcid="", source="", first_author="", publication_year="")
        job = (row,"12",row["doi"],"https://doi.org/10.1234/example","no")
        sources = self.root / "archive"
        calls = []

        class Browser:
            browser = webvpn_session = None

            def __init__(self, port):
                pass

            def open(self):
                self.browser = True

            def close(self):
                self.browser = None

        def download(browser, doi, resolver, destination, **kwargs):
            task = limits.CURRENT.get()
            task.observe(SITE, confirmed=True)
            calls.append(task.login(FUDAN).account_id)
            destination.write_bytes(PDF)
            limits.completed_pdf("", "")
            return destination, False

        def run():
            counts = Counter()
            collect(policy, [job], {1:{}}, self.root, sources, FUDAN, 1, 9222, (0,0),
                    counts, set(), False, Browser, download, 90)
            return counts

        with patch("limited_collection.archive_pdf", side_effect=OSError("fixture")):
            self.assertEqual(run()["failed"], 1)
        self.assertEqual(run()["downloaded"], 1)
        self.assertEqual(calls, ["user-a"])
        ledger = limits.Ledger(policy)
        with ledger.transaction() as (db,now):
            self.assertEqual(db.execute("SELECT count(*) FROM successes").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM leases").fetchone()[0], 0)


    def test_default_policy_catalog_and_direct_cli(self):
        import institution_collect as access

        with patch("pathlib.Path.cwd", return_value=self.root), patch.object(
                oa_collect, "collect_remaining", return_value=(None, {"failed": 0, "deferred": 0})) as collect:
            self.assertEqual(oa_collect.main(["--csv", str(self.root/"input.csv")]), 0)
            policy = collect.call_args.kwargs["policy"]
        self.assertEqual(policy.path, Path(limits.__file__).resolve().parent / "config" / "domain_limits.json")
        hosts = ((access.PUBLISHER_HOSTS - access.ELSEVIER_LOGIN_HOSTS) | access.OVID_HOSTS |
                 access.JAMA_HOSTS | set(access.WEBVPN_DOI_PREFIXES) | {access.RSNA_HOST} |
                 {"aacrjournals.org", "onlinelibrary.wiley.com", "pathsocjournals.onlinelibrary.wiley.com",
                  "jnm.snmjournals.org", "spj.science.org", "jitc.bmj.com", "jnccn.org", "esmoopen.com",
                  "ingentaconnect.com", "journals.lww.com", "frontiersin.org", "pdf.sciencedirectassets.com"})
        self.assertFalse(hosts - policy.aliases.keys())
        for host in hosts:
            self.assertIn(limits.publisher(host, policy), policy.sites)
        self.assertEqual(policy.host("pdf.sciencedirectassets.com"), "sciencedirect.com")
        self.assertEqual(policy.sites["jnccn.org"]["min_gap_seconds"], 180)
        self.assertEqual(policy.global_rule, {})
        self.assertEqual(oa_collect.DEFAULT_WORKERS, 4)
        self.assertEqual(set(policy.accounts), {"fudan", "szu"})
        self.assertEqual(policy.roster("sciencedirect.com"), ["szu"])
        self.assertEqual(policy.roster("onlinelibrary.wiley.com"), ["fudan", "szu"])
        self.assertEqual(policy.roster("aacrjournals.org"), ["fudan"])
        self.assertNotIn(access.RSNA_HOST, access.WEBVPN_DOI_PREFIXES)
        for site, rule in policy.sites.items():
            if policy.account_order(site) == []:
                self.assertEqual(policy.roster(site), [])
                if "per_account" not in rule:
                    continue
            else:
                self.assertTrue(policy.roster(site))
            self.assertEqual(rule["per_account"]["windows"], [{"seconds": 3600, "max": 2}])
        self.assertFalse(limits.publisher(access.FUDAN_WEBVPN_HOST, policy))
        with patch.object(limits, "DEFAULT_POLICY", self.root / "missing.json"), patch.object(
                oa_collect, "collect_remaining") as collect:
            self.assertEqual(oa_collect.main(["--csv", str(self.root/"input.csv")]), 1)
            collect.assert_not_called()


    def test_builtin_accounts_reuse_logins_and_select_matching_school(self):
        from fudan_login import INSTITUTIONS, account_school, validate_accounts

        policy = limits.Policy(limits.DEFAULT_POLICY)
        for alias, info in policy.accounts.items():
            school = INSTITUTIONS[info["institution"]]
            named = account_school(school, info["id"])
            self.assertEqual(named.config, school.config)
            self.assertNotEqual(account_school(school, "secondary").config, school.config)
        validate_accounts(policy)
        for host, expected in [("sciencedirect.com", "szu"), ("onlinelibrary.wiley.com", "fudan"),
                               ("aacrjournals.org", "fudan")]:
            ledger = limits.Ledger(policy, self.root / (host+".db"), clock=lambda: self.now)
            task = ledger.claim(host, hint=host)
            task.start(self.root / (host+".pdf"))
            task.observe(host, confirmed=True)
            school = task.login(FUDAN)
            self.assertEqual(school.key, expected)
            self.assertEqual(school.config, INSTITUTIONS[expected].config)
            task.finish("paid")

        fixed = limits.Policy(limits.DEFAULT_POLICY, account="szu")
        self.assertEqual(fixed.roster("onlinelibrary.wiley.com"), ["szu"])
        self.assertEqual(fixed.roster("aacrjournals.org"), [])
        self.assertEqual(limits.Policy(limits.DEFAULT_POLICY, institution="fudan").roster("sciencedirect.com"), [])


    def test_builtin_two_hourly_successes_then_third_login_changes_identity(self):
        policy = limits.Policy(limits.DEFAULT_POLICY)
        db_path = self.root / "quota-demo.sqlite3"
        for host, first, second in (("sciencedirect.com", "szu", None),
                                    ("academic.oup.com", "fudan", "szu")):
            for i, expected in enumerate((first, first, "", "", second)):
                ledger = limits.Ledger(policy, db_path, clock=lambda: self.now)
                task = ledger.claim(host+str(i), hint=host, authenticated=i not in (2, 3))
                if expected is None:
                    self.assertIsInstance(task, limits.Wait)
                    self.assertEqual(task.reason, "成功下载配额已满")
                    continue
                self.assertIsInstance(task, limits.Attempt)
                task.start(self.root / f"{i}.pdf")
                task.observe(host, confirmed=True)
                if expected:
                    self.assertEqual(task.login(FUDAN).key, expected)
                else:
                    self.assertFalse(task.bound)
                task.finish("downloaded")
                self.now += 181
            with ledger.transaction() as (db, now):
                used = {alias: next(ledger.volumes(db,host,policy.accounts[alias]["id"],now))[1]
                        for alias in policy.accounts}
                self.assertEqual(used, {first: 2, "fudan": 0} if second is None else {first: 2, second: 1})
