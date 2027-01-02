"""Offline checks for automatic school login and manual-verification prompts."""

import unittest
from concurrent.futures import CancelledError
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch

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
    def panel_flow(self, steps, *, asco=False):
        url = "https://ascopubs.org/doi/10.1200/jco-24-01532" if asco else "https://id.elsevier.com/as/authorization.oauth2"
        tab = self.tab(url)
        tab.get_frames = lambda *args, **kwargs: []
        controls = []
        states = []
        for action in steps:
            control = Mock()
            control.click.return_value = True
            controls.append(control)
            states.append([{"action": action, "challenge": False, "startedAt": 1}, control])
        tab.run_js = Mock(side_effect=states)
        browser = SimpleNamespace(get_tabs=lambda: [tab])
        with patch.object(institution_collect, "sleep") as sleep, \
                patch.object(institution_collect, "monotonic", side_effect=lambda: sleep.call_count * 1.5):
            result = institution_collect._wait_for_publisher_access(
                browser, "https://doi.org/10.1234/test", "10.1234/test", set(),
                initial=tab, navigate=False, atypon=asco,
            )
        self.assertIs(result, tab)
        return [c.click.call_count for c in controls]

    def test_cookie_rechecks_confirmation_and_stops_after_closing(self):
        self.assertEqual(self.panel_flow(["cookie_settings", "cookie_confirm", "cookie_confirm", "download"]),
                         [1, 1, 1, 0])

    def test_cookie_stuck_has_bounded_retries(self):
        with self.assertRaisesRegex(RuntimeError, "Cookie 弹窗"):
            self.panel_flow(["cookie_confirm"] * 4)

    def test_asco_retries_stuck_button_until_login_appears(self):
        steps = ["asco_get_access"] * 3 + ["atypon_institution", "download"]
        self.assertEqual(self.panel_flow(steps, asco=True), [1, 0, 1, 1, 0])

    def test_asco_stuck_button_has_bounded_retries(self):
        with self.assertRaisesRegex(RuntimeError, "ASCO Get Access.*3 次"):
            self.panel_flow(["asco_get_access"] * 7, asco=True)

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

    def test_validate_user_pauses_institution_login_until_title_changes(self):
        self.check_manual_title("https://id.elsevier.com/as/authorization.oauth2", "Validate User")

    def test_jnccn_title_pauses_until_redirect_to_publisher(self):
        self.check_manual_title("https://jnccn.org/", "Let's confirm you are human")
        self.check_manual_title("https://www.jnccn.org/", "我们需要确认您是人类")

    def check_manual_title(self, url, title):
        tab = self.tab(url)
        tab.title = title
        tab.run_js = Mock(return_value={"challenge": False, "action": "download"})
        browser = SimpleNamespace(get_tabs=lambda: [tab])
        def redirect(_):
            tab.title = "Article"
            tab.url = "https://id.elsevier.com/as/authorization.oauth2"

        with patch.object(institution_collect, "sleep", side_effect=redirect), \
                patch.object(institution_collect, "focus_tab") as focus, \
                patch.object(institution_collect, "CloudflareClicker") as clicker:
            result = institution_collect._wait_for_publisher_access(
                browser, "https://doi.org/10.1234/test", "10.1234/test", set(), initial=tab, navigate=False)
        self.assertIs(result, tab)
        focus.assert_called_once_with(browser, tab)
        clicker.assert_not_called()

    def test_auto_login_does_not_focus_the_browser(self):
        stopped = Event()

        def submitted(event):
            event.set()
            return "submitted"

        focus = self.wait(self.tab("https://id.fudan.edu.cn/ac"), stopped, try_submit=submitted)

        focus.assert_not_called()

    def test_szu_rechecks_password_form_after_manual_step(self):
        stopped = Event()
        tab = self.tab("https://authserver.szu.edu.cn/authserver/login?service=library")
        tab.run_js = Mock(side_effect=[True, False])
        browser = SimpleNamespace(get_tabs=lambda: [tab])

        def submit(current):
            stopped.set()
            return "submitted"

        with patch.object(PasswordLogin, "try_submit", side_effect=submit) as login, \
                patch.object(institution_collect, "sleep"), patch.object(institution_collect, "focus_tab") as focus:
            with self.assertRaises(CancelledError):
                institution_collect._wait_for_publisher_access(
                    browser, "https://doi.org/10.1234/test", "10.1234/test", set(),
                    initial=tab, stopped=stopped, webvpn_url="https://webvpn.fudan.edu.cn/",
                    reuse_webvpn=True, school=SZU,
                )
        focus.assert_called_once()
        login.assert_called_once_with(tab)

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
