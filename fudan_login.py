"""School-specific institution discovery and local password forms."""

import json
import os
import sys
from dataclasses import dataclass, field, replace
from getpass import GetPassWarning, getpass
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import monotonic
from urllib.parse import urlsplit
from warnings import catch_warnings, simplefilter


@dataclass(frozen=True)
class University:
    key: str
    english: str
    chinese: str
    idp_host: str
    login_host: str
    login_path: str
    account_id: str = field(default="", compare=False)

    @property
    def entity_id(self):
        return f"https://{self.idp_host}/idp/shibboleth"

    @property
    def config(self):
        root = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
        # The built-in identity keeps using the school's original login file.
        if self.account_id and self.account_id != f"{self.key}-default":
            return root / "article-projects" / "accounts" / f"{self.key}-{self.account_id}.json"
        return root / "article-projects" / f"{self.key}-login.json"

    def script(self, source):
        # Only public, predefined institution metadata goes to publisher pages.
        profile = json.dumps(dict(en=self.english, zh=self.chinese, idp=self.entity_id))
        return f"const campus = {profile};\n" + _CAMPUS_NAME + source


_CAMPUS_NAME = r"""
const campusName = new RegExp('^(?:' + campus.en + '|' + campus.zh +
    ')(?:\\s*[（(]\\s*(?:China|中国|' + campus.en + '|' + campus.zh + ')\\s*[)）])*$', 'i');
"""


FUDAN = University("fudan", "Fudan University", "复旦大学", "idpfudan.fudan.edu.cn", "id.fudan.edu.cn", "/ac")
SZU = University("szu", "Shenzhen University", "深圳大学", "idp.szu.edu.cn",
                 "authserver.szu.edu.cn", "/authserver/login")
INSTITUTIONS = {school.key: school for school in (FUDAN, SZU)}
SZU_MANUAL_HOSTS = {"open.weixin.qq.com", "open.work.weixin.qq.com", "login.work.weixin.qq.com",
                    "wwlogin.work.weixin.qq.com", "work.weixin.qq.com", "login.weixin.qq.com"}


def institution_key(value):
    for school in INSTITUTIONS.values():
        if value.strip().casefold() in (school.key, school.english.casefold(), school.chinese):
            return school.key
    raise ValueError("请选择 fudan 或 szu")


LOGIN_RETRY_DELAY = 2

_LOGIN_PAGE = """
const origin = arguments[0], path = arguments[1], mode = arguments[2];
const notSubmitted = mode === 'submit' ? 'not-submitted' : null;
const onLoginPage = () => window.top === window && location.origin === origin &&
    location.pathname.replace(/\\/$/, '') === path;
if (!onLoginPage()) return notSubmitted;
"""
_FUDAN_FORM = r"""
const form = document.querySelector('form.login-form');
const account = form?.querySelector('input#login-username[name="username"]');
const password = form?.querySelector('input#login-password[name="password"][type="password"]');
const submit = document.querySelector('button.content_submit[type="button"]');
if (!account || !password || !submit || (submit.form && submit.form !== form) ||
    !/^(?:sign\s*in|log\s*in|登\s*录)$/i.test(submit.innerText.trim())) return notSubmitted;
"""
_SZU_FORM = r"""
const form = document.querySelector('form#pwdFromId');
const account = form?.querySelector('input#username[name="username"]');
const password = form?.querySelector('input#password[name="passwordText"][type="password"]');
const submit = form?.querySelector('a#login_submit.login-btn');
if (!account || !password || !submit || form.method !== 'post' ||
    new URL(form.action).origin !== origin || new URL(form.action).pathname !== path) return notSubmitted;
if (mode === 'prepare' && document.readyState === 'complete' && !form.getClientRects().length) {
    const tab = document.querySelector('#userNameLogin_a');
    if (tab?.getClientRects().length) tab.click();
    return null;
}
"""
_FILL_FORM = """
const visible = element => element && !!element.getClientRects().length &&
    getComputedStyle(element).visibility === 'visible' &&
    !element.closest('[inert], [aria-hidden="true"]');
const enabled = element => visible(element) && !element.readOnly &&
    !element.matches(':disabled, [aria-disabled="true"]');
const verification = () => [...document.querySelectorAll(
    'input[autocomplete="one-time-code"], input[id*="captcha" i], input[name*="captcha" i], #challenge-form, ' +
    'iframe[src*="challenges.cloudflare.com"], .geetest_panel, .geetest_box'
)].some(visible);
const ready = () => onLoginPage() && document.readyState === 'complete' &&
    enabled(account) && enabled(password) && visible(submit) && !verification();
if (mode === 'prepare' && verification()) return 'verification';
if (mode === 'prepare' && password.value) return 'manual';
if (!ready() || password.value) return notSubmitted;
if (mode === 'prepare') return 'ready';
if (account.value && account.value !== arguments[3]) return notSubmitted;

const setValue = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
const fill = (field, value) => {
    field.focus();
    setValue.call(field, value);
    field.dispatchEvent(new Event('input', {bubbles: true}));
    field.dispatchEvent(new Event('change', {bubbles: true}));
    field.blur();
};
return (async () => {
    const wait = ms => new Promise(resolve => setTimeout(resolve, ms));
    const [username, secret] = [arguments[3], arguments[4]];
    fill(account, username);
    // Leaving the username field triggers the UIS account and CAPTCHA checks.
    await wait(500);
    if (!ready() || account.value !== username || password.value) return notSubmitted;
    fill(password, secret);
    for (let attempt = 0; attempt < 8; attempt++) {
        await wait(150);
        if (!ready() || account.value !== username || password.value !== secret) return notSubmitted;
        if (enabled(submit) && submit.getAttribute('aria-busy') !== 'true') {
            submit.click();
            return 'submitted';
        }
    }
    return notSubmitted;
})();
"""


class LoginConfigError(RuntimeError):
    """The local institutional login configuration cannot be used."""


def _save_login(account, password, config_path):
    temporary = None
    try:
        config_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=config_path.parent, delete=False) as file:
            temporary = Path(file.name)
            json.dump({"username": account, "password": password}, file, ensure_ascii=False, indent=2)
            file.write("\n")
        temporary.replace(config_path)
    except OSError:
        raise LoginConfigError(f"无法写入登录配置 {config_path}。") from None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return config_path


def account_school(school, uid):
    return replace(school, account_id=uid) if uid else school


def validate_accounts(policy):
    registered = set()
    for uid, key in policy.ids.items():
        credentials = _load_login(account_school(INSTITUTIONS[key], uid).config)
        if credentials:
            identity = (key, credentials[0].strip().casefold())
            if identity in registered:
                raise LoginConfigError("同一机构登录身份不能配置为多个账号。")
            registered.add(identity)


def save_login_interactively(school=FUDAN):
    if not sys.stdin.isatty() or not sys.stderr.isatty():
        raise LoginConfigError("请在本机交互终端运行保存命令。")
    try:
        with catch_warnings():
            simplefilter("error", GetPassWarning)
            account = input(f"{school.chinese}学号或工号：").strip()
            password = getpass(f"{school.chinese}统一认证密码：")
            confirmation = getpass("再输入一次密码：")
    except GetPassWarning:
        raise LoginConfigError("终端无法隐藏密码输入，请换用支持交互输入的终端。") from None
    except EOFError:
        raise LoginConfigError("账号密码输入已结束。") from None
    if not account or not password or password != confirmation:
        raise LoginConfigError("请输入账号并确认两次密码一致。")
    return _save_login(account, password, school.config)


def _load_login(config_path):
    try:
        with config_path.open(encoding="utf-8-sig") as file:
            config = json.load(file)
    except FileNotFoundError:
        return None
    except OSError:
        raise LoginConfigError(f"无法读取登录配置 {config_path}。") from None
    except ValueError:
        raise LoginConfigError(f"登录配置 {config_path} 不是有效的 JSON，请重新保存。") from None
    if isinstance(config, dict):
        account = config.get("username")
        password = config.get("password")
        if isinstance(account, str) and account.strip() and isinstance(password, str) and password:
            return account.strip(), password
    raise LoginConfigError(f"登录配置 {config_path} 须填写 username 和 password，请重新保存。")


class PasswordLogin:
    """Submit once per visit and report pending, retry, submitted, or manual state."""

    def __init__(self, school=FUDAN):
        self.school = school
        self.script = _LOGIN_PAGE + (_SZU_FORM if school == SZU else _FUDAN_FORM) + _FILL_FORM
        self.finished = False
        self.retry_at = None
        self.state = "idle"

    def try_submit(self, tab):
        if self.state in {"submitted", "manual"}:
            return self.state
        if self.finished or (self.retry_at is not None and monotonic() < self.retry_at):
            return self.state
        url = urlsplit(tab.url)
        if url.scheme != "https" or url.netloc != self.school.login_host or url.path.rstrip("/") != self.school.login_path:
            return self.state
        origin = f"https://{self.school.login_host}"
        state = tab.run_js(self.script, origin, self.school.login_path, "prepare", timeout=4)
        if state in {"verification", "manual"}:
            self.state = "manual"
            return self.state
        if state != "ready":
            return self.state

        self.finished = True
        try:
            credentials = _load_login(self.school.config)
        except LoginConfigError as error:
            print(f"{error} 请在 Chrome 中手动登录。", flush=True)
            self.state = "manual"
            return self.state
        if credentials is None:
            print(f"未找到登录配置 {self.school.config}。可手动登录，或用 --institution {self.school.key} --save-login 保存后下次自动填写。", flush=True)
            self.state = "manual"
            return self.state
        try:
            state = tab.run_js(self.script, origin, self.school.login_path, "submit", *credentials, timeout=4)
        except Exception:
            # Browser protocol errors can contain request arguments. Keep that diagnostic private.
            state = None
        if state == "submitted":
            self.state = "submitted"
            print(f"已提交{self.school.chinese}统一认证账号密码，等待校方响应。", flush=True)
        elif state == "not-submitted" and self.retry_at is None:
            self.retry_at = monotonic() + LOGIN_RETRY_DELAY
            self.finished = False
            self.state = "retry"
            print(f"{self.school.chinese}统一认证表单尚未提交，待表单就绪后重试一次。", flush=True)
        elif state == "not-submitted":
            self.state = "manual"
            print(f"{self.school.chinese}统一认证表单仍未提交，请在 Chrome 中完成登录。", flush=True)
        else:
            self.state = "manual"
            print("自动提交结果无法确认，请在 Chrome 中查看登录状态。", flush=True)
        return self.state
