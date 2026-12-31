"""Offline checks for automatic school login and manual-verification prompts."""

import unittest
from concurrent.futures import CancelledError
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch

import fudan_login
import institution_collect
from fudan_login import FUDAN, SZU, PasswordLogin


class FakeLoginTab:
    def __init__(self, url, results=()):
        self.url = url
        self.results = list(results)
        self.calls = []

    def run_js(self, script, *args, timeout=None):
        self.calls.append((script, args, timeout))
        return self.results.pop(0)


class PasswordLoginTests(unittest.TestCase):
    URL = "https://id.fudan.edu.cn/ac"

    def test_submitted_login_is_not_repeated(self):
        tab = FakeLoginTab(self.URL, ["ready", "submitted"])
        login = PasswordLogin(FUDAN)

        with patch.object(fudan_login, "_load_login", return_value=("user", "secret")):
            self.assertEqual(login.try_submit(tab), "submitted")
            self.assertEqual(login.try_submit(tab), "submitted")

        self.assertEqual(len(tab.calls), 2)

    def test_missing_credentials_require_manual_login(self):
        tab = FakeLoginTab(self.URL, ["ready"])

        with patch.object(fudan_login, "_load_login", return_value=None):
            self.assertEqual(PasswordLogin(FUDAN).try_submit(tab), "manual")

    def test_verification_field_requires_manual_login(self):
        tab = FakeLoginTab(self.URL, ["verification"])

        with patch.object(fudan_login, "_load_login", side_effect=AssertionError("credentials loaded")):
            self.assertEqual(PasswordLogin(FUDAN).try_submit(tab), "manual")

    def test_retry_then_manual(self):
        tab = FakeLoginTab(self.URL, ["ready", "not-submitted", "ready", "not-submitted"])
        login = PasswordLogin(FUDAN)

        with patch.object(fudan_login, "_load_login", return_value=("user", "secret")), \
                patch.object(fudan_login, "monotonic", side_effect=[0, 1, 3]):
            self.assertEqual(login.try_submit(tab), "retry")
            self.assertEqual(login.try_submit(tab), "retry")
            self.assertEqual(login.try_submit(tab), "manual")

    def test_not_on_login_page_is_idle(self):
        tab = FakeLoginTab("https://example.org/article")

        self.assertEqual(PasswordLogin(FUDAN).try_submit(tab), "idle")
        self.assertEqual(tab.calls, [])


class LoginFocusTests(unittest.TestCase):
    def wait(self, tab, stopped, *, school=FUDAN, try_submit=None):
        class FakeLogin:
            def __init__(self, school):
                pass

            def try_submit(self, tab):
                return try_submit(stopped)

        browser = SimpleNamespace(get_tabs=lambda: [tab])
        with patch.object(institution_collect, "PasswordLogin", FakeLogin), \
                patch.object(institution_collect, "focus_tab") as focus:
            with self.assertRaises(CancelledError):
                institution_collect._wait_for_publisher_access(
                    browser, "https://doi.org/10.1234/test", "10.1234/test", set(),
                    initial=tab, stopped=stopped, webvpn_url="https://webvpn.fudan.edu.cn/",
                    reuse_webvpn=True, school=school,
                )
        return focus

    def tab(self, url):
        return SimpleNamespace(
            tab_id="tab",
            url=url,
            set=SimpleNamespace(load_mode=SimpleNamespace(none=lambda: None)),
        )

    def test_auto_login_does_not_focus_the_browser(self):
        stopped = Event()

        def submitted(event):
            event.set()
            return "submitted"

        focus = self.wait(self.tab("https://id.fudan.edu.cn/ac"), stopped, try_submit=submitted)

        focus.assert_not_called()

    def test_szu_wecom_verification_keeps_manual_focus(self):
        stopped = Event()
        tab = self.tab("https://open.weixin.qq.com/")

        class FakeLogin:
            def __init__(self, school):
                pass

            def try_submit(self, tab):
                raise AssertionError("WeCom verification must not use auto login")

        browser = SimpleNamespace(get_tabs=lambda: [tab])
        with patch.object(institution_collect, "PasswordLogin", FakeLogin), \
                patch.object(institution_collect, "focus_tab",
                             side_effect=lambda browser, tab: stopped.set()) as focus:
            with self.assertRaises(CancelledError):
                institution_collect._wait_for_publisher_access(
                    browser, "https://doi.org/10.1234/test", "10.1234/test", set(),
                    initial=tab, stopped=stopped, webvpn_url="https://webvpn.fudan.edu.cn/",
                    reuse_webvpn=True, school=SZU,
                )

        focus.assert_called_once()


if __name__ == "__main__":
    unittest.main()
