"""Exercise the shared page inspection script offline, without launching Chrome."""

import shutil
import subprocess
import unittest

from browser_pdf import ONE_TRUST_COOKIE_JS, PAGE_STATE_JS
from doi_collect import ATYPON_DOI_JS, DOI_PAGE_STATE, WILEY_ARTICLE_JS
from fudan_login import FUDAN, SZU
from institution_collect import _ATYPON_ACCESS_PAGE, _OVID_ACCESS_PAGE, _SZU_VERIFICATION


@unittest.skipUnless(shutil.which("node"), "Node.js is needed to run the page script offline")
class PageStateTests(unittest.TestCase):
    def test_ovid_matches_only_the_selected_institution_in_wayfinder(self):
        script = """
const assert = require('node:assert/strict');
const inspect = new Function(require('fs').readFileSync(0, 'utf8'));
const [en, zh, other] = process.argv.slice(1);
global.location = new URL('https://wayfinder.openathens.net/');
global.window = {};
global.getComputedStyle = () => ({visibility: 'visible'});
const field = {value: en, getClientRects: () => [1], closest: () => null, matches: () => false};
const wrong = {...field, innerText: other + '(' + en + ')'};
const option = {...field};
global.document = {
    title: 'OneID',
    querySelector: s => s === 'input#type-ahead' ? field : null,
    querySelectorAll: s => s.includes('wayfinder-item') ? [wrong, option] : [],
};
const run = () => inspect('', '', false, en);
for (const label of [en, zh, zh + '(' + en + ')', en + '（' + zh + '）', 'Access through ' + en]) {
    option.innerText = label;
    const [state, control] = run();
    assert.equal(state.action, 'ovid_select');
    assert.equal(control, option);
}
option.innerText = en + ' Hospital';
assert.equal(run().action, undefined);
field.value = '';
assert.equal(run()[0].action, 'ovid_search');
// The saved-school page has no search field and can use a plain link.
document.querySelector = () => null;
const remove = {...field, innerText: '删除机构'};
const search = {...field, innerText: '查找其他机构...'};
const saved = {...field, innerText: zh + '(' + en + ')'};
document.querySelectorAll = s => s.includes('a[href]') ? [wrong, remove, search, saved] : [];
assert.equal(run()[0].action, 'ovid_select');
assert.equal(run()[1], saved);
saved.innerText = other;
assert.equal(run()[0].action, 'ovid_other');
assert.equal(run()[1], search);
saved.innerText = '';
saved.getAttribute = name => name === 'aria-label' ? en : null;
assert.equal(run()[1], saved);
"""
        for school, other in [(FUDAN, SZU), (SZU, FUDAN)]:
            with self.subTest(school=school.key):
                subprocess.run(["node", "-e", script, school.english, school.chinese, other.chinese],
                               input=school.script(_OVID_ACCESS_PAGE), encoding="utf-8", check=True, timeout=10)

    def test_cjcrcn_clicks_article_button_instead_of_broken_pdf_metadata(self):
        script = """
const assert = require('node:assert/strict');
const inspect = new Function(require('fs').readFileSync(0, 'utf8'));
const doi = '10.21147/j.issn.1000-9604.2024.06.11';
global.location = new URL('http://article.cjcrcn.org/en/article/doi/' + doi + '?viewType=HTML');
global.window = {downloadpdf: () => {}};
global.getComputedStyle = () => ({visibility: 'visible'});
const button = {
    getClientRects: () => [1], closest: () => null, matches: () => false,
    getAttribute: name => name === 'onclick' ? "downloadpdf('article-id');" : null,
};
const broken = {content: 'cn/article/pdf/preview/' + doi + '.pdf'};
global.document = {
    title: 'CJCR', readyState: 'complete', baseURI: location.href,
    querySelector: () => null,
    querySelectorAll: s => s === '.download-pdf a[onclick]' ? [button] :
        s.includes('citation_pdf_url') ? [broken] : [],
};
const run = allow => inspect('https://doi.org/' + doi, allow);
const [state, control] = run(true);
assert.equal(control, button);
assert.equal(state.shortPdfName, true);
assert.equal(state.pdfUrl, null);
assert.equal(run(false).pdfUrl, null);
button.matches = () => true;
assert.equal(run(true).pdfUrl, null);
location.pathname += '2';
assert.equal(run(true).articleMismatch, doi + '2');
"""
        subprocess.run(["node", "-e", script], input=DOI_PAGE_STATE, encoding="utf-8", check=True, timeout=10)

    def test_asco_rechecks_access_panel_before_clicking_again(self):
        script = """
const assert = require('node:assert/strict');
const inspect = new Function(require('fs').readFileSync(0, 'utf8'));
const doi = '10.1200/jco-24-01532';
global.location = new URL('https://ascopubs.org/doi/' + doi);
global.getComputedStyle = () => ({visibility: 'visible'});
const attrs = {'aria-controls': 'login'};
const button = {
    innerText: 'Get Access', getAttribute: name => attrs[name],
    getClientRects: () => [1], closest: () => null, matches: () => false,
};
const login = {...button, innerText: 'Institutional Login', origin: location.origin, pathname: '/action/ssostart'};
let panel = null;
let links = [];
global.document = {
    title: 'JCO', readyState: 'complete', querySelector: () => null,
    getElementById: id => id === 'login' ? panel : null,
    querySelectorAll: s => s.includes('.btn--access') ? [button] : links,
};
const run = () => inspect(location.href, doi, false, 'Fudan University', false, false);
assert.equal(run()[0].action, 'asco_get_access');
attrs['aria-expanded'] = 'true';
assert.equal(run().action, undefined);
attrs['aria-expanded'] = 'false';
panel = button;
assert.equal(run().action, undefined);
panel = null;
assert.equal(run()[0].action, 'asco_get_access');
links = [login];
assert.equal(run()[0].action, 'atypon_institution');
"""
        subprocess.run(["node", "-e", script], input=_ATYPON_ACCESS_PAGE, encoding="utf-8", check=True, timeout=10)

    def test_rsna_can_click_ready_pdf_before_window_load(self):
        script = """
const assert = require('node:assert/strict');
const inspect = new Function(require('fs').readFileSync(0, 'utf8'));
const doi = '10.1148/radiol.233374';
const rsna = 'https://pubs.rsna.org';
const icon = Object.assign(new URL(rsna + '/doi/pdf/' + doi), {
    getClientRects: () => [1], closest: () => null, matches: () => false,
});
global.window = {};
global.getComputedStyle = () => ({visibility: 'visible'});
global.document = {
    title: 'Radiology', readyState: 'loading',
    querySelector: () => null,
    querySelectorAll: s => s === 'a.btn--pdf[href]' ? [icon] : [],
};
global.location = new URL(rsna + '/doi/' + doi);
const run = () => inspect('https://doi.org/' + doi, true);
assert.equal(run()[1], undefined);
document.readyState = 'interactive';
assert.equal(run()[1], icon);
const originalPerformance = global.performance;
global.performance = {getEntriesByType: () => [{responseStatus: 403}], timeOrigin: 123};
assert.equal(run()[1], icon);
global.performance = originalPerformance;
icon.matches = () => true;
assert.equal(run()[1], undefined);
icon.matches = () => false;
icon.pathname = '/doi/pdf/10.1148/radiol.000001';
assert.equal(run()[1], undefined);
icon.pathname = '/doi/pdf/' + doi;
global.location = new URL(rsna + '/doi/epdf/' + doi);
icon.search = '?download=true';
document.querySelectorAll = s => s === '#app-navbar a.navbar-download[href]' ? [icon] : [];
assert.equal(run().pdfUrl, null);
document.readyState = 'complete';
assert.equal(run().pdfUrl, icon.href);

document.readyState = 'interactive';
document.querySelectorAll = s => s === 'a.btn--pdf[href]' ? [icon] : [];
global.location = new URL('https://www.jacc.org/doi/' + doi);
icon.hostname = location.hostname;
assert.equal(run()[1], undefined);
document.readyState = 'complete';
assert.equal(run()[1], icon);
"""
        subprocess.run(["node", "-e", script], input=DOI_PAGE_STATE, encoding="utf-8", check=True, timeout=10)

    def test_szu_optional_qr_does_not_mask_password_login(self):
        script = """
const assert = require('node:assert/strict');
const check = new Function('document', 'location', 'getComputedStyle', require('fs').readFileSync(0, 'utf8'));
const url = new URL('https://authserver.szu.edu.cn/authserver/login?service=library');
const field = {getClientRects: () => [1], closest: () => null};
let passwordVisible = true, codeVisible = false;
const doc = {
    body: {innerText:'企业微信扫码 账号登录 请输入学号/工号 请输入密码'},
    querySelector: s => s === 'form#pwdFromId' && passwordVisible ? {querySelector: () => field} : null,
    querySelectorAll: s => s.includes('dynamicCode') ? (codeVisible ? [field] : []) : [field],
};
const run = () => check(doc, url, () => ({visibility:'visible'}));
assert.equal(run(), false);
codeVisible = true;
assert.equal(run(), true);
codeVisible = false;
passwordVisible = false;
assert.equal(run(), true);
passwordVisible = true;
url.pathname = '/authserver/reAuthCheck/reAuthLoginView.do';
assert.equal(run(), true);
"""
        subprocess.run(["node", "-e", script], input=_SZU_VERIFICATION, encoding="utf-8", check=True, timeout=10)

    def test_localized_osano_controls_stay_inside_visible_dialog(self):
        script = """
const assert = require('node:assert/strict');
const inspect = new Function('document', 'location', 'shown',
    require('fs').readFileSync(0, 'utf8') + `
    return [wileyArticle('10.1234/test', () => null, shown, s => s || '')?.consent,
            scienceCookie(shown)?.control];`);
const deny = {innerText:'拒绝非必要 Cookie', matches: () => false};
const close = {ariaLabel:'关闭此提示'};
const hidden = {hidden:true, querySelectorAll: () => assert.fail('hidden dialog')};
const dialog = {querySelectorAll: s => s === 'button.osano-cm-deny' ? [deny] : [close]};
const document = {
    querySelector: () => null,
    querySelectorAll: s => s.startsWith('.osano-cm-dialog') ? [hidden, dialog] : [],
};
const run = () => inspect(document, new URL('https://example.org/doi/10.1234/test'),
                         el => el && !el.hidden);
const [wiley, science] = run();
assert.equal(wiley, deny);
assert.equal(science, deny);
deny.hidden = true;
assert.equal(run()[1], close);
dialog.hidden = true;
assert.deepEqual(run(), [undefined, undefined]);
"""
        subprocess.run(["node", "-e", script], input=WILEY_ARTICLE_JS + ATYPON_DOI_JS + ONE_TRUST_COOKIE_JS,
                       encoding="utf-8", check=True, timeout=10)

    def test_onetrust_preference_center_uses_current_selection(self):
        script = """
const assert = require('node:assert/strict');
const inspect = new Function('document', 'getComputedStyle',
    require('fs').readFileSync(0, 'utf8') + '\\nreturn oneTrustCookie();');
const button = (innerText, save=false, disabled=false) => ({
    innerText, getClientRects: () => [1], closest: () => null, getAttribute: () => null,
    matches: selector => selector.includes(':disabled') ? disabled : save,
});
const settings = button('Cookie 设置');
const banner = {...settings, querySelector: () => settings};
const confirm = button('确认我的选择');
const buttons = [button('接受全部 Cookies'), button('确认我的选择', true, true), confirm];
const center = {...confirm, querySelectorAll: () => buttons};
const nodes = {'#onetrust-banner-sdk': banner};
const run = () => inspect({querySelector: s => nodes[s]}, () => ({visibility:'visible'}));
assert.deepEqual(run(), {step:'cookie_settings', control:settings});
nodes['#onetrust-pc-sdk'] = center;
assert.deepEqual(run(), {step:'cookie_confirm', control:confirm});
assert.equal(buttons.pop(), confirm);
assert.equal(run().control, null);
for (const control of [button('Confirm My Choices'), button('Save Settings'), button('Speichern', true)]) {
    buttons.push(control);
    assert.equal(run().control, control);
    buttons.pop();
}
"""
        subprocess.run(["node", "-e", script], input=ONE_TRUST_COOKIE_JS, encoding="utf-8", check=True, timeout=10)

    def test_challenge_and_pdf_return_without_widget_detection(self):
        script = """
const assert = require('node:assert/strict');
const inspect = new Function('document', 'location', 'performance', 'window',
    require('fs').readFileSync(0, 'utf8') + '\\nreturn "continue";');
const location = new URL('https://example.org/article');
const performance = {getEntriesByType: () => [{responseStatus: 403}], timeOrigin: 123};
const unexpected = () => assert.fail('challenge must return before inspecting any other widgets');
const challenge = inspect({
    title: 'Just a moment...', querySelector: unexpected, querySelectorAll: unexpected,
}, location, performance, {});
assert.equal(challenge.challenge, true);
assert.equal(challenge.recaptcha, false);
assert.equal(challenge.quotaStatus, 403);
assert.equal(challenge.unsupportedBrowser, false);
const manual = inspect({
    title: ' Validate User ', querySelector: unexpected, querySelectorAll: unexpected,
}, location, performance, {_cf_chl_opt: {}});
assert.equal(manual.challenge, true);
assert.equal(manual.recaptcha, true);
assert.equal(manual.unsupportedBrowser, false);
for (const host of ['jnccn.org', 'www.jnccn.org']) {
    for (const title of ["Let's confirm you are human", '我们需要确认您是人类']) {
        const result = inspect({title, querySelector: unexpected}, new URL('https://' + host), performance, {});
        assert.equal(result.challenge, true);
        assert.equal(result.jnccnVerification, true);
        assert.equal(result.recaptcha, false);
    }
}
const portal = new URL('https://webvpn.fudan.edu.cn/https/example/article');
const blocked = inspect({
    title: 'aacrjournals.org', body: {innerText: '浏览器不支持 所需的安全验证'},
    querySelector: () => null
}, portal, performance, {});
assert.equal(blocked.unsupportedBrowser, true);

const article = {title: 'Paper', querySelector: selector => {
    assert.doesNotMatch(selector, /captcha|awswaf/i);
    return null;
}, querySelectorAll: unexpected};
for (const host of ['example.org', 'jnccn.org.example.org']) {
    assert.equal(inspect({...article, title: "Let's confirm you are human"},
                         new URL('https://' + host), performance, {}), 'continue');
}
assert.equal(inspect(article, new URL('https://jnccn.org'), performance, {}), 'continue');
const captcha = new URL('https://www.google.com/recaptcha/api2/anchor');
assert.equal(inspect({...article, title: 'Validate User Guide'}, location, performance, {}), 'continue');
assert.equal(inspect(article, captcha, performance, {gokuProps: {}}), 'continue');
assert.equal(inspect(article, location, performance, {}), 'continue');
assert.equal(inspect({...article, contentType: 'application/pdf'}, location, performance, {}).inlinePdf, true);
"""
        subprocess.run(["node", "-e", script], input=PAGE_STATE_JS, text=True, check=True, timeout=10)
