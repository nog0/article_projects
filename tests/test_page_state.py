"""Exercise the shared page inspection script offline, without launching Chrome."""

import shutil
import subprocess
import unittest

from browser_pdf import ONE_TRUST_COOKIE_JS, PAGE_STATE_JS
from doi_collect import ATYPON_DOI_JS, WILEY_ARTICLE_JS
from institution_collect import _SZU_VERIFICATION


@unittest.skipUnless(shutil.which("node"), "Node.js is needed to run the page script offline")
class PageStateTests(unittest.TestCase):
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
assert.equal(challenge.forbidden, true);
assert.equal(challenge.unsupportedBrowser, false);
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
const captcha = new URL('https://www.google.com/recaptcha/api2/anchor');
assert.equal(inspect(article, captcha, performance, {gokuProps: {}}), 'continue');
assert.equal(inspect(article, location, performance, {}), 'continue');
assert.equal(inspect({...article, contentType: 'application/pdf'}, location, performance, {}).inlinePdf, true);
"""
        subprocess.run(["node", "-e", script], input=PAGE_STATE_JS, text=True, check=True, timeout=10)
