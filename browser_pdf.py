"""Collect article PDFs in a visible Chrome tab."""

import argparse
import os
import sys
from concurrent.futures import CancelledError
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path
from socket import socket
from tempfile import TemporaryDirectory
from time import monotonic, sleep

import domain_limits
from cloudflare_click import CloudflareClicker, focus_tab, interaction_guard
from fudan_login import SZU_MANUAL_HOSTS
from oa_archive import is_pdf
from runtime_platform import DEFAULT_CHROME_PROXY


DEFAULT_PORT = 9222
DEFAULT_PROXY = os.getenv("ARTICLE_CHROME_PROXY", DEFAULT_CHROME_PROXY)
# Keep campus SSO, institution discovery and WeCom on the same direct connection.
INSTITUTION_DIRECT_DOMAINS = (
    "edu.cn", "carsi.cn", "openathens.net", "sams-sigma.com",
    "wayf.springernature.com", "sp.nature.com", "idp.nature.com",
    "sp.springer.com", "idp.springer.com", "id.elsevier.com", "auth.elsevier.com",
    "login.wolterskluwer.com", "weixin.qq.com",
)
PROXY_BYPASS_LIST = ";".join(
    [rule for domain in INSTITUTION_DIRECT_DOMAINS for rule in (domain, f"*.{domain}")]
    + sorted(SZU_MANUAL_HOSTS)
)
PAGE_TIMEOUT = 120
DOWNLOAD_TIMEOUT = 60
PDF_START_TIMEOUT = 12
PDF_MENU_RETRY_DELAY = 2
VERIFICATION_TIMEOUT = 600
RECAPTCHA_PROMPT = "手动完成 Google reCAPTCHA 验证"
JNCCN_PROMPT = "手动完成 JNCCN 人机验证"

class PaidAccessError(PermissionError):
    """The publisher shows that the article requires purchase or subscription."""


class InstitutionalSubscriptionError(PaidAccessError):
    """The active institution does not provide access to the article."""

    def __init__(self, article_id, institution):
        super().__init__(f"{article_id} 的正文不在{institution}的订阅范围内，跳过。")


class ArticleMismatchError(RuntimeError):
    """The publisher resolved the request to another article's DOI."""


class PdfReturnedToArticleError(RuntimeError):
    """The publisher repeatedly returned to the article without a download."""


class VerificationTimeoutError(TimeoutError):
    """Manual browser verification did not finish within the wait window."""


PAGE_STATE_JS = """
const responseStatus = performance.getEntriesByType('navigation')[0]?.responseStatus;
const title = document.title.trim();
const elsevierPdfVerification = /^security verification$/i.test(title) && (
    location.hostname === 'pdf.sciencedirectassets.com' ||
    (/^(?:www\\.)?sciencedirect\\.com$/.test(location.hostname) && /\\/pdfft\\/?$/.test(location.pathname))
);
// Cloudflare also sets _cf_chl_opt during background checks on healthy article pages.
const recaptcha = /^validate user$/i.test(title);
const jnccnVerification = ['jnccn.org', 'www.jnccn.org'].includes(location.hostname) &&
    ["Let's confirm you are human", "我们需要确认您是人类"].includes(title);
const challenge = recaptcha || jnccnVerification || elsevierPdfVerification ||
    /^(just a moment|checking your browser|attention required|verify (that )?you are human)/i.test(title) ||
    (responseStatus >= 400 && Boolean(window._cf_chl_opt)) || Boolean(document.querySelector(
        '#challenge-form, #cf-challenge-running, iframe[src*="challenges.cloudflare.com"]'
    ));
const unsupportedBrowser = !recaptcha && !jnccnVerification &&
    (challenge || location.hostname === 'webvpn.fudan.edu.cn') &&
    /浏览器不支持|browser (?:is )?(?:not supported|unsupported)/i.test(document.body?.innerText || '') &&
    /Cloudflare|所需的安全验证/i.test(document.body?.innerText || '');
const page = {
    unsupportedBrowser,
    recaptcha,
    jnccnVerification,
    challenge,
    quotaHost: location.hostname,
    quotaStatus: responseStatus,
    quotaArticle: !challenge && Boolean(document.querySelector('meta[name="citation_doi" i]')?.content),
    inlinePdf: document.contentType === 'application/pdf',
    startedAt: performance.timeOrigin,
    pdfUrl: null,
    articleReady: false,
};
if (unsupportedBrowser || challenge || page.inlinePdf) return page;
"""

ONE_TRUST_COOKIE_JS = """
function oneTrustCookie() {
    const shown = element => element && !!element.getClientRects().length &&
        getComputedStyle(element).visibility === 'visible' &&
        !element.closest('[inert], [aria-hidden="true"]');
    const enabled = element => shown(element) && !element.matches(':disabled, [aria-disabled="true"]');
    const banner = document.querySelector('#onetrust-banner-sdk');
    const preferences = document.querySelector('#onetrust-pc-sdk');
    const preferencesOpen = shown(preferences);
    if (!preferencesOpen && !shown(banner) && !shown(document.querySelector('.onetrust-pc-dark-filter'))) {
        return null;
    }
    const normalize = value => (value || '').trim().replace(/\\s+/g, ' ');
    const control = preferencesOpen
        ? [...preferences.querySelectorAll('button, input[type="button"], input[type="submit"]')].find(button => enabled(button) &&
            (button.matches('.save-preference-btn-handler, #save-preference-btn-handler') ||
             [button.innerText, button.getAttribute('aria-label'), button.title, button.value]
                .some(value => /^(?:confirm my choices|save settings|确认我的选择|保存设置|保存我的选择|確認我的選擇|儲存設定)$/i.test(normalize(value)))))
        : banner?.querySelector('#onetrust-pc-btn-handler');
    return {
        step: preferencesOpen ? 'cookie_confirm' : 'cookie_settings',
        control: enabled(control) ? control : null,
    };
}
"""

_SAVE_INLINE_PDF = """
const link = document.createElement('a');
link.href = location.href;
link.download = arguments[0];
document.body.append(link);
link.click();
link.remove();
"""

_FIND_PDF_LINK = """
const link = Array.from(document.links).find(link => {
    const rect = link.getBoundingClientRect();
    return link.href === arguments[0] && rect.width > 0 && rect.height > 0 &&
           getComputedStyle(link).visibility === 'visible';
});
if (!link) return null;
link.target = '_self';
return link;
"""


@contextmanager
def _download_trace(browser, tab, article_id, staging, destination):
    """Observe Chrome events before DrissionPage removes finished missions between polls."""
    serial = getattr(domain_limits.CURRENT.get(), "serial", "")
    prefix = f"序号 {serial} {article_id}" if serial else article_id

    def log(message):
        print(f"[下载] {prefix} {message}", flush=True)

    driver = browser._driver
    manager = browser._dl_mgr
    begin = "Browser.downloadWillBegin"
    progress = "Browser.downloadProgress"
    original_begin = driver.event_handlers[begin]
    original_progress = driver.event_handlers[progress]
    downloads = {}
    failures = []

    def on_begin(**event):
        guid = event["guid"]
        owner = browser._frames.get(event["frameId"])
        if owner and owner != tab.tab_id and browser._relation.get(owner) != tab.tab_id:
            return original_begin(**event)
        log(f"Chrome 开始下载 guid={guid} 建议文件名={event.get('suggestedFilename')!r}")
        downloads[guid] = "已开始"
        try:
            original_begin(**event)
        except Exception as error:
            failures.append(f"DrissionPage 创建下载任务失败 guid={guid} {type(error).__name__}: {error}")
            log(failures[-1])
            return
        mission = manager.missions.get(guid)
        if mission:
            log(f"guid={guid} Chrome 临时路径={Path(mission.tmp_path) / guid} "
                f"DrissionPage 计划路径={Path(mission.folder) / mission.name}")

    def on_progress(**event):
        guid, state = event["guid"], event["state"]
        if guid not in downloads:
            return original_progress(**event)
        mission = manager.missions.get(guid)
        if state != downloads[guid]:
            downloads[guid] = state
            label = {"inProgress": "传输中", "completed": "下载完成", "canceled": "下载取消"}.get(state, state)
            log(f"Chrome {label} guid={guid} 已接收={event.get('receivedBytes')}/{event.get('totalBytes')} 字节 "
                f"filePath={event.get('filePath') or '未提供'}")
        try:
            original_progress(**event)
        except Exception as error:
            # An unhandled exception here would terminate DrissionPage's event thread.
            paths = ""
            if mission:
                paths = f" 源={Path(mission.tmp_path) / guid} 目标={Path(mission.folder) / mission.name}"
            failures.append(f"DrissionPage 处理下载事件失败 guid={guid} state={state}{paths} "
                            f"{type(error).__name__}: {error}")
            log(failures[-1])
            return
        if mission and state == "completed":
            log(f"guid={guid} DrissionPage 状态={mission.state} 实际保存路径={mission.final_path}")

    log(f"开始监听 暂存目录={staging} 目标文件={destination}")
    driver.set_callback(begin, on_begin)
    driver.set_callback(progress, on_progress)
    try:
        yield
    except TimeoutError as error:
        if failures:
            raise RuntimeError(failures[-1]) from error
        raise
    finally:
        driver.set_callback(begin, original_begin)
        driver.set_callback(progress, original_progress)
        if not downloads:
            log("本次监听期间未收到 Chrome 下载开始事件")
        else:
            log(f"监听结束 {downloads}")


def _collect_in_tab(browser, tab, article_url, destination, staging, page_script, article_id, stopped,
                    *, navigate=True, cleanup, page_timeout=PAGE_TIMEOUT):
    from DrissionPage.errors import ContextLostError, ElementLostError, NoRectError

    # A reused tab can still show its previous article while a redirect is pending.
    previous_document = None
    if navigate:
        try:
            previous_document = tab.run_js("return performance.timeOrigin;", timeout=5)
        except (ContextLostError, TimeoutError):
            pass
        domain_limits.note_action("打开论文页", tab)
        tab.get(article_url, retry=0)
    deadline = monotonic() + page_timeout
    verification_deadline = None
    verification_clicker = None
    manual_prompt = None
    downloading = False
    extended_pdf_selected = False
    pdf_source_document = None
    pdf_menu_document = None
    pdf_menu_attempts = 0
    next_pdf_menu_click = 0.0
    retried_pdf = False
    inline_save_started = False
    download_progress = {}

    while True:
        if stopped is not None and stopped.is_set():
            if verification_deadline is not None:
                raise CancelledError(f"{article_id} 正在等待人机验证时收到停止请求。")
            raise CancelledError()
        downloaded = next((path for path in staging.iterdir() if path.is_file()), None)
        if downloaded and tab.wait.downloads_done(timeout=0.5, cancel_if_timeout=False):
            try:
                if downloaded.suffix.lower() != ".pdf":
                    downloaded = downloaded.rename(staging / destination.name)
                if not is_pdf(downloaded):
                    raise RuntimeError(f"{article_id} 的下载文件不是完整的 PDF。")
                saved = downloaded.replace(destination)
            except OSError as error:
                print(f"{article_id} 移动 PDF 失败 {downloaded} -> {destination}，{type(error).__name__}: {error}", flush=True)
                raise
            print(f"{article_id} PDF 已移动 {downloaded} -> {saved}", flush=True)
            return saved

        # A redirect can start a Chrome download without ever opening a new document.
        missions = browser._dl_mgr.get_tab_missions(tab.tab_id).copy()
        state = None
        if not missions:
            try:
                state = tab.run_js(page_script, article_url, not downloading, timeout=5)
            except (ContextLostError, ElementLostError, TimeoutError):
                pass
            except RuntimeError as error:
                # DrissionPage wraps errors raised while reading a result after navigation.
                if not isinstance(error.__context__, (ContextLostError, ElementLostError, TimeoutError)):
                    raise
        # Some publisher pages return a browser control alongside the page state.
        page, control = state if isinstance(state, list) else (state, None)

        if page and page["startedAt"] != previous_document:
            domain_limits.page_event(page)
            if page["challenge"]:
                prompt = manual_verification_prompt(page)
                if verification_deadline is None or manual_prompt != prompt:
                    verification_deadline = monotonic() + VERIFICATION_TIMEOUT
                    manual_prompt = prompt
                    if manual_prompt:
                        focus_tab(browser, tab)
                    else:
                        prompt = "完成 PDF 下载阶段的人机验证" if downloading else "完成人工验证"
                    domain_limits.note_action("等待" + prompt, tab)
                    print(f"请在 Chrome 中为 {article_id} {prompt}，最多等待 {VERIFICATION_TIMEOUT} 秒。",
                          file=sys.stderr, flush=True)
                if not manual_prompt:
                    if verification_clicker is None:
                        verification_clicker = CloudflareClicker(tab, browser, article_id)
                    verification_clicker.try_click(stopped)
            elif page.get("articleMismatch"):
                raise ArticleMismatchError(f"{article_id} 跳转到了另一篇文章（DOI {page['articleMismatch']}）。")
            elif institution := page.get("subscriptionUnavailable"):
                raise InstitutionalSubscriptionError(article_id, institution)
            elif page.get("downloadRestricted"):
                raise PaidAccessError(f"{article_id} 的出版商允许在线阅读，但已禁用下载。")
            elif page.get("paidAccess"):
                raise PaidAccessError(f"{article_id} 的出版商页面要求付费或订阅。")
            elif page.get("forbidden"):
                raise PermissionError(f"{article_id} 的页面返回 HTTP 403。")
            else:
                if verification_deadline is not None:
                    deadline = monotonic() + (DOWNLOAD_TIMEOUT if downloading else page_timeout)
                    verification_deadline = None
                    verification_clicker = None
                    if page.get("onArticle"):
                        domain_limits.note_action("返回文章页，继续处理 PDF", tab)
                        print(f"{article_id} 已回到文章页，继续处理 PDF。", flush=True)

                # A publisher can send a PDF request back to the article, including after verification.
                if downloading and page.get("onArticle") and pdf_source_document is not None:
                    returned_to_article = page["startedAt"] != pdf_source_document
                    start_timed_out = (not retried_pdf and not tab.states.is_loading
                                       and monotonic() >= deadline - DOWNLOAD_TIMEOUT + PDF_START_TIMEOUT)
                    if ((returned_to_article or start_timed_out)
                            and tab.wait.downloads_done(timeout=0.5, cancel_if_timeout=False)
                            and not any(path.is_file() for path in staging.iterdir())):
                        if retried_pdf:
                            raise PdfReturnedToArticleError(f"{article_id} 的 PDF 请求再次返回文章页，未收到文件。")
                        domain_limits.note_action("重试下载 PDF", tab)
                        print(f"{article_id} 仍显示文章页，尚未收到 PDF，重试下载一次。", flush=True)
                        downloading = inline_save_started = False
                        download_progress.clear()
                        retried_pdf = True
                        deadline = monotonic() + page_timeout

                if page["inlinePdf"] and not inline_save_started:
                    # An existing Chrome profile may open PDFs in its built-in viewer.
                    try:
                        tab.run_js(_SAVE_INLINE_PDF, destination.name, timeout=5)
                    except ContextLostError:
                        pass
                    else:
                        inline_save_started = downloading = True
                        deadline = monotonic() + DOWNLOAD_TIMEOUT
                elif page.get("cookiePrompt"):
                    domain_limits.note_action("关闭 Cookie 设置弹窗", tab)
                    # A late consent overlay can intercept a click on this document.
                    pdf_menu_document = None
                    if downloading and pdf_source_document == page["startedAt"] and not downloaded:
                        downloading = extended_pdf_selected = False
                        download_progress.clear()
                        pdf_source_document = None
                        deadline = monotonic() + page_timeout
                    if control:
                        with suppress(ContextLostError, ElementLostError, NoRectError, TimeoutError):
                            control.click(timeout=2)
                elif page.get("pdfMenu"):
                    if page["startedAt"] != pdf_menu_document:
                        pdf_menu_document = page["startedAt"]
                        pdf_menu_attempts = 0
                        next_pdf_menu_click = 0.0
                    if control and pdf_menu_attempts < 2 and monotonic() >= next_pdf_menu_click:
                        pdf_menu_attempts += 1
                        action = "尝试打开 PDF 下载菜单" if pdf_menu_attempts == 1 else "PDF 下载菜单仍未展开，重试一次"
                        domain_limits.note_action(action, tab)
                        print(f"{article_id} {action}。", flush=True)
                        with suppress(ContextLostError, ElementLostError, NoRectError, TimeoutError):
                            if control.click(timeout=2):
                                deadline = monotonic() + page_timeout
                        next_pdf_menu_click = monotonic() + PDF_MENU_RETRY_DELAY
                elif control and (not downloading or (page.get("extendedPdf") and not extended_pdf_selected)):
                    domain_limits.note_action("点击 PDF 下载按钮", tab)
                    try:
                        control.run_js("if (this.target === '_blank') this.target = '_self';", timeout=5)
                        if page.get("shortPdfName"):
                            tab.set.download_file_name("article.pdf")
                            cleanup.callback(tab.set.download_file_name, None)
                        if control.click(timeout=2):
                            extended_pdf_selected = bool(page.get("extendedPdf"))
                            pdf_source_document = page["startedAt"]
                            downloading = True
                            deadline = monotonic() + DOWNLOAD_TIMEOUT
                    except (ContextLostError, ElementLostError, NoRectError, TimeoutError):
                        pass
                elif not downloading and page.get("pdfLink"):
                    domain_limits.note_action("点击 PDF 链接", tab)
                    try:
                        link = tab.run_js(_FIND_PDF_LINK, page["pdfLink"], timeout=5)
                        if link and link.click(timeout=2):
                            pdf_source_document = page["startedAt"]
                            downloading = True
                            deadline = monotonic() + DOWNLOAD_TIMEOUT
                    except (ContextLostError, ElementLostError, NoRectError, TimeoutError):
                        pass
                elif page["pdfUrl"] and (not downloading or (
                    page.get("pdfFollowup") and page["startedAt"] != pdf_source_document
                )):
                    domain_limits.note_action("打开 PDF 下载地址", tab)
                    domain_limits.before_pdf(page["pdfUrl"])
                    tab.get(page["pdfUrl"], retry=0)
                    pdf_source_document = page["startedAt"]
                    downloading = True
                    deadline = monotonic() + DOWNLOAD_TIMEOUT
                elif page.get("missingPdf"):
                    raise FileNotFoundError(f"{article_id} 的文章页没有 PDF 下载链接。")

        # Include tasks started during the page inspection or after a PDF button click.
        missions.update(browser._dl_mgr.get_tab_missions(tab.tab_id).copy())
        if missions:
            downloading = True
            verification_deadline = None
            verification_clicker = None
        for mission in missions:
            received = mission.received_bytes
            previous = download_progress.get(mission.id)
            if previous is None or received != previous[1]:
                download_progress[mission.id] = (mission, received)
                deadline = monotonic() + DOWNLOAD_TIMEOUT

        now = monotonic()
        if verification_deadline is not None and now >= verification_deadline:
            phase = " 下载 PDF 时" if downloading else " "
            raise VerificationTimeoutError(f"{article_id}{phase}等待人机验证 {VERIFICATION_TIMEOUT} 秒未通过。")
        if verification_deadline is None and now >= deadline:
            # A direct attachment can reach staging during the page inspection.
            if downloaded is None and any(path.is_file() for path in staging.iterdir()):
                continue
            if page and page.get("cookiePrompt"):
                raise TimeoutError(f"{article_id} 的 Cookie 设置弹窗未能关闭。")
            if downloading:
                if download_progress:
                    mission, received = next(reversed(download_progress.values()))
                    if mission.state == "canceled":
                        raise RuntimeError(f"{article_id} 的 PDF 下载被 Chrome 取消，已接收 {received:,} 字节。")
                    raise TimeoutError(
                        f"{article_id} 的 PDF 下载连续 {DOWNLOAD_TIMEOUT} 秒没有新进展，已接收 {received:,} 字节。"
                    )
                raise TimeoutError(f"{article_id} 的 PDF 下载在 {DOWNLOAD_TIMEOUT} 秒内未开始传输。")
            if page and page["articleReady"]:
                raise FileNotFoundError(f"{article_id} 的文章页没有可识别的 PDF 下载链接。")
            raise TimeoutError(f"{article_id} 打开文章页或接收 PDF 超时。")
        if stopped is None:
            sleep(0.5)
        else:
            stopped.wait(0.5)


def manual_verification_prompt(page):
    if page.get("jnccnVerification"):
        return JNCCN_PROMPT
    if page.get("recaptcha"):
        return RECAPTCHA_PROMPT
    return None


def _connect_browser(debug_port=None, *, profile_root=None):
    if debug_port is not None and not 1 <= debug_port <= 65535:
        raise ValueError("Chrome 调试端口须在 1 到 65535 之间。")

    from DrissionPage import Chromium, ChromiumOptions
    from DrissionPage.errors import BrowserConnectError

    options = ChromiumOptions(read_file=False)
    if DEFAULT_PROXY:
        options.set_proxy(DEFAULT_PROXY)
    options.set_argument("--proxy-bypass-list", PROXY_BYPASS_LIST)
    options.set_argument("--disable-features", "HttpsUpgrades,HttpsFirstModeV2,HttpsFirstBalancedModeAutoEnable")
    options.set_pref("plugins.always_open_pdf_externally", True)
    try:
        with interaction_guard():
            # Port probing and Chrome startup must be atomic across workers.
            # Otherwise two workers can both choose the preferred port and
            # connect to the same browser.
            if profile_root is None:
                debug_port = DEFAULT_PORT if debug_port is None else debug_port
                options.set_local_port(debug_port)
            else:
                options.set_tmp_path(profile_root).set_download_path(profile_root).auto_port()
                if debug_port is not None:
                    with socket() as probe:
                        probe.settimeout(0.2)
                        if probe.connect_ex(("127.0.0.1", debug_port)) != 0:
                            options.set_local_port(debug_port).set_user_data_path(profile_root / "user-data")
            browser = Chromium(options)
            if profile_root is not None and browser._is_exists:
                raise RuntimeError(f"Chrome 调试端口 {browser.address} 已被占用，未启动独立实例。")
    except BrowserConnectError as error:
        if profile_root is not None:
            raise RuntimeError("无法启动使用独立用户数据目录的 Chrome。请确认有可用的 Chrome 图形桌面。") from error
        raise RuntimeError(f"无法通过端口 {debug_port} 连接或启动 Chrome。请确认有可用的 Chrome 图形桌面。") from error
    return browser


def open_new_tab(browser):
    """Create a background tab; activate it only when the task needs focus."""
    with interaction_guard():
        return browser.new_tab(background=True)


@contextmanager
def isolated_collection_tabs(count, *, queue="pmc", preferred_port=None):
    """Return the initial tab of each temporary Chrome user data directory."""
    with TemporaryDirectory(prefix=f"article-{queue}-chrome-") as directory, ExitStack() as browsers:
        def quit_browser(browser):
            with interaction_guard():
                browser.quit()

        tabs = []
        for index in range(count):
            profile_root = Path(directory) / str(index + 1)
            profile_root.mkdir()
            port = preferred_port if index == 0 else None
            browser = _connect_browser(port, profile_root=profile_root)
            browsers.callback(quit_browser, browser)
            tabs.append(browser.latest_tab)
        yield tabs


def collect_pdf(article_url: str, destination: Path, *, page_script: str, article_id: str,
                debug_port: int = DEFAULT_PORT, tab=None, stopped=None, navigate=True, record_sources=None,
                page_timeout: int = PAGE_TIMEOUT) -> Path:
    """Save a PDF and optionally report its download and page URLs to record_sources."""
    from DrissionPage.errors import PageDisconnectedError

    if not navigate and tab is None:
        raise ValueError("从当前页面下载须提供 Chrome 标签页。")
    destination.parent.mkdir(parents=True, exist_ok=True)
    if tab is None:
        browser = _connect_browser(debug_port)
        tabs = browser.get_tabs()
        tab = tabs[0] if tabs else open_new_tab(browser)
    else:
        browser = tab.browser
    manager = browser._dl_mgr
    prior_download_flag = manager.get_flag(tab.tab_id) if record_sources is not None else None
    previous_download_path = tab.download_path
    domain_limits.watch(tab)
    previous_load_mode = tab.load_mode
    # Keep navigation non-blocking so a verification page can be seen while it loads.
    tab.set.load_mode.none()
    try:
        with TemporaryDirectory(prefix=".pdf-", dir=destination.parent) as directory, ExitStack() as cleanup:
            staging = Path(directory)
            tab.set.download_path(str(staging))
            try:
                if stopped is None:
                    tab.wait.downloads_done(timeout=None, cancel_if_timeout=False)
                else:
                    while not stopped.is_set() and not tab.wait.downloads_done(timeout=0.5, cancel_if_timeout=False):
                        pass
                    if stopped.is_set():
                        raise CancelledError()
                if record_sources is not None:
                    # As in DrissionPage's click.to_download(), route attachments opened
                    # by a child tab through the initiating tab's path, name and mission.
                    if tab.tab_id not in manager._waiting_tab:
                        manager._waiting_tab.add(tab.tab_id)
                        cleanup.callback(manager._waiting_tab.discard, tab.tab_id)
                    cleanup.enter_context(_download_trace(browser, tab, article_id, staging, destination))
                    # Retain the download mission even if an attachment finishes before the polling loop sees it.
                    manager.set_flag(tab.tab_id, True)
                pdf = _collect_in_tab(browser, tab, article_url, destination, staging, page_script, article_id,
                                      stopped, navigate=navigate, cleanup=cleanup, page_timeout=page_timeout)
                if record_sources is not None or domain_limits.CURRENT.get():
                    download_url = getattr(manager.get_flag(tab.tab_id), "url", "")
                    page_url = ""
                    with suppress(PageDisconnectedError):
                        page_url = tab.url
                    domain_limits.completed_pdf(download_url, page_url)
                    if record_sources is not None:
                        record_sources((download_url, page_url))
                return pdf
            except (Exception, KeyboardInterrupt):
                with suppress(PageDisconnectedError):
                    if not tab.wait.downloads_done(timeout=1, cancel_if_timeout=False):
                        # Chrome can finish a download while DrissionPage cancels the pending ones.
                        for mission in browser._dl_mgr.get_tab_missions(tab.tab_id).copy():
                            print(f"{article_id} 模块主动请求取消下载 guid={mission.id}", flush=True)
                            mission.cancel()
                raise
    except PageDisconnectedError as error:
        raise RuntimeError("Chrome 标签页已断开连接。") from error
    finally:
        if record_sources is not None:
            manager.set_flag(tab.tab_id, prior_download_flag)
        try:
            tab.set.load_mode(previous_load_mode)
            if tab.download_path != previous_download_path:
                tab.set.download_path(previous_download_path)
        except PageDisconnectedError:
            # The user may close Chrome while verification is pending.
            pass


def run_cli(collect, *, description, argument, example, default_output, argv):
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument(argument, help=f"例如 {example}")
    parser.add_argument("--output-dir", type=Path, default=default_output, help="PDF 保存目录")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="Chrome 调试端口，默认 9222")
    args = parser.parse_args(argv)
    try:
        print(collect(getattr(args, argument), output_dir=args.output_dir, debug_port=args.port))
        return 0
    except KeyboardInterrupt:
        return 130
    except ModuleNotFoundError as error:
        if error.name != "DrissionPage":
            raise
        print(f'请先运行 "{sys.executable}" -m pip install -r requirements.txt 安装依赖。', file=sys.stderr)
        return 1
    except (OSError, RuntimeError, ValueError) as error:
        print(error, file=sys.stderr)
        return 1
