"""Download DOI PDFs and handle supported publishers' institutional sign-in."""

import re
from concurrent.futures import CancelledError
from contextlib import suppress
from dataclasses import dataclass
from time import monotonic, sleep
from urllib.parse import urlencode, urlsplit, urlunsplit

import domain_limits
from browser_pdf import (ONE_TRUST_COOKIE_JS, PAGE_STATE_JS, PAGE_TIMEOUT, VERIFICATION_TIMEOUT,
                         ArticleMismatchError, InstitutionalSubscriptionError, PaidAccessError,
                         PdfReturnedToArticleError, VerificationTimeoutError, collect_pdf,
                         JNCCN_PROMPT, RECAPTCHA_PROMPT, manual_verification_prompt, open_new_tab)
from cloudflare_click import CloudflareClicker, close_tab, focus_tab
from doi_collect import (AACR_WEBVPN_DOI_PAGE_STATE, AJR_HOSTS, ATYPON_DOI_JS, ASCO_HOSTS, ASH_ARTICLE_JS, ASH_HOSTS,
                         AUA_HOSTS, DOI_PAGE_STATE, ELSEVIER_JOURNAL_ARTICLE_JS, ELSEVIER_SUBSCRIPTION_JOURNAL_HOSTS,
                         FUDAN_WEBVPN_ORIGIN, INSTITUTION_DOI_PAGE_STATE, JACC_HOSTS, JAMA_HOSTS, JAMA_WEBVPN_DOI_PAGE_STATE,
                         LANCET_HOSTS, NATURE_ARTICLE_JS, NATURE_HOSTS, OUP_ARTICLE_JS, OUP_HOST, OVID_ARTICLE_JS, OVID_HOSTS, RSNA_HOST,
                         SCIENCE_DIRECT_ARTICLE_JS, SCIENCE_DIRECT_HOSTS, SCIENCE_HOSTS, SPRINGER_LINK_ARTICLE_JS, SPRINGER_LINK_HOST,
                         SPRINGER_NATURE_WEB_JS, TANDF_ARTICLE_JS, TANDF_HOSTS, WILEY_ARTICLE_JS, WILEY_HOST_PATTERN)
from fudan_login import FUDAN, SZU, SZU_MANUAL_HOSTS, PasswordLogin


CELL_HOSTS = {"cell.com", "www.cell.com"}
ELSEVIER_LOGIN_HOSTS = {"id.elsevier.com", "auth.elsevier.com"}
OUP_DISCOVERY_HOST = "oup2-ds.sams-sigma.com"
TANDF_FEDERATION = "China CERNET Federation (CARSI)"
RESOLVER_HOSTS = {"doi.org", "dx.doi.org", "linkinghub.elsevier.com"}
SPRINGER_NATURE_HOSTS = NATURE_HOSTS | {SPRINGER_LINK_HOST}
SPRINGER_NATURE_ACCESS_HOSTS = SPRINGER_NATURE_HOSTS | {
    "wayf.springernature.com", "sp.nature.com", "idp.nature.com", "sp.springer.com", "idp.springer.com",
}
ATYPON_HOSTS = ASCO_HOSTS | AUA_HOSTS | SCIENCE_HOSTS
OVID_LOGIN_HOSTS = {"login.wolterskluwer.com", "wayfinder.openathens.net"}
WEBVPN_DOI_PREFIXES = {**dict.fromkeys(AJR_HOSTS, "10.2214/"),
                       **dict.fromkeys(JACC_HOSTS, "10.1016/")}
PUBLISHER_HOSTS = (ATYPON_HOSTS | ASH_HOSTS | CELL_HOSTS | SCIENCE_DIRECT_HOSTS | ELSEVIER_LOGIN_HOSTS | LANCET_HOSTS |
                   ELSEVIER_SUBSCRIPTION_JOURNAL_HOSTS | SPRINGER_NATURE_HOSTS | TANDF_HOSTS | {OUP_HOST})
FUDAN_WEBVPN_HOST = urlsplit(FUDAN_WEBVPN_ORIGIN).hostname
SZU_VERIFICATION_PROMPT = "完成深圳大学企业微信扫码或验证码认证，验证通过后自动继续"
_SZU_VERIFICATION = r"""
const visible = element => element && element.getClientRects().length &&
    getComputedStyle(element).visibility === 'visible' && !element.closest('[inert], [aria-hidden="true"]');
if (location.pathname === '/authserver/reAuthCheck/reAuthLoginView.do') return true;
const challenge = [...document.querySelectorAll(
    'input#dynamicCode, input[autocomplete="one-time-code"], input[id*="captcha" i], ' +
    'input[name*="captcha" i], input[placeholder*="验证码"]'
)].some(visible);
if (challenge) return true;
// SZU offers optional WeCom sign-in next to the standard username/password form.
if (location.origin === 'https://authserver.szu.edu.cn' &&
    location.pathname.replace(/\/$/, '') === '/authserver/login') {
    const form = document.querySelector('form#pwdFromId');
    if (visible(form?.querySelector('input#username')) &&
        visible(form?.querySelector('input#password[type="password"]'))) return false;
}
const qr = [...document.querySelectorAll(
    'iframe[src*="weixin.qq.com"], iframe[src*="wechat.com"], [id*="qrcode" i] canvas, [id*="qrcode" i] img'
)].some(visible);
return qr || /企业微信.{0,15}(?:确认|扫码|验证|动态码)|(?:请输入|获取).{0,8}验证码|二次认证|WeCom verification|dynamic code|verification code/i
    .test(document.body?.innerText || '');
"""

COOKIE_ACTIONS = {"cookie_settings", "cookie_confirm", "springer_cookies"}
COOKIE_RETRY_INTERVAL = 1.5
COOKIE_MAX_CLICKS = 3
ASCO_RETRY_INTERVAL = 3
ASCO_MAX_CLICKS = 3

ACTION_LABELS = {
    "ovid_institution": "Access through Ovid",
    "ovid_athens": "Ovid OpenAthens",
    "ovid_search": "在 OpenAthens 搜索 {english}",
    "ovid_select": "在 OpenAthens 选择{chinese}",
    "ovid_other": "在 OpenAthens 打开其他机构搜索",
    "cookie_settings": "Cookie settings",
    "cookie_confirm": "保存 Cookie 设置",
    "get_access": "Get Access",
    "institution": "Access through your institution",
    "publisher_access": "ScienceDirect 机构访问",
    "ash_institution": "ASH Sign in via your Institution",
    "wiley_pdf": "Wiley PDF",
    "wiley_access": "Wiley Access through your institution",
    "wiley_federation": "Wiley 选择 CARSI",
    "wiley_search": "Wiley 搜索 {english}",
    "wiley_select": "Wiley 在 CARSI 名单选择{chinese}",
    "wiley_institution": "Wiley 机构访问（{chinese}）",
    "asco_get_access": "ASCO Get Access",
    "aua_login": "AUA Login | Register",
    "atypon_institution": "Institutional Login",
    "atypon_search": "在机构列表搜索 {english}",
    "atypon_select": "在机构列表选择{chinese}",
    "atypon_accept_terms": "确认出版商使用条款和隐私政策",
    "oup_get_access": "Oxford Academic Get access",
    "oup_institution": "Oxford Academic Sign in through your institution",
    "oup_search": "在 Oxford Academic 搜索 {english}",
    "oup_select": "选择 Oxford Academic 的{chinese}机构入口",
    "tandf_institution": "Taylor & Francis Access through your institution",
    "tandf_federation": f"选择 {TANDF_FEDERATION}",
    "tandf_search": "在 Taylor & Francis 搜索 {english}",
    "tandf_select": "选择 Taylor & Francis 的{chinese}机构入口",
    "springer_cookies": "处理 Springer Nature Cookie 提示",
    "nature_institution": "Nature 机构访问",
    "springer_link_institution": "Springer Link 机构访问",
    "springer_select": "在 Springer Nature 的机构下拉框选择{chinese}",
    "springer_select_direct": "从 Springer Nature 搜索结果选择{chinese}",
    "springer_find": "在 Springer Nature 查询机构",
    "springer_submit": "使用{chinese}继续 Springer Nature 机构访问",
    "webvpn_login": "复旦 WebVPN 统一身份认证入口",
    "webvpn_open_article": "通过复旦 WebVPN 打开文章",
    "organization": "Access through your organization（{chinese}）",
    "another": "Try Another way",
    "search": "搜索 {english}",
    "select": "选择{chinese}",
    "submit": "Submit and continue",
    "skip": "Skip",
}

# The publisher inspection excludes university pages, which use the dedicated password-form handler.
_ACCESS_PAGE = ELSEVIER_JOURNAL_ARTICLE_JS + WILEY_ARTICLE_JS + ASH_ARTICLE_JS + """
const cell = /^(?:www\\.)?cell\\.com$/.test(location.hostname);
const scienceDirect = /^(?:www\\.)?sciencedirect\\.com$/.test(location.hostname);
const lancet = lancetHost.test(location.hostname);
const elsevierSubscriptionJournal = elsevierSubscriptionJournalHost(location.hostname);
const wiley = wileyHost.test(location.hostname);
if (location.protocol !== 'https:' || (!cell && !scienceDirect && !lancet && !elsevierSubscriptionJournal &&
    !wiley && !ashHost &&
    !/^(?:id|auth)\\.elsevier\\.com$/.test(location.hostname))) {
    return null;
}
""" + PAGE_STATE_JS + ONE_TRUST_COOKIE_JS + SCIENCE_DIRECT_ARTICLE_JS + """
const consent = oneTrustCookie();
if (consent) return [{...page, action: consent.step}, consent.control];
if (!document.querySelector('#onetrust-banner-sdk, #onetrust-pc-sdk') &&
    document.readyState !== 'complete' &&
    document.querySelector('script[src*="/scripttemplates/otSDKStub.js"]')) return page;

const normalize = value => (value || '').trim().replace(/\\s+/g, ' ').replace(/\\s*[↗→]\\s*$/u, '');
const visible = element => element && !!element.getClientRects().length &&
    getComputedStyle(element).visibility === 'visible' &&
    !element.closest('[inert], [aria-hidden="true"]');
const enabled = element => visible(element) && !element.matches(':disabled, [aria-disabled="true"]');
const controls = [...document.querySelectorAll('a, button, [role="button"], [role="option"], input[type="submit"]')];
const labels = control => [control.innerText, control.getAttribute('aria-label'), control.title, control.value]
    .map(normalize);
const findIn = (candidates, pattern, within = () => true) => Array.from(candidates).find(control => enabled(control) &&
    within(control) && labels(control).some(value => pattern.test(value)));
const findControl = (pattern, within) => findIn(controls, pattern, within);
const on = (action, control) => [{...page, action}, control];
const university = campusName;
const citedDoi = normalize(document.querySelector('meta[name="citation_doi" i]')?.content).toLowerCase();

if (location.hostname === 'id.elsevier.com' && document.title.trim() === 'Sorry' &&
    document.body?.innerText.includes('ID-666')) {
    return {...page, credentialError: 'ID-666'};
}

if (ashHost) {
    const article = ashArticle(arguments[1], enabled, normalize);
    if (!article?.doi) return page;
    page.citedDoi = article.doi;
    if (article.doi !== arguments[1] || document.readyState !== 'complete') return page;
    if (article.pdf) return on('download', null);
    if (article.institution) return on('ash_institution', article.institution);
    if (article.purchase) page.paidAccess = true;
    return page;
}

if (wiley) {
    if (location.pathname === '/action/ssostart') {
        const federation = document.querySelector('select#federation');
        if (!enabled(federation) || arguments[2]) return page;
        const carsi = [...federation.options].find(option =>
            !option.disabled && /[(]CARSI[)]$/i.test(normalize(option.text)));
        if (!carsi) return page;
        if (federation.selectedIndex !== carsi.index) return on('wiley_federation', federation);
        const search = document.querySelector('input#searchInstitution');
        const loading = document.querySelector('.institutions .js--loading-wrapper');
        if (!enabled(search) || search.readOnly || visible(loading) || document.readyState !== 'complete' ||
            document.querySelector('#federation[aria-busy="true"], .institution-list[aria-busy="true"]')) return page;
        if (normalize(search.value) !== campus.en.replace(/ University$/i, '')) return on('wiley_search', search);

        // Search results and the federation directory are separate lists on Wiley.
        const matchesSchool = link => {
            const target = new URL(link.href);
            return ['https://iam.atypon.com', 'http://iam.atypon.com'].includes(target.origin) &&
                target.pathname === '/action/ssostart' &&
                target.searchParams.get('idp') === campus.idp;
        };
        const school = findIn(document.querySelectorAll('a.autoComplete__link[href]'), university, matchesSchool) ||
            findIn(document.querySelectorAll('.institution-list a[data-entityid]'), university,
                link => link.dataset.entityid === campus.idp);
        return school ? on('wiley_select', school) : page;
    }
    const article = wileyArticle(arguments[1], findIn, visible, normalize);
    if (!article) return page;
    page.citedDoi = article.doi;
    if (article.doi !== arguments[1]) return page;
    // Wait for the Wiley ePDF reader to render its access controls.
    if (!article.reader && article.denied && article.button &&
        !article.button.pathname.toLowerCase().startsWith('/doi/pdfdirect/')) return on('wiley_pdf', article.button);
    if (article.denied && document.readyState === 'complete') {
        if (article.institution) return on('wiley_access', article.institution);
        if (article.reader && !article.restricted) return {...page, waitingForWileyAccess: true};
        return on('wiley_institution', null);
    }
    if (article.cookiePrompt) return on('download', null);
    if (article.reader) {
        if (article.pdfUrl || article.readerMenu) {
            return on('download', null);
        }
    } else if (article.button) {
        if (article.hasAccess) return on('download', null);
        if (!article.button.pathname.toLowerCase().startsWith('/doi/pdfdirect/')) return on('wiley_pdf', article.button);
    }
    return page;
}

if (scienceDirect) {
    const article = scienceDirectArticle(findIn, visible, normalize);
    if (article) {
        page.citedDoi = citedDoi;
        if (citedDoi !== arguments[1]) return page;
        if (article.view) return on('download', null);
        if (article.subscriptionUnavailable) {
            page.subscriptionUnavailable = article.subscriptionUnavailable;
            return page;
        }
        if (article.institution) return on('publisher_access', article.institution);
        return page;
    }
}

if (elsevierSubscriptionJournal) {
    const article = elsevierSubscriptionArticle(findIn, enabled, normalize);
    if (article) {
        page.citedDoi = citedDoi;
        if (citedDoi !== arguments[1] || document.readyState !== 'complete') return page;
        const returnedFromLogin = arguments[6];
        if (article.denied || (returnedFromLogin && !article.download && article.restricted)) {
            page.subscriptionUnavailable = returnedFromLogin ? campus.zh : '当前机构';
            return page;
        }
        if (article.download) return on('download', null);
        if (article.institution) return on('institution', article.institution);
        if (article.getAccess && !arguments[4]) return on('get_access', article.getAccess);
        page.paidAccess = article.restricted && !article.getAccess;
    }
    if (page.paidAccess || !arguments[4]) return page;
}

if (lancet) {
    const article = elsevierAccessArticle(lancetHost, findIn, enabled);
    if (article?.onArticle) {
        page.citedDoi = citedDoi;
        if (citedDoi !== arguments[1] || document.readyState !== 'complete') return page;
        if (article.download) return on('download', null);
        if (article.getAccess && !arguments[4]) return on('get_access', article.getAccess);
    }
    // The access prompt can open on the article, in an iframe, or on an Elsevier login page.
    if (!arguments[4]) return page;
}

if (cell && citedDoi) {
    page.citedDoi = citedDoi;
    if (citedDoi !== arguments[1]) return page;
    const download = findControl(/^(?:download (?:article )?pdf(?: \\([^)]*\\))?|extended pdf\\b.*)$/i);
    if (download) return on('download', null);
}
const institution = findControl(/^access through your institution$/i);
if (institution) return on('institution', institution);

if (cell && citedDoi) {
    const getAccess = findControl(/^get access$/i, control => control.closest('.article-tools'));
    if (getAccess) return on('get_access', getAccess);
    return page;
}

const organization = findControl(/^access through your organization$/i);
const namedOrganization = controls.find(control => enabled(control) &&
    labels(control).some(value => /^access through /i.test(value) &&
        university.test(value.replace(/^access through /i, ''))));
const headingText = [...document.querySelectorAll('h1, h2, [role="heading"]')]
    .filter(visible).map(element => normalize(element.innerText)).join(' ');
if (/access through your organization/i.test(headingText + ' ' + document.title)) {
    if (namedOrganization) return on('organization', namedOrganization);
    const recognized = [...document.querySelectorAll('main *, form *, [role="dialog"] *, p, h2, h3, span, div')]
        .some(element => visible(element) && university.test(normalize(element.innerText)));
    if (organization && recognized) return on('organization', organization);
    const another = findControl(/^try another way$/i);
    if (another) return on('another', another);
}

const input = document.querySelector('#bdd-email, input[role="combobox"]');
if (visible(input) && /find your organization/i.test(headingText + ' ' + document.title)) {
    const submit = findControl(/^submit and continue$/i);
    if (submit && arguments[2]) return on('submit', submit);
    const option = findControl(university, control => control.matches('[role="option"]') ||
        control.closest('.els-institution-form, [role="listbox"], [role="option"]'));
    if (option) return on('select', option);
    if (normalize(input.value).toLowerCase() !== arguments[3].toLowerCase()) return on('search', input);
    return page;
}

const skip = findControl(/^skip$/i);
if (skip && (/email/i.test(headingText + ' ' + document.title) ||
    [...document.querySelectorAll('input[type="email"], input[autocomplete="email"], input[name="email"]')].some(visible))) {
    return on('skip', skip);
}
return page;
"""


# Hand visible institutional access prompts to the sign-in flow before the PDF wait times out.
_DOI_ACCESS_PAGE = """
const inspectAccess = function () {
""" + _ACCESS_PAGE + """
};
const accessDoi = decodeURIComponent(new URL(arguments[0]).pathname.slice(1)).toLowerCase();
const inspection = inspectAccess(arguments[0], accessDoi, false, campus.en, false);
const accessState = Array.isArray(inspection) ? inspection[0] : inspection;
if (accessState?.subscriptionUnavailable) return accessState;
if (['get_access', 'institution', 'publisher_access', 'wiley_institution', 'organization', 'another', 'search',
     'select', 'submit', 'skip'].includes(accessState?.action)) {
    accessState.paidAccess = true;
    return accessState;
}
""" + DOI_PAGE_STATE


_OVID_ACCESS_PAGE = PAGE_STATE_JS + ONE_TRUST_COOKIE_JS + OVID_ARTICLE_JS + r"""
const enabled = e => e && e.getClientRects().length && getComputedStyle(e).visibility === 'visible' &&
    !e.closest('[inert], [aria-hidden="true"]') && !e.matches(':disabled, [aria-disabled="true"]');
const normalize = value => (value || '').trim().replace(/\s+/g, ' ');
const on = (action, control) => [{...page, action}, control];
const cookie = ovidCookie(enabled);
if (cookie) return on(cookie.step, cookie.control);

if (location.hostname === 'login.wolterskluwer.com') {
    if (document.readyState !== 'complete') return page;
    const athens = document.querySelector('a#athensLoginUrl[href]');
    if (enabled(athens) && athens.origin === location.origin) return on('ovid_athens', athens);
    return page;
}
if (location.hostname === 'wayfinder.openathens.net') {
    // A returning browser sees a saved institution button instead of the search field.
    const options = [...document.querySelectorAll(
        'button, a[href], [role="button"], [role="option"], .wayfinder-item, [tabindex="0"]'
    )].filter(enabled);
    const option = options.find(el => {
        const label = normalize(el.innerText || el.getAttribute('aria-label')).replace(/^access through /i, '');
        return campusName.test(label);
    });
    if (option) return on('ovid_select', option);
    const field = document.querySelector('input#type-ahead');
    if (enabled(field) && !field.readOnly && field.value !== arguments[3]) return on('ovid_search', field);
    if (!enabled(field)) {
        const other = options.find(el => /^(?:查找其他机构|find (?:another|other) (?:institution|organisation|organization))(?:…|\.{3})?$/i
            .test(normalize(el.innerText)));
        if (other) return on('ovid_other', other);
    }
    return page;
}

const article = ovidArticle(enabled, normalize);
if (!article) return page;
page.citedDoi = article.doi;
if (article.doi !== arguments[1] || document.readyState !== 'complete') return page;
if (article.pdf) return on('download', null);
if (article.restricted && arguments[2]) return {...page, subscriptionUnavailable: campus.zh};
if (article.institution) return on('ovid_institution', article.institution);
if (article.restricted) page.paidAccess = true;
return page;
"""

_ATYPON_ACCESS_PAGE = PAGE_STATE_JS + ONE_TRUST_COOKIE_JS + ATYPON_DOI_JS + r"""
const visible = element => element && element.getClientRects().length &&
    getComputedStyle(element).visibility === 'visible' &&
    !element.closest('[inert], [aria-hidden="true"]') &&
    !element.matches(':disabled, [aria-disabled="true"]');
const normalize = value => (value || '').replace(/\s+/g, ' ').trim();
const find = (selector, label) => Array.from(document.querySelectorAll(selector)).find(control =>
    visible(control) && [control.innerText, control.getAttribute('aria-label'), control.title]
        .some(value => label.test(normalize(value))));
const on = (action, control) => [{...page, action}, control];

const cookies = isScience ? scienceCookie(visible) : oneTrustCookie();
if (cookies) return on(cookies.step, cookies.control);

if (location.pathname === '/action/ssostart') {
    if (arguments[2]) return page;
    const organization = campusName;
    const option = find('.ms-res-item, .ms-result, [role="option"]', organization);
    if (option) return on('atypon_select', option);
    const input = document.querySelector('input.ms-inv');
    if (visible(input) && !input.readOnly && normalize(input.value).toLowerCase() !== arguments[3].toLowerCase()) {
        return on('atypon_search', input);
    }
    return page;
}

if (!isScience && location.pathname === '/action/authenticateSharedSP' && arguments[2]) {
    const accept = document.querySelector('input.saml__consent__yes[type="submit"][value="Yes"]');
    const form = accept?.form;
    if (visible(accept) && form && /\bterms and conditions\b.*\bprivacy policy\b/i.test(normalize(form.innerText))) {
        const target = new URL(form.action, location.href);
        if (target.origin === location.origin && target.pathname === '/action/authenticateSharedSP') {
            return on('atypon_accept_terms', accept);
        }
    }
    return page;
}

if (arguments[2] && /^\/(?:journal\/[^/]+\/?)?$/.test(location.pathname)) {
    page.action = 'atypon_return_article';
    return page;
}

const article = atyponDoiPage(location.pathname);
if (!article) return page;
const doiMeta = isAua || isScience ? 'meta[name="publication_doi" i], meta[name="citation_doi" i]' : 'meta[name="citation_doi" i]';
const citedDoi = normalize(document.querySelector(doiMeta)?.content).toLowerCase();
page.citedDoi = article.doi === arguments[1] && citedDoi ? citedDoi : article.doi;
if (page.citedDoi !== arguments[1] || document.readyState === 'loading') return page;
if (arguments[2]) {
    page.action = 'download';
    return page;
}

if (isScience) {
    if (document.readyState !== 'complete') return page;
    if (!scienceRestricted(visible)) return on('download', null);
    const institution = find('.denial-block a[href*="/action/ssostart"]', /^institution$/i) ||
        find('a[href*="/action/ssostart"]', /^access through your institution$/i);
    if (institution && institution.origin === location.origin && institution.pathname === '/action/ssostart') {
        return on('atypon_institution', institution);
    }
    return page;
}

if (isAua) {
    if (document.readyState !== 'complete') return page;
    if (!auaAccessDenied(visible)) return on('download', null);
    // Use the article's login dialog for restricted readers.
    const login = find('a.show-login', /^(?:login\s*\|\s*register|sign in)$/i);
    if (!visible(document.querySelector('.login-popup .institution-login')) && login &&
        login.origin === location.origin && login.pathname === '/action/showLogin') return on('aua_login', login);
}
const access = find('a.btn--access, button.btn--access', /^get access$/i);
const institution = find('a[href*="/action/ssostart"]', /^(?:institutional log.?in|(?:sign|log) in (?:via|through) your institution)$/i);
if (institution && institution.origin === location.origin && institution.pathname === '/action/ssostart') {
    return on('atypon_institution', institution);
}
if (access && /^(?:www\.)?ascopubs\.org$/i.test(location.hostname)) {
    // Clicking an open panel again can close it while the login link is loading.
    if (access.getAttribute('aria-expanded') === 'true') return page;
    const target = access.getAttribute('data-bs-target') || access.getAttribute('data-target') || access.hash;
    const panelId = access.getAttribute('aria-controls') || (target?.startsWith('#') && target.slice(1));
    if (panelId && visible(document.getElementById(panelId))) return page;
    return on('asco_get_access', access);
}
return page;
"""


_OUP_ACCESS_PAGE = (PAGE_STATE_JS + ONE_TRUST_COOKIE_JS + OUP_ARTICLE_JS +
                    f"const discoveryOrigin = 'https://{OUP_DISCOVERY_HOST}';\n"
                    r"""
const on = (action, control) => [{...page, action}, control];
if (location.origin === discoveryOrigin && location.pathname === '/') {
    if (arguments[2]) return page;
    const search = oupControl('input#idpFilterSubstring');
    if (!search || search.readOnly) return page;
    const university = arguments[3].toLowerCase();
    if (search.value.trim().toLowerCase() !== university) return on('oup_search', search);
    const option = [...document.querySelectorAll('a.organization-item[href]')].find(link =>
        oupEnabled(link) && link.origin === discoveryOrigin && link.pathname === '/shibboleth-login-redirect' &&
        link.querySelector('.organization-name')?.textContent.trim().toLowerCase() === university &&
        new URL(link.href).searchParams.get('entityID') === campus.idp);
    return option ? on('oup_select', option) : page;
}

const article = oupArticle();
if (!article?.doi) return page;
page.citedDoi = article.doi;
if (article.doi !== arguments[1]) return page;
const cookies = oupCookie();
if (cookies) return on(cookies.step, cookies.control);
if (document.readyState !== 'complete') return page;
if (article.pdf) return {...page, action: 'download'};
if (arguments[2] && (article.getAccess || article.institution)) {
    return {...page, subscriptionUnavailable: campus.zh};
}
if (article.getAccess && !arguments[5] && location.hash !== '#no-access-message') {
    return on('oup_get_access', article.getAccess);
}
if (article.institution) return on('oup_institution', article.institution);
return page;
""")


_TANDF_ACCESS_PAGE = (PAGE_STATE_JS + ONE_TRUST_COOKIE_JS + TANDF_ARTICLE_JS +
                      f"const carsiFederation = {TANDF_FEDERATION!r};\n" + r"""
const enabled = element => element && element.getClientRects().length &&
    getComputedStyle(element).visibility === 'visible' &&
    !element.closest('[inert], [aria-hidden="true"]') && !element.matches(':disabled, [aria-disabled="true"]');
const on = (action, control) => [{...page, action}, control];
const expectedDoi = arguments[1];
const cookie = oneTrustCookie();
if (cookie) return on(cookie.step, cookie.control);

if (location.pathname === '/action/ssostart') {
    if (arguments[2] || tandfSignInDoi(location) !== expectedDoi) return page;
    const federation = document.querySelector('select#shib-search--fed');
    if (enabled(federation) && federation.value !== carsiFederation &&
        [...federation.options].some(option => option.value === carsiFederation)) {
        return on('tandf_federation', federation);
    }
    const university = arguments[3].toLowerCase();
    const option = [...document.querySelectorAll('.ms-res-item[data-json]')].find(element => {
        if (!enabled(element) || element.innerText.trim().toLowerCase() !== university) return false;
        try {
            const target = new URL(JSON.parse(element.dataset.json).institutionUrl);
            return tandfSignInDoi(target) === expectedDoi && target.searchParams.get('idp') === campus.idp;
        } catch {
            return false;
        }
    });
    if (option) return on('tandf_select', option);
    const search = document.querySelector('input.ms-inv[placeholder="Type the name of your institution"]');
    if (enabled(search) && !search.readOnly && search.value.trim().toLowerCase() !== university) {
        return on('tandf_search', search);
    }
    return page;
}

const article = tandfArticle(enabled);
if (!article) return page;
page.citedDoi = [article.doi, article.citedDoi].find(value => value && value !== expectedDoi) || article.doi;
if (page.citedDoi !== expectedDoi || document.readyState !== 'complete') return page;
if (article.download || article.reader) return {...page, action: 'download'};
if (article.restricted && (article.campusAccess || arguments[2])) {
    return {...page, subscriptionUnavailable: campus.zh};
}
return article.institution ? on('tandf_institution', article.institution) : page;
""")


_SPRINGER_NATURE_ACCESS_PAGE = (PAGE_STATE_JS + SPRINGER_NATURE_WEB_JS + NATURE_ARTICLE_JS + SPRINGER_LINK_ARTICLE_JS + r"""
const shown = element => element && !!element.getClientRects().length &&
    getComputedStyle(element).visibility === 'visible' && !element.closest('[inert], [aria-hidden="true"]');
const enabled = control => shown(control) && !control.matches(':disabled, [aria-disabled="true"]');
const normalize = value => (value || '').trim().replace(/\s+/g, ' ');
const findControl = (controls, label) => [...controls].find(control => enabled(control) &&
    [control.innerText, control.getAttribute('aria-label'), control.title].some(value => label.test(normalize(value))));
const on = (action, control) => [{...page, action}, control];

const consent = springerNatureCookie(shown);
if (consent) return on('springer_cookies', consent.control);

const springerLink = location.hostname === 'link.springer.com';
if (springerLink || natureHost(location.hostname)) {
    const inspect = springerLink ? springerLinkArticle : natureArticle;
    const article = inspect(findControl, shown, normalize);
    if (!article) return page;
    page.citedDoi = article.doi;
    if (article.doi !== arguments[1]) return page;
    if (article.download) return on('download', null);
    if (document.readyState !== 'complete') return page;
    if (article.denial) {
        page.subscriptionUnavailable = article.denial;
    } else if (arguments[2] && (article.purchase || (springerLink && (article.preview || article.institution)))) {
        page.subscriptionUnavailable = campus.zh;
    } else if (!arguments[4] && article.institution) {
        return on(springerLink ? 'springer_link_institution' : 'nature_institution', article.institution);
    }
    return page;
}

if (location.origin !== 'https://wayf.springernature.com' || location.pathname !== '/') return page;
const university = campusName;
const form = document.querySelector('form#institution-form');
if (!form) return page;
const submit = form.querySelector('#institution-submit');
const search = [...form.querySelectorAll('#autocomplete-input, #searchFormTextInput')]
    .find(input => enabled(input) && !input.readOnly);
if (arguments[2]) {
    if (search && university.test(normalize(search.value)) && enabled(submit)) return on('springer_submit', submit);
    return page;
}
const result = findControl([...document.querySelectorAll('a.search-result[href]')].filter(link =>
    (link.origin === 'https://sp.nature.com' || link.origin === 'https://sp.springer.com') &&
    link.pathname === '/saml/login' &&
    new URL(link.href).searchParams.get('idp') === campus.idp), university);
if (result) return on('springer_select_direct', result);
const option = findControl(form.querySelectorAll('#eds-c-autocomplete-dropdown [role="option"]'), university);
if (option) return on('springer_select', option);
if (search && !university.test(normalize(search.value))) return on('search', search);
if (search?.id === 'searchFormTextInput' && enabled(submit)) return on('springer_find', submit);
return page;
""")


_FUDAN_WEBVPN_ACCESS_PAGE = PAGE_STATE_JS + r"""
const article = /^\/https\/[^/]+\/(?:[^/]+\/article(?:-abstract)?\/|journals\/[a-z0-9-]+\/(?:fullarticle|article-abstract)\/\d+\/?$)/i
    .test(location.pathname);
const doiArticle = /^\/https\/[^/]+\/doi\/(?:(?:abs|abstract|full)\/)?10\.(?:2214|1148|1016)\/[^/]+\/?$/i.test(location.pathname);
if (article || doiArticle) {
    const metadata = doiArticle ? 'meta[name="publication_doi" i], meta[name="citation_doi" i]' : 'meta[name="citation_doi" i]';
    page.citedDoi = document.querySelector(metadata)?.content.trim().toLowerCase();
    if (page.citedDoi) page.action = 'download';
    return page;
}
const visible = element => element && element.getClientRects().length &&
    getComputedStyle(element).visibility === 'visible' &&
    !element.closest('[inert], [aria-hidden="true"]');
const login = document.querySelector('a#cas-login[href]');
if (visible(login) && login.origin === location.origin && login.pathname === '/login' &&
    new URL(login.href).searchParams.get('cas_login') === 'true') {
    return [{...page, action: 'webvpn_login'}, login];
}
const address = document.querySelector('input.portal-search__input');
if (visible(address) && !address.readOnly && !address.disabled) {
    return {...page, action: 'webvpn_open_article'};
}
return page;
"""


class UnsupportedPublisherError(ValueError):
    """No institutional workflow exists for the DOI's publisher."""


class OvidSubscriptionError(InstitutionalSubscriptionError):
    """Access remains restricted after the Ovid institutional redirect."""


class AtyponSubscriptionError(InstitutionalSubscriptionError):
    """The journal still requires a subscription after institutional sign-in."""


class AuaSubscriptionError(AtyponSubscriptionError):
    """AUA still shows No Access after institutional login."""


class WileySubscriptionError(InstitutionalSubscriptionError):
    """Wiley denied access to the article after institutional sign-in."""


class ElsevierJournalSubscriptionError(PaidAccessError):
    """The Elsevier journal article could not be accessed under the current subscription."""


EJCSubscriptionError = ElsevierJournalSubscriptionError


@dataclass
class FudanWebVpnSession:
    """Remember the confirmed portal tab ID and URL for one Chrome session."""

    portal: tuple[str, str] | None = None


def _https_host(url):
    parsed = urlsplit(url)
    return parsed.hostname if parsed.scheme == "https" and not parsed.username and not parsed.password else None


def _szu_auth_priority(tab):
    from DrissionPage.errors import PageDisconnectedError

    try:
        host = _https_host(tab.url)
    except PageDisconnectedError:
        return 3
    if host in SZU_MANUAL_HOSTS:
        return 0
    return 1 if host and host.endswith(".szu.edu.cn") else 2


def _is_wiley_host(host):
    return bool(host and re.fullmatch(WILEY_HOST_PATTERN, host))


def _public_url(url):
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))


def _aacr_article_url(url):
    host = _https_host(url)
    if (host and (host == "aacrjournals.org" or host.endswith(".aacrjournals.org")) and
            re.match(r"^/[^/]+/article(?:-abstract)?/", urlsplit(url).path)):
        return _public_url(url)
    return None


def _jama_article_url(url):
    if (_https_host(url) in JAMA_HOSTS and
            re.fullmatch(r"/journals/[a-z0-9-]+/(?:fullarticle|article-abstract)/\d+/?",
                         urlsplit(url).path, re.IGNORECASE)):
        return _public_url(url)
    return None


def _webvpn_doi_article_url(url, doi):
    host = _https_host(url)
    prefix = WEBVPN_DOI_PREFIXES.get(host)
    if (prefix and doi.lower().startswith(prefix) and
            re.fullmatch(r"/doi/(?:(?:abs|abstract|full)/)?" + re.escape(doi) + r"/?", urlsplit(url).path, re.I)):
        return _public_url(url)
    return None


def _publisher_pages(tab, host):
    if host not in PUBLISHER_HOSTS:
        return
    yield tab
    for frame in tab.get_frames(
        'css:iframe[src*="elsevier.com"], iframe[src*="cell.com"], iframe[src*="sciencedirect.com"], '
        'iframe[src*="thelancet.com"], iframe[src*="ejcancer.com"], iframe[src*="redjournal.org"], '
        'iframe[src*="jto.org"], iframe[src*="thegreenjournal.com"], iframe[src*="thebreastonline.com"], '
        'iframe[src*="europeanurology.com"], iframe[src*="giejournal.org"], iframe[src*="modernpathology.org"], '
        'iframe[src*="annalsofoncology.org"]',
        timeout=0,
    ):
        if _https_host(frame.url) in PUBLISHER_HOSTS:
            yield frame


def _wait_for_publisher_access(browser, resolver, doi, existing_tabs, *, initial=None, navigate=True,
                               stopped=None, webvpn_url=None, webvpn_session=None, reuse_webvpn=False,
                               atypon=False, oup=False, springer_nature=False,
                               elsevier_subscription_journal=False, school=FUDAN, page_timeout=PAGE_TIMEOUT):
    from DrissionPage.common import Keys
    from DrissionPage.errors import ContextLostError, ElementLostError, NoRectError, PageDisconnectedError

    initial = initial if initial is not None else open_new_tab(browser)
    ovid = not navigate and _https_host(initial.url) in OVID_HOSTS
    initial.set.load_mode.none()
    portal_check_at = None
    if webvpn_url:
        domain_limits.note_action("复用复旦 WebVPN 门户" if reuse_webvpn else "打开复旦 WebVPN 门户", initial)
        if not reuse_webvpn:
            initial.get(f"{FUDAN_WEBVPN_ORIGIN}/", retry=1)
            portal_check_at = monotonic() + 15
    elif navigate:
        initial.get(resolver, retry=0)
    deadline = monotonic() + page_timeout
    waiting_for = None
    manual_tab = None
    manual_deadline = None
    verification_clicker = None
    verification_tab_id = None
    article_url = None
    authentication_started = bool(webvpn_url)
    wiley_sso_started = False
    wiley_login_seen = False
    organization_selected = False
    returned_to_article = False
    performed = set()
    panel_clicks = {}
    atypon_auth_tab = None
    elsevier_journal_auth_tab = None
    last_host = None
    password_login = PasswordLogin(school)
    manual_login = f"完成{school.chinese}统一身份认证"

    def wait_for_manually(tab, step, *, focus=True):
        nonlocal waiting_for, manual_tab, manual_deadline, verification_clicker, verification_tab_id
        if waiting_for == step and manual_tab == tab.tab_id:
            return
        waiting_for = step
        manual_tab = tab.tab_id
        manual_deadline = None if step == SZU_VERIFICATION_PROMPT else monotonic() + VERIFICATION_TIMEOUT
        verification_clicker = None
        verification_tab_id = None
        if focus:
            focus_tab(browser, tab)
        limit = f"，最多等待 {VERIFICATION_TIMEOUT} 秒" if manual_deadline is not None else ""
        domain_limits.note_action("等待" + step, tab)
        print(f"{doi} 请在 Chrome 中{step}{limit}。", flush=True)

    while True:
        if stopped is not None and stopped.is_set():
            raise CancelledError()
        manual_seen = False
        inspected = False
        tabs = [tab for tab in browser.get_tabs() if tab.tab_id not in existing_tabs]
        if not tabs:
            raise RuntimeError(f"{doi} 的机构访问窗口已关闭。")
        if school == SZU and authentication_started:
            # WeCom can open a second tab while the original CAS form stays visible.
            tabs.sort(key=_szu_auth_priority)
        for tab in tabs:
            try:
                host = _https_host(tab.url)
                if portal_check_at is not None and tab.tab_id == initial.tab_id:
                    # Chrome can report the pending URL while the document is still blank.
                    if monotonic() >= portal_check_at:
                        blank = tab.run_js("return location.href === 'about:blank';", timeout=4)
                        portal_check_at = None
                        if blank:
                            domain_limits.note_action("重试打开复旦 WebVPN 门户", tab)
                            print(f"{doi} 复旦 WebVPN 仍为空白页，重试打开门户。", flush=True)
                            tab.get(f"{FUDAN_WEBVPN_ORIGIN}/", retry=0)
                            deadline = monotonic() + page_timeout
                            continue
                    elif host and host != FUDAN_WEBVPN_HOST:
                        portal_check_at = None
                if host:
                    last_host = host
                    if task := domain_limits.CURRENT.get():
                        task.current_domain = host
                        task.current_tab = tab
                # School login and external redirects can bypass the publisher page scripts.
                title = (getattr(tab, "title", "") or "").strip().casefold()
                if title == "validate user" or (host in {"jnccn.org", "www.jnccn.org"} and
                                                title in {"let's confirm you are human", "我们需要确认您是人类"}):
                    domain_limits.page_event({"quotaHost": host, "challenge": True})
                    wait_for_manually(tab, RECAPTCHA_PROMPT if title == "validate user" else JNCCN_PROMPT)
                    manual_seen = True
                    break
                szu_auth = school == SZU and host and (host.endswith(".szu.edu.cn") or host in SZU_MANUAL_HOSTS)
                if authentication_started and (host in {school.login_host, school.idp_host} or szu_auth):
                    if atypon:
                        atypon_auth_tab = tab.tab_id
                    if elsevier_subscription_journal:
                        elsevier_journal_auth_tab = tab.tab_id
                    if wiley_sso_started:
                        wiley_login_seen = True
                    step = None
                    if school == SZU and (host in SZU_MANUAL_HOSTS
                                          or tab.run_js(_SZU_VERIFICATION, timeout=4)):
                        step = SZU_VERIFICATION_PROMPT
                    elif host == school.login_host:
                        domain_limits.note_action(f"等待{school.chinese}统一认证响应", tab)
                        if password_login.try_submit(tab) == "manual":
                            step = manual_login
                    if step is not None:
                        wait_for_manually(tab, step)
                        manual_seen = True
                    break
                if webvpn_url:
                    if host != FUDAN_WEBVPN_HOST or urlsplit(tab.url).netloc != FUDAN_WEBVPN_HOST:
                        continue
                    pages = (tab,)
                    script = _FUDAN_WEBVPN_ACCESS_PAGE
                elif springer_nature and host in SPRINGER_NATURE_ACCESS_HOSTS:
                    pages = (tab,)
                    script = _SPRINGER_NATURE_ACCESS_PAGE
                elif oup and host in {OUP_HOST, OUP_DISCOVERY_HOST}:
                    pages = (tab,)
                    script = _OUP_ACCESS_PAGE
                elif ovid and (host in OVID_HOSTS or (host in OVID_LOGIN_HOSTS and authentication_started)):
                    pages = (tab,)
                    script = _OVID_ACCESS_PAGE
                elif host in TANDF_HOSTS:
                    pages = (tab,)
                    script = _TANDF_ACCESS_PAGE
                elif _is_wiley_host(host):
                    pages = (tab,)
                    script = _ACCESS_PAGE
                elif host in PUBLISHER_HOSTS:
                    pages = _publisher_pages(tab, host)
                    script = _ATYPON_ACCESS_PAGE if atypon and host in ATYPON_HOSTS else _ACCESS_PAGE
                else:
                    if host and host not in RESOLVER_HOSTS and not authentication_started and not tab.states.is_loading:
                        raise UnsupportedPublisherError(f"{doi} 跳转至 {host}，暂未支持该出版商的机构访问。")
                    continue
                script = school.script(script)
                domain_limits.watch(tab)
                for page in pages:
                    selected = organization_selected and (not atypon or tab.tab_id == atypon_auth_tab)
                    access_opened = oup and any(action == "oup_get_access" for _, _, action in performed)
                    elsevier_returned_from_login = (
                        host in ELSEVIER_SUBSCRIPTION_JOURNAL_HOSTS and tab.tab_id == elsevier_journal_auth_tab
                    )
                    result = page.run_js(script, resolver, doi.lower(), selected, school.english,
                                         authentication_started, access_opened, elsevier_returned_from_login,
                                         timeout=4)
                    if not result:
                        continue
                    inspected = True
                    state, control = result if isinstance(result, list) else (result, None)
                    domain_limits.page_event(state)
                    if prompt := manual_verification_prompt(state):
                        wait_for_manually(tab, prompt)
                        manual_seen = True
                        break
                    if state["challenge"]:
                        if waiting_for not in {manual_login, SZU_VERIFICATION_PROMPT}:
                            # The clicker activates the window before each attempt.
                            wait_for_manually(tab, "完成人机验证", focus=False)
                            manual_seen = True
                            if verification_clicker is None or verification_tab_id != tab.tab_id:
                                verification_clicker = CloudflareClicker(tab, browser, doi)
                                verification_tab_id = tab.tab_id
                            verification_clicker.try_click(stopped)
                        break
                    action = state.get("action")
                    if state.get("credentialError"):
                        raise RuntimeError(f"{doi} Elsevier 机构凭据验证失败（ID-666），无法确认订阅权限。")
                    if action == "atypon_return_article" and not returned_to_article:
                        domain_limits.note_action("机构认证返回首页，重开原论文", tab)
                        print(f"{doi} 机构认证返回首页，重新打开原论文。", flush=True)
                        tab.get(article_url or resolver, retry=0)
                        returned_to_article = True
                        deadline = monotonic() + page_timeout
                        break
                    if cited := state.get("citedDoi"):
                        if cited != doi.lower():
                            if not authentication_started or returned_to_article or not article_url:
                                raise ArticleMismatchError(f"{doi} 跳转到另一篇文章（DOI {cited}）。")
                            domain_limits.note_action("认证后文章不匹配，重开原论文", tab)
                            print(f"{doi} 认证后回到了另一篇文章，重新打开原论文。", flush=True)
                            tab.get(article_url, retry=0)
                            returned_to_article = True
                            deadline = monotonic() + page_timeout
                            break
                        article_url = article_url or _public_url(tab.url)
                    if institution := state.get("subscriptionUnavailable"):
                        raise InstitutionalSubscriptionError(doi, institution)
                    if host in OVID_HOSTS and state.get("paidAccess"):
                        raise PaidAccessError(f"{doi} 的 Ovid 页面要求订阅，没有可用的机构访问入口。")
                    if host in ASH_HOSTS and state.get("paidAccess"):
                        raise PaidAccessError(f"{doi} 的 ASH 页面仅提供购买选项，未找到机构访问入口。")
                    if host in ELSEVIER_SUBSCRIPTION_JOURNAL_HOSTS and state.get("paidAccess"):
                        raise ElsevierJournalSubscriptionError(f"{doi} 的文章需要订阅，未找到机构访问入口，跳过。")
                    if action == "download":
                        return tab
                    if state.get("waitingForWileyAccess"):
                        continue
                    key = (page.tab_id, state["startedAt"], action)
                    # Reinspect the live DOM each pass. A successful click does not
                    # guarantee that the requested panel opened or closed.
                    if action in COOKIE_ACTIONS or action == "asco_get_access":
                        asco_access = action == "asco_get_access"
                        attempts, retry_at = panel_clicks.get(key, (0, 0))
                        if monotonic() < retry_at:
                            continue
                        label = ACTION_LABELS[action]
                        if asco_access and attempts >= ASCO_MAX_CLICKS:
                            raise RuntimeError(f"{doi} 在 {host} 操作“{label}”{attempts} 次后仍未检测到登录面板或机构登录入口。")
                        if not asco_access and attempts >= COOKIE_MAX_CLICKS:
                            raise RuntimeError(f"{doi} 在 {host} 操作“{label}”{attempts} 次后 Cookie 弹窗仍未关闭或切换。")
                        if not control:
                            continue
                        domain_limits.note_action(label, tab)
                        clicked = control.click(timeout=2)
                        interval = ASCO_RETRY_INTERVAL if asco_access else COOKIE_RETRY_INTERVAL
                        panel_clicks[key] = (attempts + 1, monotonic() + interval)
                        if attempts == 0:
                            deadline = monotonic() + page_timeout
                        result_label = "已点击" if clicked else "点击未确认"
                        check = "登录面板" if asco_access else "弹窗状态"
                        print(f"{doi} {result_label} {label}（第 {attempts + 1} 次），检查{check}。", flush=True)
                        break
                    if ((not control and action not in {"wiley_institution", "webvpn_open_article"}) or key in performed
                            or (action == "publisher_access" and authentication_started)):
                        continue
                    label = ACTION_LABELS[action].format(english=school.english, chinese=school.chinese)
                    domain_limits.note_action(label, tab)
                    if action in {"ash_institution", "nature_institution", "springer_link_institution",
                                  "springer_select_direct"}:
                        control.run_js("if (this.target === '_blank') this.target = '_self';", timeout=5)
                    if action == "wiley_search":
                        if not control.click(timeout=2):
                            continue
                        control.run_js("this.select();", timeout=4)
                        tab.actions.type(school.english.removesuffix(" University"))
                    elif action == "search":
                        control.input(school.english, clear=True)
                    elif action == "oup_search":
                        if not control.click(timeout=2):
                            continue
                        control.run_js("this.select();", timeout=4)
                        control.input(school.english)
                    elif action == "wiley_select":
                        # Some Wiley results still use HTTP for the public Atypon discovery link.
                        control.run_js("if (this.protocol === 'http:') this.protocol = 'https:';", timeout=4)
                        if not control.click(timeout=2):
                            continue
                    elif action == "wiley_federation":
                        federation = control.run_js("return [...this.options].find(o => o.text.trim().endsWith('(CARSI)'))?.text;")
                        if not federation or not control.select.by_text(federation):
                            continue
                    elif action == "tandf_federation":
                        control.select.by_text(TANDF_FEDERATION)
                        if control.property("value") != TANDF_FEDERATION:
                            continue
                    elif action == "tandf_search":
                        if not control.click(timeout=2):
                            continue
                        control.run_js("this.select();", timeout=4)
                        tab.actions.type(school.english)
                    elif action in {"atypon_search", "ovid_search"}:
                        if not control.click(timeout=2):
                            continue
                        control.clear()
                        tab.actions.type(school.english)
                    elif action == "webvpn_open_article":
                        address = tab.ele('css:input.portal-search__input', timeout=0)
                        if not address or not address.click(timeout=2):
                            continue
                        address.run_js("this.select();", timeout=4)
                        address.input(webvpn_url)
                        if address.property("value") != webvpn_url:
                            continue
                        if webvpn_session is not None:
                            webvpn_session.portal = (tab.tab_id, tab.url)
                        address.input(Keys.ENTER)
                    elif action in {"wiley_institution", "wiley_access"}:
                        if wiley_sso_started:
                            if returned_to_article and not wiley_login_seen:
                                if task := domain_limits.CURRENT.get():
                                    task.signal("机构认证未完成", school=school.key)
                                raise RuntimeError(f"{doi} 的 Wiley 机构认证未完成。")
                            raise WileySubscriptionError(doi, school.chinese)
                        if action == "wiley_access":
                            control.run_js("this.target = '_self';", timeout=5)
                            if not control.click(timeout=2):
                                continue
                        else:
                            query = urlencode({
                                "idp": school.entity_id,
                                "redirectUri": urlsplit(tab.url).path,
                            })
                            tab.get(f"https://{host}/action/ssostart?{query}", retry=0)
                        wiley_sso_started = True
                    elif not control.click(timeout=2):
                        continue
                    performed.add(key)
                    deadline = monotonic() + page_timeout
                    if action in {"get_access", "institution", "publisher_access", "wiley_pdf", "wiley_institution", "wiley_access", "ovid_institution",
                                  "organization", "select", "submit", "atypon_select", "nature_institution",
                                  "springer_link_institution", "oup_institution", "tandf_institution"}:
                        authentication_started = True
                    if action in {"select", "atypon_select", "ovid_select", "springer_select", "springer_select_direct", "oup_select",
                                  "tandf_select", "wiley_select"}:
                        organization_selected = True
                    if action == "atypon_select":
                        atypon_auth_tab = tab.tab_id
                    print(f"{doi} 已操作 {label}。", flush=True)
                    break
                if manual_seen:
                    break
            except (ContextLostError, ElementLostError, NoRectError, PageDisconnectedError, TimeoutError):
                continue
            except RuntimeError as error:
                if not isinstance(error.__context__, (ContextLostError, ElementLostError, TimeoutError)):
                    raise

        now = monotonic()
        if waiting_for and not manual_seen and inspected:
            waiting_for = manual_tab = manual_deadline = None
            verification_clicker = None
            verification_tab_id = None
            deadline = now + page_timeout
        if manual_deadline is not None and now >= manual_deadline:
            raise VerificationTimeoutError(f"{doi} 等待{waiting_for}超过 {VERIFICATION_TIMEOUT} 秒。")
        if waiting_for is None and now >= deadline:
            if reuse_webvpn and initial.tab_id in browser.tab_ids:
                domain_limits.note_action("重新加载复旦 WebVPN 门户", initial)
                print(f"{doi} 复旦 WebVPN 门户未打开原文，重新加载门户后再试一次。", flush=True)
                initial.get(f"{FUDAN_WEBVPN_ORIGIN}/", retry=1)
                reuse_webvpn = False
                deadline = now + page_timeout
            elif authentication_started and article_url and not returned_to_article:
                domain_limits.note_action("重新打开原论文，确认机构访问是否已生效", initial)
                print(f"{doi} 重新打开原论文，确认机构访问是否已生效。", flush=True)
                initial.get(article_url, retry=0)
                returned_to_article = True
                deadline = now + page_timeout
            else:
                context = f"（当前域名 {last_host}）" if last_host else ""
                raise TimeoutError(f"{doi} 未获得可用的出版商 PDF 下载入口{context}。")
        sleep(0.4)


def collect_article(browser, doi, resolver, destination, *, record_sources=None, stopped=None, webvpn_session=None, school=FUDAN,
                    page_timeout=PAGE_TIMEOUT):
    """Try the publisher PDF and enter institutional sign-in when necessary."""
    from DrissionPage.errors import PageDisconnectedError

    if stopped is not None and stopped.is_set():
        raise CancelledError()
    existing_tabs = set(browser.tab_ids)
    elsevier_subscription_journal = False
    tab = None
    try:
        # Reuse the browser's work tab across articles. Opening a foreground
        # tab for every article hands the browser window to that worker.
        tabs = browser.get_tabs()
        tab = tabs[0] if tabs else open_new_tab(browser)
        # The access loop treats tabs outside existing_tabs as this article's
        # windows. The reused work tab belongs to this article.
        existing_tabs.discard(tab.tab_id)
        webvpn_url = None
        try:
            return collect_pdf(resolver, destination, page_script=school.script(_DOI_ACCESS_PAGE), article_id=doi, tab=tab,
                               record_sources=record_sources, stopped=stopped, page_timeout=page_timeout)
        except (VerificationTimeoutError, InstitutionalSubscriptionError):
            raise
        except (FileNotFoundError, PermissionError, PdfReturnedToArticleError, TimeoutError) as error:
            host = _https_host(tab.url)
            if host == RSNA_HOST:
                # RSNA has no institutional subscription. Preserve direct-download errors.
                if isinstance(error, PaidAccessError):
                    print(f"{doi} RSNA 需要订阅，跳过。", flush=True)
                raise
            atypon = host in ATYPON_HOSTS
            if host in (AUA_HOSTS | SCIENCE_HOSTS) and not isinstance(error, (PaidAccessError, PdfReturnedToArticleError)):
                raise
            if host in (ASH_HOSTS | OVID_HOSTS) and not isinstance(error, PaidAccessError):
                raise
            elsevier_subscription_journal = host in ELSEVIER_SUBSCRIPTION_JOURNAL_HOSTS
            if isinstance(error, PdfReturnedToArticleError) and not atypon:
                raise
            if isinstance(error, (FileNotFoundError, PaidAccessError, TimeoutError)):
                webvpn_url = _aacr_article_url(tab.url)
            if isinstance(error, PaidAccessError) and host in JAMA_HOSTS:
                webvpn_url = _jama_article_url(tab.url)
            if isinstance(error, PaidAccessError) and host in WEBVPN_DOI_PREFIXES:
                webvpn_url = _webvpn_doi_article_url(tab.url, doi)
            if task := domain_limits.CURRENT.get():
                if not domain_limits.publisher(host, task.policy):
                    raise
                task.paid = True
                task.observe(host, confirmed=isinstance(error, (PaidAccessError, PdfReturnedToArticleError)))
                school = task.login(school)
            if webvpn_url and school != FUDAN:
                raise PaidAccessError(f"{doi} 在 {host} 仅配置了复旦 WebVPN，{school.chinese}暂不支持该入口。") from error
            if not webvpn_url and host not in PUBLISHER_HOSTS and host not in OVID_HOSTS and not _is_wiley_host(host):
                raise
            domain_limits.note_action("转入出版商机构访问流程", tab)
            print(f"{doi} 转入出版商机构访问流程。", flush=True)
            reuse_webvpn = False
            if webvpn_url:
                publisher_tab = tab
                portal_tab = None
                if webvpn_session is not None and webvpn_session.portal is not None:
                    portal_id, portal_url = webvpn_session.portal
                    webvpn_session.portal = None
                    portal_tab = next((page for page in browser.get_tabs() if page.tab_id == portal_id), None)
                    if portal_tab is not None:
                        try:
                            reuse_webvpn = portal_tab.url == portal_url
                        except PageDisconnectedError:
                            portal_tab = None
                        existing_tabs.discard(portal_id)
                tab = portal_tab if portal_tab is not None else open_new_tab(browser)
                if reuse_webvpn:
                    print(f"{doi} 复用当前浏览器的复旦 WebVPN 门户。", flush=True)
                if tab.tab_id != publisher_tab.tab_id:
                    with suppress(PageDisconnectedError):
                        close_tab(publisher_tab)
            tab = _wait_for_publisher_access(browser, resolver, doi, existing_tabs, initial=tab,
                                             navigate=not isinstance(error, (PaidAccessError, PdfReturnedToArticleError)),
                                             stopped=stopped, webvpn_url=webvpn_url, webvpn_session=webvpn_session,
                                             reuse_webvpn=reuse_webvpn, atypon=atypon, oup=host == OUP_HOST,
                                             springer_nature=host in SPRINGER_NATURE_HOSTS,
                                             elsevier_subscription_journal=elsevier_subscription_journal, school=school,
                                             page_timeout=page_timeout)
        script = INSTITUTION_DOI_PAGE_STATE
        if webvpn_url:
            if _https_host(webvpn_url) in JAMA_HOSTS:
                script = JAMA_WEBVPN_DOI_PAGE_STATE
            elif _https_host(webvpn_url) not in WEBVPN_DOI_PREFIXES:
                script = AACR_WEBVPN_DOI_PAGE_STATE
        try:
            return collect_pdf(resolver, destination, page_script=school.script(script), article_id=doi, tab=tab, navigate=False,
                               record_sources=record_sources, stopped=stopped, page_timeout=page_timeout)
        except InstitutionalSubscriptionError as error:
            if webvpn_url and _https_host(webvpn_url) in JACC_HOSTS:
                raise AtyponSubscriptionError(doi, school.chinese) from error
            if _https_host(tab.url) in SCIENCE_HOSTS:
                raise AtyponSubscriptionError(doi, school.chinese) from error
            if _https_host(tab.url) in AUA_HOSTS:
                raise AuaSubscriptionError(doi, school.chinese) from error
            if _is_wiley_host(_https_host(tab.url)):
                raise WileySubscriptionError(doi, school.chinese) from error
            raise
        except (FileNotFoundError, PermissionError, PdfReturnedToArticleError, TimeoutError) as error:
            if host in ASCO_HOSTS:
                raise RuntimeError(f"{doi} {school.chinese}机构认证后仍未获得 ASCO PDF，跳过。{error}") from error
            raise
    except InstitutionalSubscriptionError as error:
        if _https_host(tab.url) in OVID_HOSTS:
            raise OvidSubscriptionError(doi, school.chinese) from error
        if elsevier_subscription_journal or _https_host(tab.url) in ELSEVIER_SUBSCRIPTION_JOURNAL_HOSTS:
            raise ElsevierJournalSubscriptionError(str(error)) from error
        raise
    finally:
        if tab is not None:
            # The tab used for this article becomes the next article's work tab.
            current_tabs = browser.get_tabs()
            keep_id = tab.tab_id
            if not any(page.tab_id == keep_id for page in current_tabs):
                keep_id = current_tabs[0].tab_id if current_tabs else None
            for page in current_tabs:
                if page.tab_id == keep_id:
                    continue
                with suppress(PageDisconnectedError):
                    if webvpn_session is not None and webvpn_session.portal is not None:
                        portal_id, _ = webvpn_session.portal
                        if page.tab_id == portal_id:
                            webvpn_session.portal = None
                    close_tab(page)


def collect_remaining(csv_path, **options):
    """Compatibility entry point for the unified collection stage."""
    from oa_collect import collect_remaining as collect

    return collect(csv_path, **options)


def main(argv=None):
    from oa_collect import main as collect_main

    return collect_main(argv)


if __name__ == "__main__":
    raise SystemExit(main())
