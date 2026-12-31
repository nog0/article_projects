"""Exercise the shared page inspection script offline, without launching Chrome."""

import shutil
import subprocess
import unittest

from browser_pdf import PAGE_STATE_JS


@unittest.skipUnless(shutil.which("node"), "Node.js is needed to run the page script offline")
class PageStateTests(unittest.TestCase):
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
assert.equal(challenge.manualVerification, null);
assert.equal(challenge.forbidden, true);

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
