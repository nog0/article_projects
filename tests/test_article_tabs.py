"""Offline checks for reusing one work tab per module 3 browser."""

import unittest
from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

import browser_pdf
import institution_collect
from browser_pdf import PaidAccessError


class ArticleTabTests(unittest.TestCase):
    def test_recaptcha_waits_ten_minutes_without_using_cloudflare_clicker(self):
        self.check_manual_wait("recaptcha")

    def test_jnccn_waits_ten_minutes_without_using_cloudflare_clicker(self):
        self.check_manual_wait("jnccnVerification")

    def check_manual_wait(self, flag):
        browser, tab = Mock(), Mock(tab_id="article")
        browser._dl_mgr.get_tab_missions.return_value = set()
        tab.run_js.return_value = {"challenge": True, flag: True, "startedAt": 123}
        with TemporaryDirectory() as directory, patch.object(browser_pdf, "focus_tab") as focus, \
                patch.object(browser_pdf, "CloudflareClicker") as clicker, \
                patch.object(browser_pdf, "sleep") as sleep, \
                patch.object(browser_pdf, "monotonic", side_effect=lambda: sleep.call_count * 300):
            with self.assertRaisesRegex(browser_pdf.VerificationTimeoutError, "600"):
                browser_pdf._collect_in_tab(browser, tab, "", self.pdf, Path(directory), "", "21",
                                            None, navigate=False, cleanup=None)
        self.assertEqual(sleep.call_count, 2)
        focus.assert_called_once_with(browser, tab)
        clicker.assert_not_called()

    def setUp(self):
        self.pdf = Path("paper.pdf")

    def browser(self, *tabs):
        return Mock(tab_ids=[tab.tab_id for tab in tabs], get_tabs=Mock(return_value=list(tabs)))

    def test_child_download_is_routed_only_during_the_current_article(self):
        tab = Mock(tab_id="work", url="https://example.org/article")
        manager = tab.browser._dl_mgr
        manager._waiting_tab = {"other"}
        manager.get_flag.return_value = None

        def download(*args, **kwargs):
            self.assertEqual(manager._waiting_tab, {"work", "other"})
            return destination

        with TemporaryDirectory() as directory, patch.object(browser_pdf, "_download_trace", return_value=nullcontext()), \
                patch.object(browser_pdf, "_collect_in_tab", side_effect=download):
            destination = Path(directory) / "21.pdf"
            browser_pdf.collect_pdf(tab.url, destination, page_script="", article_id="21",
                                    tab=tab, record_sources=Mock())
        self.assertEqual(manager._waiting_tab, {"other"})

    def test_open_new_tab_creates_a_background_tab(self):
        browser = Mock()

        with patch.object(browser_pdf, "interaction_guard", return_value=nullcontext()):
            tab = browser_pdf.open_new_tab(browser)

        browser.new_tab.assert_called_once_with(background=True)
        self.assertIs(tab, browser.new_tab.return_value)

    def test_collect_article_reuses_the_existing_work_tab(self):
        work = Mock(tab_id="work", url="https://example.org/article")
        extra = Mock(tab_id="extra", url="https://example.org/other")
        browser = self.browser(work, extra)

        with patch.object(institution_collect, "open_new_tab",
                          side_effect=AssertionError("must reuse the work tab")), \
                patch.object(institution_collect, "collect_pdf", return_value=self.pdf) as collect, \
                patch.object(institution_collect, "close_tab") as close:
            result = institution_collect.collect_article(browser, "10.1234/test", "https://doi.org/10.1234/test", self.pdf)

        self.assertEqual(result, self.pdf)
        self.assertIs(collect.call_args.kwargs["tab"], work)
        close.assert_called_once_with(extra)

    def test_rsna_only_tries_public_pdf(self):
        doi = "10.1148/radiol.233374"
        tab = Mock(tab_id="work", url=f"https://pubs.rsna.org/doi/{doi}")
        task = Mock()
        current = institution_collect.domain_limits.CURRENT
        self.addCleanup(current.reset, current.set(task))
        with patch.object(institution_collect, "open_new_tab", side_effect=AssertionError("unexpected tab")), \
                patch.object(institution_collect, "collect_pdf", side_effect=[self.pdf, PaidAccessError("paid")]) as pdf, \
                patch.object(institution_collect, "_wait_for_publisher_access") as login:
            args = (self.browser(tab), doi, "https://doi.org/" + doi, self.pdf)
            self.assertEqual(institution_collect.collect_article(*args), self.pdf)
            with self.assertRaises(PaidAccessError):
                institution_collect.collect_article(*args)
            self.assertEqual(pdf.call_count, 2)
            task.login.assert_not_called()
            login.assert_not_called()

    def test_institution_flow_sees_the_reused_work_tab(self):
        work = Mock(tab_id="work", url="https://www.sciencedirect.com/science/article/pii/example")
        browser = self.browser(work)

        with patch.object(institution_collect, "open_new_tab",
                          side_effect=AssertionError("must reuse the work tab")), \
                patch.object(institution_collect, "collect_pdf",
                             side_effect=[PaidAccessError("paid"), self.pdf]) as download, \
                patch.object(institution_collect, "close_tab"), \
                patch.object(institution_collect, "_wait_for_publisher_access", return_value=work) as login:
            result = institution_collect.collect_article(browser, "10.1234/test", "https://doi.org/10.1234/test",
                                                        self.pdf, page_timeout=175)

        self.assertEqual(result, self.pdf)
        self.assertEqual([c.kwargs["page_timeout"] for c in download.call_args_list], [175, 175])
        self.assertEqual(login.call_args.kwargs["page_timeout"], 175)
        self.assertIs(login.call_args.kwargs["initial"], work)
        self.assertNotIn(work.tab_id, login.call_args.args[3])

    def test_same_tab_webvpn_reuse_is_not_closed(self):
        doi = "10.2214/AJR.00.00000"
        work = Mock(tab_id="work", url=f"https://www.ajronline.org/doi/{doi}")
        browser = self.browser(work)
        webvpn_session = SimpleNamespace(portal=(work.tab_id, work.url))

        with patch.object(institution_collect, "open_new_tab",
                          side_effect=AssertionError("must reuse the work tab")), \
                patch.object(institution_collect, "collect_pdf",
                             side_effect=[PaidAccessError("paid"), self.pdf]), \
                patch.object(institution_collect, "close_tab") as close, \
                patch.object(institution_collect, "_wait_for_publisher_access", return_value=work) as login:
            result = institution_collect.collect_article(
                browser, doi, f"https://www.ajronline.org/doi/{doi}", self.pdf,
                webvpn_session=webvpn_session,
            )

        self.assertEqual(result, self.pdf)
        self.assertIs(login.call_args.kwargs["initial"], work)
        self.assertTrue(login.call_args.kwargs["reuse_webvpn"])
        close.assert_not_called()


if __name__ == "__main__":
    unittest.main()
