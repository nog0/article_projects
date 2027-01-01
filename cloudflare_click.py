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
import os
from pathlib import Path
import sys
import threading
import time

from runtime_platform import IS_LINUX, IS_WINDOWS

CLOUDFLARE_IFRAME_LOCATOR = 'css:iframe[src^="https://challenges.cloudflare.com/"]'
# Click point of the checkbox relative to the top-left of the standard Turnstile
# iframe, in CSS pixels.
CHECKBOX_OFFSET = (30, 32)
MIN_IFRAME_HEIGHT = 60
DETECT_TIMEOUT = 1.5
FOCUS_SETTLE = 0.35
CLICK_COOLDOWN = 8.0
MAX_CLICKS = 6
CLICK_SETTLE = 0.1

# Serializes browser-window creation, activation, closure, and real pointer
# clicks: only one browser window can be in front of the cursor at a time when
# several Chrome instances are active. The thread lock covers this process; the
# file lock also covers other collector processes of the same user, because the
# foreground window and the system pointer are shared across them.
_INTERACTION_LOCK = threading.Lock()
_POINTER_LOCK = threading.Lock()
_pointer = None
_pointer_checked = False
_INTERACTION_LOCK_NAME = "browser-interaction.lock"


def _interaction_lock_path():
    root = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
    directory = root / "article-projects"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = directory / _INTERACTION_LOCK_NAME
    if path.is_symlink():
        raise RuntimeError("浏览器交互锁文件不能为符号链接")
    return path


@contextmanager
def _interaction_file_lock():
    path = _interaction_lock_path()
    with path.open("a+b") as file:
        if IS_WINDOWS:
            import msvcrt
            file.seek(0)
            while True:
                try:
                    msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    time.sleep(0.05)
            try:
                yield
            finally:
                file.seek(0)
                msvcrt.locking(file.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(file, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(file, fcntl.LOCK_UN)


@contextmanager
def interaction_guard():
    """Serialize browser window operations and pointer clicks across processes."""
    with _INTERACTION_LOCK:
        with _interaction_file_lock():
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

    def screen_rect(self):
        return 0, 0, self._size[0], self._size[1]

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
        _enable_windows_dpi_awareness()
        import pyautogui

        self._gui = pyautogui

    def size(self):
        return self._gui.size()

    def screen_rect(self):
        if IS_WINDOWS:
            import ctypes
            user32 = ctypes.windll.user32
            left = user32.GetSystemMetrics(76)
            top = user32.GetSystemMetrics(77)
            width = user32.GetSystemMetrics(78)
            height = user32.GetSystemMetrics(79)
            if width > 0 and height > 0:
                return left, top, left + width, top + height
        width, height = self._gui.size()
        return 0, 0, width, height

    def move_to(self, x, y, duration=0.0):
        self._gui.moveTo(x, y, duration=duration)

    def click(self):
        self._gui.click()


def _enable_windows_dpi_awareness():
    """Make PyAutoGUI use physical pixels, matching DPR-scaled screen locations."""
    if not IS_WINDOWS:
        return
    import ctypes
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def _windows_find_browser_window(browser, tab):
    """Find the Chrome top-level window that owns this browser's tab."""
    if not IS_WINDOWS:
        return None
    process_id = getattr(browser, "process_id", None)
    if not process_id:
        return None
    try:
        target_title = str(tab.title or "").strip().casefold()
    except Exception:
        target_title = ""

    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    enum_windows_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user32.EnumWindows.argtypes = [enum_windows_proc, wintypes.LPARAM]
    user32.EnumWindows.restype = wintypes.BOOL
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetClassNameW.restype = ctypes.c_int
    user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    user32.GetWindowTextLengthW.restype = ctypes.c_int
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowTextW.restype = ctypes.c_int
    user32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
    user32.GetWindow.restype = wintypes.HWND
    user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    user32.GetWindowRect.restype = wintypes.BOOL

    candidates = []

    def collect(hwnd, _):
        try:
            if not user32.IsWindowVisible(hwnd):
                return True
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value != process_id:
                return True
            class_name = ctypes.create_unicode_buffer(128)
            user32.GetClassNameW(hwnd, class_name, len(class_name))
            if not class_name.value.startswith("Chrome_WidgetWin"):
                return True
            length = user32.GetWindowTextLengthW(hwnd)
            title = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, title, length + 1)
            rect = wintypes.RECT()
            user32.GetWindowRect(hwnd, ctypes.byref(rect))
            area = max(0, rect.right - rect.left) * max(0, rect.bottom - rect.top)
            owned = bool(user32.GetWindow(hwnd, 4))  # GW_OWNER
            candidates.append((hwnd, title.value, area, owned))
        except Exception:
            pass
        return True

    callback = enum_windows_proc(collect)
    user32.EnumWindows(callback, 0)
    if not candidates:
        return None

    def rank(candidate):
        _, title, area, owned = candidate
        title_matches = bool(target_title) and target_title in title.casefold()
        return not owned, title_matches, area

    return max(candidates, key=rank)[0]


def _windows_activate_window(hwnd):
    """Raise and focus a Chrome window, trying to get past the foreground lock."""
    if not IS_WINDOWS or not hwnd:
        return False

    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wintypes.BOOL
    user32.IsIconic.argtypes = [wintypes.HWND]
    user32.IsIconic.restype = wintypes.BOOL
    user32.SetWindowPos.argtypes = [
        wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
        ctypes.c_int, ctypes.c_int, ctypes.c_uint,
    ]
    user32.SetWindowPos.restype = wintypes.BOOL
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.restype = wintypes.BOOL
    user32.BringWindowToTop.argtypes = [wintypes.HWND]
    user32.BringWindowToTop.restype = wintypes.BOOL
    user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
    user32.AttachThreadInput.restype = wintypes.BOOL
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.GetForegroundWindow.argtypes = []
    user32.GetForegroundWindow.restype = wintypes.HWND
    kernel32.GetCurrentThreadId.restype = wintypes.DWORD

    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, 9)  # SW_RESTORE
    else:
        user32.ShowWindow(hwnd, 5)  # SW_SHOW
    flags = 0x0001 | 0x0002 | 0x0040  # SWP_NOSIZE | SWP_NOMOVE | SWP_SHOWWINDOW
    user32.SetWindowPos(hwnd, wintypes.HWND(0), 0, 0, 0, 0, flags)
    user32.SetForegroundWindow(hwnd)
    if user32.GetForegroundWindow() == hwnd:
        return True

    foreground = user32.GetForegroundWindow()
    if foreground:
        pid = wintypes.DWORD()
        foreground_thread = user32.GetWindowThreadProcessId(foreground, ctypes.byref(pid))
        current_thread = kernel32.GetCurrentThreadId()
        if (foreground_thread and foreground_thread != current_thread
                and user32.AttachThreadInput(current_thread, foreground_thread, True)):
            try:
                user32.BringWindowToTop(hwnd)
                user32.SetForegroundWindow(hwnd)
            finally:
                user32.AttachThreadInput(current_thread, foreground_thread, False)
            if user32.GetForegroundWindow() == hwnd:
                return True

    switch = getattr(user32, "SwitchToThisWindow", None)
    if switch is not None:
        try:
            switch.argtypes = [wintypes.HWND, wintypes.BOOL]
            switch.restype = None
            switch(hwnd, True)
            if user32.GetForegroundWindow() == hwnd:
                return True
        except Exception:
            pass

    # Leave the window raised even if Windows still refuses keyboard focus.
    user32.SetWindowPos(hwnd, wintypes.HWND(-1), 0, 0, 0, 0, flags)
    user32.SetWindowPos(hwnd, wintypes.HWND(-2), 0, 0, 0, 0, flags)
    user32.SetForegroundWindow(hwnd)
    return user32.GetForegroundWindow() == hwnd


def _activate_window_os(browser, tab):
    """Bring the OS window to the foreground on platforms that support it."""
    if not IS_WINDOWS:
        return False
    try:
        hwnd = _windows_find_browser_window(browser, tab)
        if hwnd is None:
            return False
        return _windows_activate_window(hwnd)
    except Exception:
        return False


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
        else:
            try:
                _pointer = _PyAutoGUIPointer()
                return _pointer
            except Exception as error:
                problems.append(f"PyAutoGUI: {type(error).__name__}: {error}")
        _pointer = None
        print("Cloudflare 自动点击不可用（" + "；".join(problems) + "），将等待手动完成验证。",
              file=sys.stderr, flush=True)
        return None


def _activate_tab(browser, tab):
    """Restore and activate the tab's window before a pointer click."""
    try:
        if tab.rect.window_state == "minimized":
            tab.set.window.normal()
    except Exception:
        pass
    # Select the target tab first; the OS helper only raises its window.
    browser.activate_tab(tab)
    _activate_window_os(browser, tab)


def _page_has_focus(tab):
    """Whether the tab is visible and its page has keyboard focus."""
    try:
        state = tab.run_js(
            "return [document.visibilityState === 'visible', document.hasFocus()];",
            timeout=2,
        )
        return bool(state[0] and state[1])
    except Exception:
        return False


def focus_tab(browser, tab):
    """Bring one tab/window to the front while no other click is in progress."""
    with interaction_guard():
        _activate_tab(browser, tab)


def close_tab(tab):
    """Close one tab while no click is in progress."""
    with interaction_guard():
        tab.close()


class CloudflareClicker:
    """Click the Cloudflare checkbox for one verification episode."""

    def __init__(self, tab, browser, article_id):
        self._tab = tab
        self._browser = browser
        self._article_id = article_id
        self._next_attempt = 0.0
        self._clicks = 0
        self._done = False
        self._focus_warned = False

    def try_click(self, stopped=None):
        if self._done:
            return False
        if stopped is not None and stopped.is_set():
            return False
        now = time.monotonic()
        if now < self._next_attempt:
            return False
        self._next_attempt = now + CLICK_COOLDOWN

        with interaction_guard():
            if self._done or (stopped is not None and stopped.is_set()):
                return False
            try:
                # The click must land on the focused Chrome window; re-read the
                # iframe position after raising it because the window may move.
                _activate_tab(self._browser, self._tab)
                time.sleep(FOCUS_SETTLE)
                if not _page_has_focus(self._tab):
                    # Window managers can apply activation asynchronously.
                    _activate_tab(self._browser, self._tab)
                    time.sleep(FOCUS_SETTLE)
                    if not _page_has_focus(self._tab):
                        self._note_focus_skip()
                        return False

                # Bring the verification page forward before looking for the
                # widget: a background tab may not have rendered the iframe yet.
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

                screen_x, screen_y = cf_iframe.rect.screen_location
                scale = self._device_pixel_ratio()
                target_x = screen_x + CHECKBOX_OFFSET[0] * scale
                target_y = screen_y + CHECKBOX_OFFSET[1] * scale
                left, top, right, bottom = pointer.screen_rect()
                if not (left <= target_x < right and top <= target_y < bottom):
                    raise RuntimeError(
                        f"复选框屏幕坐标 ({target_x:.0f}, {target_y:.0f}) 超出可用桌面 "
                        f"({left}, {top})–({right}, {bottom})"
                    )

                pointer.move_to(target_x, target_y, duration=0.3)
                time.sleep(0.1)
                if not _page_has_focus(self._tab):
                    self._note_focus_skip()
                    return False
                pointer.click()
                time.sleep(CLICK_SETTLE)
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

    def _note_focus_skip(self):
        if self._focus_warned:
            return
        self._focus_warned = True
        print(f"{self._article_id} 未能确认目标 Chrome 页面在前台，跳过本次自动点击，稍后重试。",
              file=sys.stderr, flush=True)

    def _device_pixel_ratio(self):
        try:
            value = float(self._tab.run_js("return window.devicePixelRatio;", timeout=2) or 1)
        except Exception:
            return 1.0
        return value if value > 0 else 1.0
