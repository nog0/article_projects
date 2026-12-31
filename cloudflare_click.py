"""Auto-click the Cloudflare Turnstile checkbox while waiting for verification.

The checkbox lives in a closed shadow root inside a cross-origin iframe, so a
synthesized DOM click is unreliable. After the widget has fully loaded, this
module performs a real pointer click: XTEST on Linux (python-xlib), PyAutoGUI on
other platforms. Detection follows the standalone vfs_forgot_password.py script.
If no pointer backend or display is available, the collector keeps its original
manual-verification wait.
"""

from __future__ import annotations

from contextlib import contextmanager
import sys
import threading
import time

from runtime_platform import IS_LINUX

CLOUDFLARE_IFRAME_LOCATOR = 'css:iframe[src^="https://challenges.cloudflare.com/"]'
# Center of the checkbox inside the standard Turnstile iframe, in CSS pixels.
CHECKBOX_OFFSET = (30, 32)
MIN_IFRAME_HEIGHT = 60
DETECT_TIMEOUT = 1.5
FOCUS_SETTLE = 0.35
CLICK_COOLDOWN = 8.0
MAX_CLICKS = 6

# Serializes browser-window creation, activation, closure, and real pointer
# clicks: only one browser window can be in front of the cursor at a time when
# several Chrome instances are active.
_INTERACTION_LOCK = threading.Lock()
_POINTER_LOCK = threading.Lock()
_pointer = None
_pointer_checked = False


@contextmanager
def interaction_guard():
    """Serialize browser window operations with Cloudflare pointer clicks."""
    with _INTERACTION_LOCK:
        yield


def wait_for_cf_checkbox(tab, timeout=15):
    """Wait until the Cloudflare iframe and its checkbox are ready, then return both."""
    from DrissionPage.errors import ContextLostError, ElementLostError

    start = time.monotonic()
    while time.monotonic() - start < timeout:
        try:
            cf_iframe = tab.ele(CLOUDFLARE_IFRAME_LOCATOR, timeout=1)
            if not cf_iframe or cf_iframe.rect.size[1] < MIN_IFRAME_HEIGHT:
                time.sleep(0.5)
                continue

            cf_iframe.wait.doc_loaded(timeout=2)

            body = cf_iframe.ele("tag:body", timeout=0.5)
            if not body:
                time.sleep(0.5)
                continue

            shadow_root = body.shadow_root
            if not shadow_root:
                time.sleep(0.5)
                continue

            # The shadow root is closed; a CSS selector is required inside it.
            checkbox = shadow_root.ele('css:input[type="checkbox"]', timeout=0.5)
            if checkbox and checkbox.states.is_displayed:
                return cf_iframe, checkbox
        except (ContextLostError, ElementLostError, TimeoutError):
            # The iframe may reload or rebuild its nodes while it is initializing.
            pass

        time.sleep(0.5)
    return None, None


class _X11Pointer:
    """Real pointer events through the XTEST extension (Linux graphical desktop)."""

    def __init__(self):
        from Xlib import X, display
        from Xlib.ext import xtest

        self._X = X
        self._xtest = xtest
        self._display = display.Display()
        if not self._display.query_extension("XTEST"):
            self._display.close()
            raise RuntimeError("X server does not provide the XTEST extension")
        screen = self._display.screen()
        self._size = screen.width_in_pixels, screen.height_in_pixels

    def size(self):
        return self._size

    def position(self):
        pointer = self._display.screen().root.query_pointer()
        return pointer.root_x, pointer.root_y

    def move_to(self, x, y, duration=0.0):
        target_x, target_y = int(round(x)), int(round(y))
        steps = max(1, int(duration / 0.02))
        start_x, start_y = self.position()
        for step in range(1, steps + 1):
            px = round(start_x + (target_x - start_x) * step / steps)
            py = round(start_y + (target_y - start_y) * step / steps)
            self._xtest.fake_input(self._display, self._X.MotionNotify, x=int(px), y=int(py))
            self._display.sync()
            if step < steps:
                time.sleep(0.02)

    def click(self):
        self._xtest.fake_input(self._display, self._X.ButtonPress, 1)
        self._display.sync()
        time.sleep(0.05)
        self._xtest.fake_input(self._display, self._X.ButtonRelease, 1)
        self._display.sync()


class _PyAutoGUIPointer:
    def __init__(self):
        import pyautogui

        self._gui = pyautogui

    def size(self):
        return self._gui.size()

    def move_to(self, x, y, duration=0.0):
        self._gui.moveTo(x, y, duration=duration)

    def click(self):
        self._gui.click()


def _get_pointer():
    global _pointer, _pointer_checked
    with _POINTER_LOCK:
        if _pointer_checked:
            return _pointer
        _pointer_checked = True
        problems = []
        if IS_LINUX:
            try:
                _pointer = _X11Pointer()
                return _pointer
            except Exception as error:
                problems.append(f"X11: {type(error).__name__}: {error}")
        try:
            _pointer = _PyAutoGUIPointer()
            return _pointer
        except Exception as error:
            problems.append(f"PyAutoGUI: {type(error).__name__}: {error}")
        _pointer = None
        print("Cloudflare 自动点击不可用（" + "；".join(problems) + "），将等待手动完成验证。",
              file=sys.stderr, flush=True)
        return None


def focus_tab(browser, tab):
    """Bring one tab/window to the front while no other click is in progress."""
    with interaction_guard():
        browser.activate_tab(tab)


class CloudflareClicker:
    """Click the Cloudflare checkbox for one verification episode."""

    def __init__(self, tab, browser, article_id):
        self._tab = tab
        self._browser = browser
        self._article_id = article_id
        self._next_attempt = 0.0
        self._clicks = 0
        self._done = False

    def try_click(self, stopped=None):
        if self._done:
            return False
        if stopped is not None and stopped.is_set():
            return False
        now = time.monotonic()
        if now < self._next_attempt:
            return False
        self._next_attempt = now + CLICK_COOLDOWN

        try:
            cf_iframe, _ = wait_for_cf_checkbox(self._tab, timeout=DETECT_TIMEOUT)
        except Exception:
            return False
        if cf_iframe is None:
            return False

        pointer = _get_pointer()
        if pointer is None:
            self._done = True
            return False

        with interaction_guard():
            if self._done or (stopped is not None and stopped.is_set()):
                return False
            try:
                # The click must land on the focused Chrome window; re-read the
                # iframe position after raising it because the window may move.
                self._browser.activate_tab(self._tab)
                time.sleep(FOCUS_SETTLE)
                cf_iframe, _ = wait_for_cf_checkbox(self._tab, timeout=DETECT_TIMEOUT)
                if cf_iframe is None:
                    return False

                screen_x, screen_y = cf_iframe.rect.screen_location
                scale = self._device_pixel_ratio()
                target_x = screen_x + CHECKBOX_OFFSET[0] * scale
                target_y = screen_y + CHECKBOX_OFFSET[1] * scale
                width, height = pointer.size()
                if not (0 <= target_x < width and 0 <= target_y < height):
                    raise RuntimeError(
                        f"复选框屏幕坐标 ({target_x:.0f}, {target_y:.0f}) 超出屏幕 {width}x{height}"
                    )

                pointer.move_to(target_x, target_y, duration=0.3)
                time.sleep(0.1)
                pointer.click()
            except Exception as error:
                self._done = True
                print(f"{self._article_id} 自动点击 Cloudflare 复选框失败：{type(error).__name__}: {error}。"
                      "请手动完成验证。", file=sys.stderr, flush=True)
                return False

            self._clicks += 1

        if self._clicks >= MAX_CLICKS:
            self._done = True
            print(f"{self._article_id} 已自动点击 Cloudflare 复选框 {self._clicks} 次，仍检测到人机验证，"
                  "请手动完成验证。", file=sys.stderr, flush=True)
        else:
            print(f"{self._article_id} 已自动点击 Cloudflare 复选框（第 {self._clicks} 次）。", flush=True)
        return True

    def _device_pixel_ratio(self):
        try:
            value = float(self._tab.run_js("return window.devicePixelRatio;", timeout=2) or 1)
        except Exception:
            return 1.0
        return value if value > 0 else 1.0
