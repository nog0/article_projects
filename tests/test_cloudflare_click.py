"""Offline checks for the Cloudflare pointer-click coordination."""

import os
import subprocess
import sys
import threading
import unittest
from contextlib import redirect_stderr
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

import cloudflare_click


PROJECT_ROOT = Path(__file__).resolve().parents[1]


class FakeTab:
    def __init__(self, events, *, focused=True, minimized=False, dpr=1.25):
        self.events = events
        self.focused = focused
        self.dpr = dpr
        self.rect = SimpleNamespace(
            window_state="minimized" if minimized else "normal",
            viewport_location=(0, 0),
            viewport_size=(1600, 900),
        )
        self.set = SimpleNamespace(window=SimpleNamespace(normal=self._restore))

    def _restore(self):
        self.events.append(("restore",))
        self.rect.window_state = "normal"

    def run_js(self, script, timeout=None):
        if "devicePixelRatio" in script:
            return self.dpr
        if "visibilityState" in script:
            return [True, self.focused]
        raise AssertionError(script)

    def run_cdp(self, command, **kwargs):
        self.events.append(("cdp", command))
        return {}


class FakeBrowser:
    process_id = 4242

    def __init__(self, events):
        self.events = events

    def activate_tab(self, tab):
        assert cloudflare_click._INTERACTION_LOCK.locked()
        self.events.append(("activate",))


class FakePointer:
    def __init__(self, events):
        self.events = events

    def size(self):
        return 1920, 1080

    def screen_rect(self):
        return 0, 0, 1920, 1080

    def move_to(self, x, y, duration=0.0):
        assert cloudflare_click._INTERACTION_LOCK.locked()
        self.events.append(("move", x, y, duration))

    def click(self):
        assert cloudflare_click._INTERACTION_LOCK.locked()
        self.events.append(("click",))


class FakeIframe:
    rect = SimpleNamespace(screen_location=(100.0, 200.0))


class CloudflareClickerTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        environment = patch.dict(os.environ, {"XDG_STATE_HOME": str(self.root)})
        environment.start()
        self.addCleanup(environment.stop)

    def make_clicker(self, *, focused=True, minimized=False):
        events = []
        tab = FakeTab(events, focused=focused, minimized=minimized)
        browser = FakeBrowser(events)
        pointer = FakePointer(events)
        return events, tab, cloudflare_click.CloudflareClicker(tab, browser, "10.1234/test"), pointer

    def run_click(self, clicker, pointer):
        with patch.object(cloudflare_click, "FOCUS_SETTLE", 0.0), \
                patch.object(cloudflare_click, "CLICK_SETTLE", 0.0), \
                patch.object(cloudflare_click, "_activate_window_os", return_value=False), \
                patch.object(cloudflare_click, "wait_for_cf_checkbox",
                             return_value=(FakeIframe(), object())), \
                patch.object(cloudflare_click, "_get_pointer", return_value=pointer):
            return clicker.try_click()

    def test_click_uses_scaled_checkbox_offset(self):
        events, _, clicker, pointer = self.make_clicker()

        self.assertTrue(self.run_click(clicker, pointer))

        moves = [event for event in events if event[0] == "move"]
        self.assertEqual(moves, [("move", 137.5, 240.0, 0.3)])
        kinds = [event[0] for event in events if event[0] in {"activate", "move", "click"}]
        self.assertEqual(kinds, ["activate", "move", "click"])
        self.assertEqual(clicker._clicks, 1)

    def test_click_is_skipped_when_page_has_no_focus(self):
        events, tab, clicker, pointer = self.make_clicker(focused=False)

        self.assertFalse(self.run_click(clicker, pointer))
        self.assertFalse(any(event[0] in {"move", "click"} for event in events))
        self.assertFalse(clicker._done)

        tab.focused = True
        clicker._next_attempt = 0.0
        self.assertTrue(self.run_click(clicker, pointer))
        self.assertTrue(any(event[0] == "click" for event in events))

    def test_minimized_window_is_restored_before_activation(self):
        events, _, clicker, pointer = self.make_clicker(minimized=True)

        self.assertTrue(self.run_click(clicker, pointer))

        self.assertEqual([event[0] for event in events[:2]], ["restore", "activate"])

    def test_clicker_fronts_the_browser_before_detecting_the_widget(self):
        events, _, clicker, _ = self.make_clicker()

        with patch.object(cloudflare_click, "FOCUS_SETTLE", 0.0), \
                patch.object(cloudflare_click, "_activate_window_os", return_value=False), \
                patch.object(cloudflare_click, "wait_for_cf_checkbox", return_value=(None, None)), \
                patch.object(cloudflare_click, "_get_pointer",
                             side_effect=AssertionError("pointer must not be requested")):
            self.assertFalse(clicker.try_click())

        self.assertIn(("activate",), events)
        self.assertFalse(clicker._done)

    def test_linux_pointer_does_not_fall_back_to_pyautogui(self):
        stderr = StringIO()
        with patch.object(cloudflare_click, "IS_LINUX", True), \
                patch.object(cloudflare_click, "_X11Pointer", side_effect=RuntimeError("no display")), \
                patch.object(cloudflare_click, "_PyAutoGUIPointer") as fallback, \
                patch.object(cloudflare_click, "_pointer", None), \
                patch.object(cloudflare_click, "_pointer_checked", False), \
                redirect_stderr(stderr):
            pointer = cloudflare_click._get_pointer()

        self.assertIsNone(pointer)
        fallback.assert_not_called()
        self.assertIn("X11: RuntimeError: no display", stderr.getvalue())

    def test_interaction_lock_is_shared_across_processes(self):
        script = (
            "import time\n"
            "from cloudflare_click import interaction_guard\n"
            "with interaction_guard():\n"
            "    print('locked', flush=True)\n"
            "    time.sleep(1)\n"
        )
        env = os.environ.copy()
        env["PYTHONPATH"] = str(PROJECT_ROOT) + os.pathsep + env.get("PYTHONPATH", "")
        holder = subprocess.Popen(
            [sys.executable, "-c", script], cwd=PROJECT_ROOT, env=env,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )

        def cleanup():
            if holder.poll() is None:
                holder.kill()
            holder.wait(5)
            holder.stdout.close()
            holder.stderr.close()

        self.addCleanup(cleanup)

        self.assertEqual(holder.stdout.readline().strip(), "locked")
        acquired = threading.Event()

        def contender():
            with cloudflare_click.interaction_guard():
                acquired.set()

        thread = threading.Thread(target=contender, daemon=True)
        thread.start()
        self.assertFalse(acquired.wait(0.2))
        self.assertTrue(acquired.wait(5))
        thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(holder.wait(5), 0)


if __name__ == "__main__":
    unittest.main()
