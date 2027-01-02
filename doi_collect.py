"""Resolve a DOI and download its article PDF through Chrome."""

import re
from hashlib import sha256
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

from fudan_login import FUDAN
from browser_pdf import DEFAULT_PORT, ONE_TRUST_COOKIE_JS, PAGE_STATE_JS, collect_pdf, run_cli


DOI_URL = "https://doi.org/"
DEFAULT_OUTPUT_DIR = Path(__file__).resolve().parent / "sources" / "doi"
_EXAMPLE = "10.1158/2326-6066.CIR-18-0144"

SCIENCE_DIRECT_HOSTS = {"www.sciencedirect.com", "sciencedirect.com"}
WILEY_HOST_PATTERN = r"(?:[a-z0-9-]+\.)*onlinelibrary\.wiley\.com"
LANCET_HOSTS = {"thelancet.com", "www.thelancet.com"}
EJC_HOSTS = {"ejcancer.com", "www.ejcancer.com"}
RED_JOURNAL_HOSTS = {"redjournal.org", "www.redjournal.org"}
JTO_HOSTS = {"jto.org", "www.jto.org"}
GREEN_JOURNAL_HOSTS = {"thegreenjournal.com", "www.thegreenjournal.com"}
BREAST_HOSTS = {"thebreastonline.com", "www.thebreastonline.com"}
EUROPEAN_UROLOGY_HOSTS = {"europeanurology.com", "www.europeanurology.com"}
GIE_HOSTS = {"giejournal.org", "www.giejournal.org"}
MODERN_PATHOLOGY_HOSTS = {"modernpathology.org", "www.modernpathology.org"}
ANNALS_OF_ONCOLOGY_HOSTS = {"annalsofoncology.org", "www.annalsofoncology.org"}
ELSEVIER_SUBSCRIPTION_JOURNAL_HOSTS = (
    EJC_HOSTS | RED_JOURNAL_HOSTS | JTO_HOSTS | GREEN_JOURNAL_HOSTS | BREAST_HOSTS | EUROPEAN_UROLOGY_HOSTS |
    GIE_HOSTS | MODERN_PATHOLOGY_HOSTS | ANNALS_OF_ONCOLOGY_HOSTS
)
JAMA_HOSTS = {"jamanetwork.com", "www.jamanetwork.com"}
ASH_HOSTS = {"ashpublications.org", "www.ashpublications.org"}
AJR_HOSTS = {"ajronline.org", "www.ajronline.org"}
JACC_HOSTS = {"jacc.org", "www.jacc.org"}
RSNA_HOST = "pubs.rsna.org"
OUP_HOST = "academic.oup.com"
OVID_HOSTS = {"www.ovid.com", "ovid.com"}
TANDF_HOSTS = {"tandfonline.com", "www.tandfonline.com"}
ASCO_HOSTS = {"ascopubs.org", "www.ascopubs.org"}
AUA_HOSTS = {"auajournals.org", "www.auajournals.org"}
SCIENCE_HOSTS = {"www.science.org", "science.org"}
NATURE_HOSTS = {"nature.com", "www.nature.com"}
SPRINGER_LINK_HOST = "link.springer.com"
FUDAN_WEBVPN_ORIGIN = "https://webvpn.fudan.edu.cn"
SCIENCE_DIRECT_ARTICLE_JS = """
function scienceDirectArticle(findControl, isShown, normalize) {
    const article = location.pathname.match(/^\\/science\\/article\\/(?:abs\\/)?pii\\/([a-z0-9]+)\\/?$/i);
    if (!article || !document.querySelector('h1, meta[name="citation_title" i]')) return null;
    const toolbar = '#accessbar, .accessbar, .accessbar-component, .content-details-actions, ' +
        '#access-box, #article-header, .article-header';
    const content = document.querySelector('#maincontent, main, [role="main"], article');
    const controls = [...document.querySelectorAll('a, button, [role="button"], input[type="submit"]')]
        .filter(control => control.closest(toolbar) ||
            (content?.contains(control) && !control.closest('nav, aside, footer, [role="navigation"]')));

    // Related articles can also expose View PDF. Accept links for this PII or the article toolbar.
    const articlePDF = controls.filter(control => {
        if (control.closest(toolbar) || control.id === 'pdfLink') return true;
        const href = control.getAttribute('href');
        if (!href) return false;
        try {
            const url = new URL(href, document.baseURI);
            return url.origin === location.origin && url.pathname.split('/').includes(article[1]);
        } catch {
            return false;
        }
    });
    const view = findControl(articlePDF, /^view pdf(?: \\([^)]*\\))?$/i);
    const institution = findControl(controls, /^(?:access through your (?:organization|institution)|sign in to your organization)$/i);
    let subscriptionUnavailable = null;
    if (!view && document.readyState === 'complete') {
        const campusAccess = findControl(document.querySelectorAll('#gh-inst-icon-btn.gh-has-institution'),
            new RegExp('^(?:' + campus.en + '|' + campus.zh + ')(?: institutional access)?$', 'i'));
        const alternativeAccess = findControl(controls,
            /^(?:access through another organization|(?:purchase|buy) (?:this )?(?:pdf|article(?: access| pdf)?))$/i);
        const accessBox = document.querySelector('#access-box');
        const notice = isShown(accessBox) ? normalize(accessBox.innerText) : '';
        const denied = /\\b(?:your (?:organization|institution) does not have access|you do not have access to (?:the full text|this (?:article|content))|subscription (?:is )?required)\\b/i;
        if (campusAccess && (alternativeAccess || denied.test(notice))) subscriptionUnavailable = campus.zh;
    }
    return {content, controls, view, institution, subscriptionUnavailable};
}
"""

WILEY_ARTICLE_JS = f"const wileyHost = /^{WILEY_HOST_PATTERN}$/i;\n" + """
const wileyPath = /^\\/doi\\/(?:(abs|full|epdf|pdf|pdfdirect)\\/)?(10\\..+)$/i;

function wileyDoi(value) {
    try {
        return decodeURIComponent(value.replace(/\\/$/, '')).toLowerCase();
    } catch {
        return '';
    }
}

function wileyArticle(expectedDoi, findControl, isShown, normalize) {
    const article = location.pathname.match(wileyPath);
    if (!article) return null;
    const articleDoi = wileyDoi(article[2]);
    if (!articleDoi) return null;
    const citedDoi = normalize(document.querySelector('meta[name="citation_doi" i]')?.content).toLowerCase();
    if (articleDoi !== expectedDoi || (citedDoi && citedDoi !== expectedDoi)) {
        return {doi: articleDoi !== expectedDoi ? articleDoi : citedDoi};
    }
    const matchesPdf = (url, formats) => {
        const target = url.pathname.match(wileyPath);
        return url.origin === location.origin && formats.includes(target?.[1]?.toLowerCase()) &&
            wileyDoi(target[2]) === expectedDoi;
    };
    const pdfLinks = formats => [...document.querySelectorAll('a[href*="/doi/"]')]
        .filter(link => matchesPdf(link, formats));
    const format = article[1]?.toLowerCase();
    const institution = findControl([...document.querySelectorAll('a[href*="/action/ssostart"]')].filter(link =>
        link.protocol === 'https:' && wileyHost.test(link.hostname) && link.pathname === '/action/ssostart'),
        /^access through your institution$/i);
    const denied = isShown(document.querySelector('#accessDenialLayout'));
    if (denied || (institution && (format === 'epdf' || format === 'pdf'))) {
        return {doi: articleDoi, reader: true, denied: true, institution};
    }

    const dialog = [...document.querySelectorAll('.osano-cm-dialog:not(.osano-cm-dialog--hidden)')].find(isShown);
    if (dialog) {
        const consent = [...dialog.querySelectorAll('button.osano-cm-deny')].find(button =>
            isShown(button) && !button.matches(':disabled, [aria-disabled="true"]'));
        if (consent) return {doi: articleDoi, cookiePrompt: true, consent};
    }
    if (format === 'epdf' || format === 'pdf') {
        if (format === 'epdf' && (document.readyState !== 'complete' || document.body?.matches('.skeleton, .loading-ux'))) {
            return {doi: articleDoi, reader: true};
        }
        const restriction = document.querySelector('#accessBanner .popup_content p.smallText');
        if (isShown(restriction) && /^downloading and printing are disabled\\.?$/i.test(normalize(restriction.innerText))) {
            return {doi: articleDoi, reader: true, denied: true, restricted: true};
        }

        const links = pdfLinks(['pdfdirect']);
        // BJUI can offer a single PDF button instead of a format menu.
        const readerDownload = findControl(links.filter(link => link.closest('#app-navbar #download-popup') ||
            link.matches('#app-navbar a.navbar-download[data-single-download="true"][data-download-files-key="pdf"]')),
            /^(?:pdf|download(?: pdf)?)(?:\\s*•.*)?$/i);
        if (readerDownload) {
            const target = new URL(readerDownload.href);
            target.searchParams.set('download', 'true');
            return {doi: articleDoi, reader: true, readerDownload: true, pdfUrl: target.href};
        }
        const download = findControl(links, /^download(?: pdf)?(?:\\s*•.*)?$/i);
        if (download) return {doi: articleDoi, reader: true, pdfUrl: download.href};
        const frame = document.querySelector('iframe#pdf-iframe[src]');
        if (format === 'pdf' && frame) {
            const target = new URL(frame.src);
            if (matchesPdf(target, ['pdfdirect'])) {
                target.searchParams.set('download', 'true');
                return {doi: articleDoi, reader: true, pdfUrl: target.href};
            }
        }
        const readerMenu = findControl(
            document.querySelectorAll('#app-navbar button#new-download-btn:not([aria-expanded="true"])'), /^download$/i);
        return {doi: articleDoi, reader: true, readerMenu};
    }

    const heading = document.querySelector('.article-citation h1.citation__title');
    if (!isShown(heading)) return null;

    const access = heading.closest('.citation')?.querySelector('.doi-access-container');
    const hasAccess = Array.from(access?.querySelectorAll('.doi-access') || []).some(
        label => isShown(label) && /^(?:open|free|full) access$/i.test(normalize(label.innerText)));
    const button = findControl(pdfLinks(['pdfdirect', 'epdf', 'pdf']), /^(?:e?pdf|download pdf|view pdf)$/i);
    const content = document.querySelector('main, [role="main"]') || document.body;
    const paywall = /\\b(?:(?:get access to|you do not have access to) the full version of this article|purchase instant access)\\b/i;
    return {doi: articleDoi, reader: false, hasAccess, button, institution,
        denied: !hasAccess && Boolean(institution || paywall.test(normalize(content.innerText)))};
}
"""

ELSEVIER_JOURNAL_ARTICLE_JS = """
const lancetHost = /^(?:www\\.)?thelancet\\.com$/;
const elsevierSubscriptionJournalHosts = [
    /^(?:www\\.)?ejcancer\\.com$/,
    /^(?:www\\.)?redjournal\\.org$/,
    /^(?:www\\.)?jto\\.org$/,
    /^(?:www\\.)?thegreenjournal\\.com$/,
    /^(?:www\\.)?thebreastonline\\.com$/,
    /^(?:www\\.)?europeanurology\\.com$/,
    /^(?:www\\.)?giejournal\\.org$/,
    /^(?:www\\.)?modernpathology\\.org$/,
    /^(?:www\\.)?annalsofoncology\\.org$/,
];
const elsevierSubscriptionJournalHost = host => elsevierSubscriptionJournalHosts.some(publisher => publisher.test(host));

function elsevierJournalArticle(publisherHost, isClickable) {
    const articlePath = /^\\/(?:journals\\/[^/]+\\/)?article\\/([^/]+)\\/(fulltext|abstract|pdf)\\/?$/i;
    const article = articlePath.exec(location.pathname);
    const region = document.querySelector('main, [role="main"]') || document.body;
    if (!article || !region || !document.querySelector('h1, meta[name="citation_title" i]')) return null;

    // The article toolbar uses showPdf with the article's PII as a query parameter.
    const normalizePii = value => value.toLowerCase().replace(/^pii|%2[89]|[-()]/g, '');
    const articlePii = normalizePii(article[1]);
    const samePii = value => value && normalizePii(value) === articlePii;
    const controlPii = control => new URLSearchParams(control.search).get('pii') ||
        articlePath.exec(control.pathname)?.[1];
    const pdfLinks = Array.from(document.links).filter(link => {
        if (!isClickable(link) || !/^https?:$/.test(link.protocol) || !publisherHost.test(link.hostname)) return false;
        if (/^\\/action\\/showpdf\\/?$/i.test(link.pathname)) {
            return samePii(new URLSearchParams(link.search).get('pii'));
        }
        const target = articlePath.exec(link.pathname);
        return target?.[2].toLowerCase() === 'pdf' && samePii(target[1]);
    });
    const accessControls = [...region.querySelectorAll('a[href], button, [role="button"]')]
        .filter(control => !control.closest('aside, footer, nav') || control.closest('.article-tools'));
    return {onArticle: article[2].toLowerCase() !== 'pdf', region, pdfLinks, accessControls, samePii, controlPii};
}

function elsevierAccessArticle(publisherHost, findControl, isClickable, downloadLabel = /^download pdf(?: \\([^)]*\\))?$/i) {
    const article = elsevierJournalArticle(publisherHost, isClickable);
    if (!article?.onArticle) return article;
    const controls = article.accessControls.filter(control => {
        if (!control.matches('a[href]')) return true;
        const pii = article.controlPii(control);
        return !pii || article.samePii(pii);
    });
    const getAccess = findControl(controls, /^get access$/i);
    const download = findControl(article.pdfLinks, downloadLabel) || findControl(controls.filter(control =>
        !control.getAttribute('href') && control.closest('.article-tools, .article-header, .article-toolbar')
    ), downloadLabel);
    return {...article, controls, getAccess, download};
}

function elsevierSubscriptionArticle(findControl, isClickable, normalize) {
    const downloadLabel = /^(?:(?:download|view)(?: article)? )?pdf(?: \\([^)]*\\))?$/i;
    const publisherHost = elsevierSubscriptionJournalHosts.find(publisher => publisher.test(location.hostname));
    const article = elsevierAccessArticle(publisherHost, findControl, isClickable, downloadLabel);
    if (!article?.onArticle) return null;
    const download = article.download || article.pdfLinks[0];
    const institution = findControl(article.controls, /^access through your (?:institution|organization)$/i);
    const notice = normalize(article.region.innerText);
    const denied = /(?:your (?:institution|organization) (?:currently )?does not have access|not (?:included|covered) in your (?:institution's|organization's|institutional) subscription)\\b/i.test(notice);
    const purchase = findControl(article.controls, /^(?:purchase (?:this )?(?:article(?: access)?|pdf|access)|buy (?:this )?article)$/i);
    const restricted = denied || Boolean(purchase || institution || article.getAccess) ||
        /\\b(?:subscription required|this article requires a subscription|this is a preview of subscription content)\\b/i.test(notice);
    return {...article, download, institution, denied, restricted};
}
"""

ATYPON_DOI_JS = r"""
const isScience = /^(?:www\.)?science\.org$/i.test(location.hostname);
function scienceCookie(clickable) {
    const dialog = [...document.querySelectorAll('.osano-cm-dialog:not(.osano-cm-dialog--hidden)')].find(clickable);
    if (dialog) {
        const deny = [...dialog.querySelectorAll('button.osano-cm-deny')].find(clickable);
        if (deny) return {step: 'cookie_settings', control: deny};
        const close = [...dialog.querySelectorAll('button.osano-cm-dialog__close')].find(clickable);
        if (close) return {step: 'cookie_confirm', control: close};
    }
    return oneTrustCookie();
}

function sciencePdf(expected, clickable, reader) {
    const selector = reader ? 'a.navbar-download[href]' : 'a[aria-label="PDF" i][href], a.btn--pdf[href]';
    return [...document.querySelectorAll(selector)].find(link => {
        if (link.origin !== location.origin || !clickable(link)) return false;
        const target = atyponDoiPage(link.pathname);
        return target?.doi === expected && (reader
            ? link.pathname.startsWith('/doi/pdf/') && new URL(link.href).searchParams.get('download') === 'true'
            : target.pdf);
    });
}

function scienceRestricted(shown) {
    // Locked articles also contain a downloadPdfUrl link, even without an accessible PDF.
    return [...document.querySelectorAll('.denial-block')].some(block => shown(block) &&
        /access the full article|register and access this article|view all access options/i.test(block.innerText));
}

const isAua = /^(?:www\.)?auajournals\.org$/i.test(location.hostname);
function atyponDoiPage(path) {
    const match = path.match(/^\/doi\/(?:(abs|abstract|full|reader|pdf|epdf|pdfdirect)\/)?(10\.\d{4,9}\/.+?)\/?$/i);
    if (!match) return null;
    try {
        const format = (match[1] || '').toLowerCase();
        return {
            doi: decodeURIComponent(match[2]).toLowerCase(),
            pdf: ['reader', 'pdf', 'epdf', 'pdfdirect'].includes(format),
            direct: format === 'pdfdirect',
        };
    } catch {
        return null;
    }
}

function auaAccessDenied(shown) {
    return [...document.querySelectorAll('.article__access__type, .citation__access__type, .institution-login')]
        .some(label => shown(label) && /^(?:no access|institutional login)$/i.test(label.innerText.trim()));
}
"""

SPRINGER_NATURE_WEB_JS = r"""
function springerNatureCookie(isShown) {
    const banner = [...document.querySelectorAll('.cc-banner, .cc-preferences')].find(isShown);
    if (!banner) return null;
    const control = [...banner.querySelectorAll('button[data-cc-action="reject"], button[data-cc-action="close"]')]
        .find(button => isShown(button) && !button.matches(':disabled, [aria-disabled="true"]'));
    return {control: control || null};
}

function springerNatureInstitution(findControl, publisherHost, articlePath, label, primary = null) {
    const candidates = [...document.querySelectorAll('a[href]')].filter(link => {
        if (link.origin !== 'https://wayf.springernature.com' || link.pathname !== '/') return false;
        const redirect = new URL(link.href).searchParams.get('redirect_uri');
        if (!redirect) return false;
        try {
            const target = new URL(redirect);
            return target.protocol === 'https:' && publisherHost(target.hostname) &&
                decodeURIComponent(target.pathname).replace(/\/$/, '') === decodeURIComponent(articlePath);
        } catch {
            return false;
        }
    });
    return (primary && findControl(candidates.filter(link => link.matches(primary)), label)) ||
        findControl(candidates, label);
}
"""

NATURE_ARTICLE_JS = r"""
function natureHost(host) {
    return host === 'nature.com' || host === 'www.nature.com';
}

function natureArticle(findControl, isShown, normalize) {
    const match = location.pathname.match(/^(\/articles\/[a-z0-9._-]+?)(\.pdf)?\/?$/i);
    if (!match) return null;
    const doi = normalize(document.querySelector('meta[name="citation_doi" i]')?.content).toLowerCase();
    if (!doi) return null;
    const [, path, pdf] = match;
    const download = !pdf && findControl([...document.querySelectorAll('a[href]')].filter(link =>
        link.protocol === 'https:' && natureHost(link.hostname) && link.pathname === `${path}.pdf`),
        /^download(?: pdf)?$/i);
    const institution = springerNatureInstitution(findControl, natureHost, path,
        /^(?:access through your institution|change institution)$/i);
    const accessBoxes = [...document.querySelectorAll('[data-test^="entitlement-box"], .c-nature-box')].filter(isShown);
    const denial = accessBoxes.map(box => normalize(box.innerText)
        .match(/\baccess to this article via (.+?) is not available\b/i)?.[1]).find(Boolean);
    const purchase = findControl(document.querySelectorAll('[data-test="buy-or-subscribe"] a, ' +
        'a[data-test="buy-or-subscribe"]'), /^buy or subscribe$/i);
    return {doi, download, institution, denial, purchase, onArticle: !pdf};
}
"""

SPRINGER_LINK_ARTICLE_JS = r"""
function springerLinkArticle(findControl, isShown, normalize) {
    const path = location.pathname.replace(/\/$/, '');
    const article = path.match(/^\/(?:article|chapter|book|referenceworkentry|protocol)\/(10\.\d{4,9}\/.+)$/i);
    if (!article) return null;
    const cited = normalize(document.querySelector('meta[name="citation_doi" i]')?.content);
    const doi = (cited || decodeURIComponent(article[1])).toLowerCase();
    const download = findControl([...document.querySelectorAll('a[href]')].filter(link => {
        if (link.origin !== 'https://link.springer.com') return false;
        try {
            return decodeURIComponent(link.pathname).toLowerCase() === `/content/pdf/${doi}.pdf`;
        } catch {
            return false;
        }
    }), /^download(?: (?:article|chapter|book))? pdf$/i);
    const institution = springerNatureInstitution(findControl, host => host === 'link.springer.com', path,
        /^log in via an institution$/i,
        '[data-test="access-article"] a:has([data-test="access-via-institution"])');
    const preview = [...document.querySelectorAll('.c-notes__text, .c-preview-message')].some(notice =>
        isShown(notice) && /^this is a preview of subscription content\b/i.test(normalize(notice.innerText)));
    return {doi, download, institution, preview, onArticle: true};
}
"""

OUP_ARTICLE_JS = f"const oupOrigin = 'https://{OUP_HOST}';\n" + r"""
const oupVisible = element => element && element.getClientRects().length &&
    getComputedStyle(element).visibility === 'visible' &&
    !element.closest('[inert], [aria-hidden="true"]');
const oupEnabled = element => oupVisible(element) && !element.matches(':disabled, [aria-disabled="true"]');
const oupControl = selector => [...document.querySelectorAll(selector)].find(oupEnabled);

function oupCookie() {
    if ([...document.querySelectorAll('#onetrust-pc-sdk')].some(oupVisible)) {
        const control = oupControl('#onetrust-pc-sdk button.ot-pc-refuse-all-handler') ||
            oupControl('#onetrust-pc-sdk button.save-preference-btn-handler');
        return {step: 'cookie_confirm', control};
    }
    return oneTrustCookie();
}

function oupArticle() {
    const route = location.pathname.match(/^\/([a-z0-9-]+)\/(?:advance-)?article(?:-abstract)?\/(?:[^/]+\/)*\d+\/?$/i);
    if (location.origin !== oupOrigin || !route) return null;
    const doi = document.querySelector('meta[name="citation_doi" i]')?.content.trim().toLowerCase();
    const journal = `/${route[1]}/`;
    const pdf = [...document.querySelectorAll('a.article-pdfLink[href]')].find(link =>
        oupEnabled(link) && link.origin === oupOrigin && link.pathname.startsWith(journal) &&
        /^(?:advance-)?article-pdf\//i.test(link.pathname.slice(journal.length)));
    const getAccess = oupControl('a.get-access-jumplink.js-no-access-jumplink');
    const institution = oupControl('.login-box a.login-box-button-panel.js-shibboleth-action');
    return {doi, pdf, getAccess, institution};
}
"""

TANDF_ARTICLE_JS = r"""
const tandfHost = /^(?:www\.)?tandfonline\.com$/i;

function tandfDoiRoute(path) {
    const match = path.match(/^\/doi\/(?:(full|abs|abstract|epdf|pdf|pdfdirect)\/)?(10\.\d{4,9}\/.+?)\/?$/i);
    try {
        return match ? {format: (match[1] || 'full').toLowerCase(), doi: decodeURIComponent(match[2]).toLowerCase()} : null;
    } catch {
        return null;
    }
}

function tandfSignInDoi(target) {
    if (target.protocol !== 'https:' || !tandfHost.test(target.hostname) || target.pathname !== '/action/ssostart') return null;
    try {
        const destination = new URL(new URLSearchParams(target.search).get('redirectUri'), target.origin);
        if (destination.protocol === 'https:' && tandfHost.test(destination.hostname)) {
            return tandfDoiRoute(destination.pathname)?.doi;
        }
    } catch {
        return null;
    }
}

function tandfArticle(isClickable) {
    const route = tandfDoiRoute(location.pathname);
    if (!route) return null;
    const citedDoi = document.querySelector('meta[name="publication_doi" i], meta[name="citation_doi" i]')
        ?.content.trim().toLowerCase();
    const selector = route.format === 'epdf' ? '.navbar-download a.download[href]' : 'a.show-pdf[href]';
    const links = [...document.querySelectorAll(selector)].filter(link =>
        isClickable(link) && link.protocol === 'https:' && tandfHost.test(link.hostname) &&
        tandfDoiRoute(link.pathname)?.doi === route.doi);
    const download = links.find(link => /^(?:pdf|pdfdirect)$/.test(tandfDoiRoute(link.pathname).format));
    const reader = links.find(link => tandfDoiRoute(link.pathname).format === 'epdf');
    const institution = [...document.querySelectorAll('.sso-links a[href]')].find(link =>
        isClickable(link) && /^access through your institution$/i.test(link.innerText.trim()) &&
        tandfSignInDoi(link) === route.doi);
    const restricted = Boolean(institution || isClickable(document.querySelector('#purchaseLink')));
    const campusAccess = [...document.querySelectorAll('.institution-image-text')].some(label =>
        new RegExp('\\b' + campus.en + '\\b|' + campus.zh, 'i').test(label.textContent));
    return {...route, citedDoi, download, reader, institution, restricted, campusAccess};
}
"""

ASH_ARTICLE_JS = r"""
const ashHost = /^(?:www\.)?ashpublications\.org$/i.test(location.hostname);
function ashArticle(expected, visible, normalize) {
    if (!ashHost || location.protocol !== 'https:' ||
        !/^\/[\w-]+\/article(?:-abstract)?\//i.test(location.pathname)) return null;
    const doi = normalize(document.querySelector('meta[name="citation_doi" i]')?.content).toLowerCase();
    if (!doi || doi !== expected) return {doi};

    // ASH also publishes citation_pdf_url in the abstract of a subscription-only paper.
    const cited = document.querySelector('meta[name="citation_pdf_url" i]')?.content;
    const citedPath = cited && new URL(cited, location.href).pathname;
    const journal = location.pathname.split('/')[1];
    const pdf = [...document.querySelectorAll('a.article-pdfLink[href], a.pdf.stats-item-pdf-download[href]')].find(link =>
        visible(link) && link.origin === location.origin && link.pathname.startsWith('/' + journal + '/article-pdf/') &&
        link.getAttribute('aria-disabled') !== 'true' && (!citedPath || link.pathname === citedPath));
    if (pdf) return {doi, pdf};
    const institution = [...document.querySelectorAll('a[href*="/retrieve/doi/"]')].find(link =>
        visible(link) && link.origin === 'https://linkinghub.elsevier.com' &&
        decodeURIComponent(link.pathname).toLowerCase() === '/retrieve/doi/' + expected &&
        /^sign in via your institution$/i.test(normalize(link.innerText)));
    const purchase = [...document.querySelectorAll('.buyThisResourceLink a.store-link')].some(link =>
        visible(link) && /^purchase this article$/i.test(normalize(link.innerText)));
    return {doi, institution, purchase};
}
"""

OVID_ARTICLE_JS = r"""
function ovidCookie(clickable) {
    const reject = [...document.querySelectorAll('#onetrust-reject-all-handler, #onetrust-pc-sdk .ot-pc-refuse-all-handler')]
        .find(clickable);
    return reject ? {step: 'cookie_confirm', control: reject} : oneTrustCookie();
}

function ovidArticle(clickable, normalize) {
    // The new LWW landing pages have no citation_doi. The slug follows the DOI after "~".
    const route = location.pathname.match(/^\/jnls\/([^/]+)\/(?:fulltext|abstract)\/(10\.\d{4,9}\/[^~/]+)(?:~[^/]*)?\/?$/i);
    if (!route) return null;
    const doi = decodeURIComponent(route[2]).toLowerCase();
    // The PDF icon opens a transient tab. Its matching Download PDF link can save in this tab.
    const link = [...document.querySelectorAll('.omni-body__article-links a[href]')].find(a =>
        clickable(a) && a.origin === location.origin &&
        a.pathname.split('~')[0].toLowerCase() === '/jnls/' + route[1].toLowerCase() + '/pdf/' + doi);
    if (link) return {doi, pdf: link};
    const institution = [...document.querySelectorAll('a.omni-sso-url')].find(a =>
        clickable(a) && /^institutional users\s+access through ovid$/i.test(normalize(a.innerText)));
    const restricted = Boolean(institution) || /\bfull text access for subscribers\b/i.test(document.body.innerText);
    return {doi, institution, restricted};
}
"""

_DOI_PAGE_STATE = (PAGE_STATE_JS + ONE_TRUST_COOKIE_JS + OVID_ARTICLE_JS + ASH_ARTICLE_JS + SCIENCE_DIRECT_ARTICLE_JS + WILEY_ARTICLE_JS +
                   ELSEVIER_JOURNAL_ARTICLE_JS + ATYPON_DOI_JS + SPRINGER_NATURE_WEB_JS + NATURE_ARTICLE_JS +
                   SPRINGER_LINK_ARTICLE_JS + OUP_ARTICLE_JS + TANDF_ARTICLE_JS + """
const resolver = new URL(arguments[0]);
if (!/^https?:$/.test(location.protocol) ||
    (location.origin === resolver.origin && location.pathname === resolver.pathname)) return page;

const isVisible = element => !!element.getClientRects().length && getComputedStyle(element).visibility === 'visible';
const normalize = value => (value || '').trim().replace(/\\s+/g, ' ');
const isCell = location.hostname === 'www.cell.com' || location.hostname === 'cell.com';
const isScienceDirect = location.hostname === 'www.sciencedirect.com' || location.hostname === 'sciencedirect.com';
const esmoOpenHost = /^(?:www\\.)?esmoopen\\.com$/;
const isEsmoOpen = esmoOpenHost.test(location.hostname);
const isLancet = lancetHost.test(location.hostname);
const isElsevierSubscriptionJournal = elsevierSubscriptionJournalHost(location.hostname);
const isWiley = wileyHost.test(location.hostname) && wileyPath.test(location.pathname);
if (isCell || isScienceDirect || isEsmoOpen || isLancet || isElsevierSubscriptionJournal) {
    // Elsevier's sign-in redirect can return a reused Chrome session to a different article.
    const expectedDoi = decodeURIComponent(resolver.pathname.slice(1)).toLowerCase();
    const citedDoi = normalize(document.querySelector('meta[name="citation_doi" i]')?.content).toLowerCase();
    if (citedDoi && citedDoi !== expectedDoi) {
        page.articleMismatch = citedDoi;
        return page;
    }
}

const isShown = element => element && isVisible(element) && !element.closest('[inert], [aria-hidden="true"]');
const isClickable = control => isShown(control) && !control.matches(':disabled, [aria-disabled="true"]');
const findControl = (controls, label) => Array.from(controls).find(control => isClickable(control) &&
    [control.innerText, control.getAttribute('aria-label'), control.title, control.value]
        .some(value => label.test(normalize(value))));
const cookieState = (cookie = oneTrustCookie()) => {
    if (!cookie) return null;
    page.cookiePrompt = true;
    return cookie.control ? [page, cookie.control] : page;
};

if (location.hostname === 'article.cjcrcn.org') {
    const path = decodeURIComponent(location.pathname).toLowerCase();
    const expected = decodeURIComponent(resolver.pathname.slice(1)).toLowerCase();
    const route = path.match(/^\\/(?:en|cn)\\/article\\/doi\\/(.+?)\\/?$/);
    if (!route) return page;
    const doi = route[1];
    if (doi !== expected) return {...page, articleMismatch: doi};
    page.onArticle = true;
    page.articleReady = document.readyState === 'complete';
    // The relative citation_pdf_url resolves to an HTML error page. Use the site's download handler.
    if (!arguments[1] || !page.articleReady || typeof window.downloadpdf !== 'function') return page;
    const button = Array.from(document.querySelectorAll('.download-pdf a[onclick]'))
        .find(link => isClickable(link) && /^\\s*downloadpdf\\s*\\(/.test(link.getAttribute('onclick')));
    // CJCR uses the entire article title as the filename, which can exceed Windows' path limit.
    return button ? [{...page, shortPdfName: true}, button] : page;
}

// LWW DOI URLs are redirects. Wait for Ovid instead of following generic links on the intermediate page.
if (location.hostname === 'journals.lww.com' && /^\\/10\\.\\d{4,9}\\//i.test(location.pathname)) return page;
if (location.origin === 'https://www.ovid.com' || location.origin === 'https://ovid.com') {
    const consent = cookieState(ovidCookie(isClickable));
    if (consent) return consent;
    const article = ovidArticle(isClickable, normalize);
    if (!article) return page;
    const expected = decodeURIComponent(resolver.pathname.slice(1)).toLowerCase();
    if (article.doi !== expected) return {...page, articleMismatch: article.doi};
    page.onArticle = true;
    page.articleReady = document.readyState === 'complete';
    if (!page.articleReady) return page;
    if (article.pdf) {
        if (!arguments[1]) return page;
        article.pdf.download = '';
        return [page, article.pdf];
    }
    if (article.restricted) {
        if (institutionalDownload) page.subscriptionUnavailable = campus.zh;
        else page.paidAccess = true;
    }
    return page;
}

const isAacr = host => host === 'aacrjournals.org' || host.endsWith('.aacrjournals.org');
const isAsco = host => host === 'ascopubs.org' || host === 'www.ascopubs.org';
const aacrProxyArticle = location.origin === aacrWebVpnOrigin &&
    location.pathname.match(/^(\\/https\\/[^/]+)(\\/[^/]+\\/article(?:-abstract)?\\/[^/]+\\/[^/]+\\/[^/]+\\/)/i);
if (aacrWebVpnOrigin && !aacrProxyArticle) return page;
const isAacrArticle = isAacr(location.hostname) || Boolean(aacrProxyArticle);
if (aacrProxyArticle) {
    const expectedDoi = decodeURIComponent(resolver.pathname.slice(1)).toLowerCase();
    const citedDoi = normalize(document.querySelector('meta[name="citation_doi" i]')?.content).toLowerCase();
    if (!citedDoi) return page;
    if (citedDoi !== expectedDoi) {
        page.articleMismatch = citedDoi;
        return page;
    }
    page.onArticle = true;
}
const accessRegion = document.querySelector('main, [role="main"]') || document.body;
const purchaseLabel = /^(?:(?:buy|purchase) (?:this )?(?:article(?: access| pdf)?|pdf))$/i;
const subscriptionNotice = /\\b(?:this is a preview of subscription content|subscription (?:is )?required to (?:access|read|view) (?:this|the) (?:full )?(?:article|text|content))\\b/i;

if (location.origin === 'https://jnm.snmjournals.org') {
    if (!location.pathname.startsWith('/content/')) return page;
    const expected = decodeURIComponent(resolver.pathname.slice(1)).toLowerCase();
    const cited = normalize(document.querySelector('meta[name="citation_doi" i]')?.content).toLowerCase();
    if (!cited) return page;
    if (cited !== expected) return {...page, articleMismatch: cited};
    const agree = document.querySelector('#popup-buttons .agree-button');
    if (isClickable(agree)) return [{...page, cookiePrompt: true}, agree];
    const consent = cookieState();
    if (consent) return consent;

    page.onArticle = true;
    page.articleReady = document.readyState === 'complete';
    if (!page.articleReady) return page;
    // Even subscription-only abstracts show a PDF tab and a Download PDF link.
    const notice = document.querySelector('.pane-article-access-text');
    if (isShown(notice) && /this article requires a subscription|access to this article can also be purchased/i
        .test(normalize(notice.innerText))) return {...page, paidAccess: true};
    if (!arguments[1]) return page;

    const citedPdf = document.querySelector('meta[name="citation_pdf_url" i]')?.content;
    if (!citedPdf) return page;
    const pdf = new URL(citedPdf, location.href);
    if (pdf.origin !== location.origin || !pdf.pathname.startsWith('/content/jnumed/') ||
        !pdf.pathname.endsWith('.full.pdf')) return page;
    // The PDF tab opens the reader. Its Download PDF action delivers the file.
    const downloadPath = pdf.pathname.replace(/\\.full\\.pdf$/, '.full-text.pdf');
    const links = [...document.querySelectorAll('a[href*=".pdf"]')].filter(link =>
        link.origin === location.origin && isClickable(link));
    const download = links.find(link => link.pathname === downloadPath);
    if (download) return [page, download];
    const icon = links.find(link => link.pathname === pdf.pathname && link.matches('a[data-panel-name$="_tab_pdf"]'));
    if (icon) return [{...page, pdfMenu: true}, icon];
    return page;
}

if (location.origin === 'https://www.frontiersin.org' || location.origin === 'https://frontiersin.org') {
    const route = /^\\/(?:journals\\/[^/]+\\/)?articles\\/(10\\.3389\\/[^/]+)\\/(full|pdf)\\/?$/i;
    const article = location.pathname.match(route);
    if (!article) return page;
    const expected = decodeURIComponent(resolver.pathname.slice(1)).toLowerCase();
    const cited = normalize(document.querySelector('meta[name="citation_doi" i]')?.content);
    for (const doi of [decodeURIComponent(article[1]), cited]) {
        if (doi && doi.toLowerCase() !== expected) return {...page, articleMismatch: doi};
    }
    if (article[2].toLowerCase() === 'pdf') return page;
    const consent = cookieState();
    if (consent) return consent;
    page.onArticle = true;
    page.articleReady = document.readyState === 'complete';
    if (!page.articleReady || !arguments[1]) return page;

    // The main PDF action is separate from the adjacent format dropdown.
    const pdf = [...document.querySelectorAll('a.ToolbarDownload__action[href], a[data-event="dt_toolbar_download-click-pdf"][href]')]
        .find(link => {
            const target = link.pathname.match(route);
            return isClickable(link) && link.origin === location.origin && target?.[2].toLowerCase() === 'pdf' &&
                decodeURIComponent(target[1]).toLowerCase() === expected;
        });
    if (pdf) return [page, pdf];
    return page;
}

if (ashHost) {
    const expected = decodeURIComponent(resolver.pathname.slice(1)).toLowerCase();
    const article = ashArticle(expected, isClickable, normalize);
    if (!article?.doi) return page;
    if (article.doi !== expected) return {...page, articleMismatch: article.doi};
    const consent = cookieState();
    if (consent) return consent;
    page.onArticle = true;
    page.articleReady = document.readyState === 'complete';
    if (!page.articleReady) return page;
    if (article.pdf) return arguments[1] ? [page, article.pdf] : page;
    page.paidAccess = Boolean(article.institution || article.purchase);
    page.missingPdf = !page.paidAccess;
    return page;
}

if (location.origin === oupOrigin) {
    const article = oupArticle();
    if (!article?.doi) return page;
    const expectedDoi = decodeURIComponent(resolver.pathname.slice(1)).toLowerCase();
    if (article.doi !== expectedDoi) return {...page, articleMismatch: article.doi};
    const consent = cookieState(oupCookie());
    if (consent) return consent;
    page.onArticle = true;
    page.articleReady = document.readyState === 'complete';
    if (!page.articleReady) return page;
    if (article.pdf) return arguments[1] ? [page, article.pdf] : page;
    if (article.getAccess || article.institution) {
        if (institutionalDownload) page.subscriptionUnavailable = campus.zh;
        else page.paidAccess = true;
    }
    return page;
}

if (tandfHost.test(location.hostname)) {
    if (location.protocol !== 'https:') return page;
    const article = tandfArticle(isClickable);
    if (!article) return page;
    const expectedDoi = decodeURIComponent(resolver.pathname.slice(1)).toLowerCase();
    const mismatch = [article.doi, article.citedDoi].find(value => value && value !== expectedDoi);
    if (mismatch) return {...page, articleMismatch: mismatch};
    const consent = cookieState();
    if (consent) return consent;

    page.articleReady = document.readyState === 'complete';
    if (!page.articleReady) return page;
    if (article.format === 'epdf') {
        if (article.download) return {...page, pdfUrl: article.download.href, pdfFollowup: true};
        const menu = document.querySelector('.navbar-download #new-download-btn');
        if (isClickable(menu) && menu.getAttribute('aria-expanded') !== 'true') {
            return [{...page, pdfMenu: true}, menu];
        }
    } else {
        page.onArticle = !/^(?:pdf|pdfdirect)$/.test(article.format);
        const pdf = article.download || article.reader;
        if (pdf && arguments[1]) return {...page, pdfUrl: pdf.href};
    }
    if (article.restricted && !article.download && !article.reader) {
        if (article.campusAccess || institutionalDownload) page.subscriptionUnavailable = campus.zh;
        else page.paidAccess = true;
    }
    return page;
}

const isJama = /^(?:www\\.)?jamanetwork\\.com$/.test(location.hostname);
if (isJama || jamaWebVpnOrigin) {
    if (location.protocol !== 'https:') return page;
    const proxyRoute = jamaWebVpnOrigin && location.origin === jamaWebVpnOrigin &&
        location.pathname.match(/^\\/https\\/[^/]+(\\/journals\\/.+)$/i);
    const articlePath = jamaWebVpnOrigin ? proxyRoute?.[1] : location.pathname;
    const article = articlePath?.match(/^\\/journals\\/([a-z0-9-]+)\\/(?:fullarticle|article-abstract)\\/(\\d+)\\/?$/i);
    if (!article) return page;

    const expectedDoi = decodeURIComponent(resolver.pathname.slice(1)).toLowerCase();
    const citedDoi = normalize(document.querySelector('meta[name="citation_doi" i]')?.content).toLowerCase();
    if (!citedDoi) return page;
    if (citedDoi !== expectedDoi) return {...page, articleMismatch: citedDoi};
    const consent = cookieState();
    if (consent) return consent;

    page.onArticle = true;
    page.articleReady = document.readyState === 'complete';
    const accessDialog = [...document.querySelectorAll(
        '.js-modal-free-pdf-reveal.open, .js-modal-paid-pdf-reveal.open, .js-modal-no-access-reveal.open'
    )].some(isShown);
    if (accessDialog) {
        if (jamaWebVpnOrigin) page.subscriptionUnavailable = campus.zh;
        else page.paidAccess = true;
        return page;
    }
    if (!page.articleReady || !arguments[1]) return page;
    const [, journal, articleId] = article;
    const pdfPath = `/journals/${journal}/articlepdf/${articleId}/`;
    if (jamaWebVpnOrigin) {
        // With institutional access JAMA can leave the footer's data attributes empty.
        const download = document.querySelector('a#bottomPdfDownload[href]');
        const proxyPrefix = location.pathname.slice(0, -articlePath.length);
        const href = download?.getAttribute('href')?.split(/[?#]/)[0];
        if (isClickable(download) && (!download.dataset.articleId || download.dataset.articleId === articleId) &&
            (href.startsWith(pdfPath) || href.startsWith(proxyPrefix + pdfPath)) && href.toLowerCase().endsWith('.pdf')) {
            return [page, download];
        }
    }
    const pdf = document.querySelector('#pdf-link.js-pdfaccess[data-article-url]');
    if (isClickable(pdf) && pdf.dataset.articleId === articleId && pdf.dataset.articleUrl.startsWith(pdfPath)) {
        return [page, pdf];
    }
    return page;
}

if (location.hostname === 'www.ingentaconnect.com' || location.hostname === 'ingentaconnect.com') {
    if (!location.pathname.startsWith('/content/')) return page;
    const expectedDoi = decodeURIComponent(resolver.pathname.slice(1)).toLowerCase();
    const route = location.pathname.match(/^\\/content\\/(10\\.[0-9]+(?:\\.[0-9]+)*\\/.+?)\\/?$/i);
    const routeDoi = route ? decodeURIComponent(route[1]).toLowerCase() : '';
    const citationDoi = document.querySelector(
        'meta[name="citation_doi" i], meta[name="dc.identifier" i][content^="info:doi/" i]'
    )?.content;
    const doiLink = citationDoi ? null : [...document.querySelectorAll('a[href]')].find(link =>
        /^(?:dx\\.)?doi\\.org$/i.test(link.hostname) &&
        /^doi\\s*:?$/i.test(normalize(link.previousElementSibling?.textContent)));
    const citedDoi = normalize(citationDoi || (doiLink && decodeURIComponent(doiLink.pathname.slice(1))))
        .replace(/^(?:info:doi\\/|https?:\\/\\/(?:dx\\.)?doi\\.org\\/)/i, '').toLowerCase();
    const mismatch = [routeDoi, citedDoi].find(value => value && value !== expectedDoi);
    if (mismatch) return {...page, articleMismatch: mismatch};
    if (!routeDoi && !citedDoi) return page;

    const consent = cookieState();
    if (consent) return consent;
    page.onArticle = true;
    page.articleReady = document.readyState === 'complete';
    if (!arguments[1]) return page;

    for (const link of document.querySelectorAll('a.fulltext.pdf[data-popup^="/search/download?"]')) {
        if (!isClickable(link)) continue;
        const target = new URL(link.dataset.popup, location.origin);
        if (target.pathname !== '/search/download' || target.searchParams.get('mimetype') !== 'application/pdf') continue;
        // Use the visible icon and keep Ingenta's download in the tab that owns the download session.
        link.href = target.href;
        link.target = '_self';
        link.addEventListener('click', event => event.stopImmediatePropagation(), {capture: true, once: true});
        return [page, link];
    }

    if (!page.articleReady) return page;
    const controls = document.querySelectorAll('a[href], button, [role="button"], input[type="image"], input[type="submit"]');
    const pdfLabel = /^download(?: (?:this )?(?:article|pdf))?(?:\\s*\\(pdf[^)]*\\))?$/i;
    const download = [...controls].find(control => {
        if (!isClickable(control) || control.closest('nav, footer')) return false;
        const icon = control.querySelector('img');
        const labels = [control.innerText, control.title, control.getAttribute('aria-label'), control.value,
                        control.alt, icon?.alt, icon?.title].map(normalize);
        if (!labels.some(label => pdfLabel.test(label))) return false;

        // The article's download card distinguishes this icon from citation and supplement downloads.
        for (let panel = control.parentElement; panel && panel !== document.body; panel = panel.parentElement) {
            const text = normalize(panel.innerText);
            if (text.length > 200) break;
            if (/^download article\\s*:/i.test(text)) return true;
        }
        return false;
    });
    if (download) return [page, download];
    page.paidAccess = subscriptionNotice.test(normalize(accessRegion?.innerText)) ||
        Boolean(findControl(accessRegion?.querySelectorAll('a[href], button') || [], purchaseLabel));
    return page;
}

const jnccnHost = /^(?:www\\.)?jnccn\\.org$/i;
if (jnccnHost.test(location.hostname)) {
    if (location.protocol !== 'https:') return page;

    const article = location.pathname
        .replace(/^\\/configurable\\/content\\//i, '/').replace(/\\$002f/gi, '/')
        .replace(/^\\/view\\//i, '/');
    if (!/^\\/journals\\/jnccn\\/(?:[^/]+\\/)*article-[^/]+\\.xml$/i.test(article)) return page;
    const citedDoi = normalize(document.querySelector('meta[name="citation_doi" i]')?.content).toLowerCase();
    if (!citedDoi) return page;
    const expectedDoi = decodeURIComponent(resolver.pathname.slice(1)).toLowerCase();
    if (citedDoi !== expectedDoi) return {...page, articleMismatch: citedDoi};

    const consent = cookieState();
    if (consent) return consent;
    page.onArticle = true;
    page.articleReady = document.readyState === 'complete';
    if (!page.articleReady || !arguments[1]) return page;

    const pdf = article.replace(/\\.xml$/i, '.pdf');
    const links = [...document.querySelectorAll('a.content-download.pdf-download[href]')].filter(link =>
        link.protocol === 'https:' && jnccnHost.test(link.hostname) &&
        (link.pathname === `/downloadpdf/view${pdf}` || link.pathname === `/downloadpdf${pdf}`));
    const download = findControl(links, /^download pdf to print$/i);
    return download ? [page, download] : page;
}

if (location.hostname === 'jitc.bmj.com') {
    if (location.protocol !== 'https:') return page;
    const articlePath = path => path.replace(/^\\/content\\/jitc\\//i, '/content/').replace(/\\/$/, '');
    const article = articlePath(location.pathname).replace(/\\.(?:abstract|full)$/i, '');
    if (!article.startsWith('/content/') || /\\.pdf$/i.test(article)) return page;
    const citedDoi = normalize(document.querySelector('meta[name="citation_doi" i]')?.content).toLowerCase();
    if (!citedDoi) return page;
    const expectedDoi = decodeURIComponent(resolver.pathname.slice(1)).toLowerCase();
    if (citedDoi !== expectedDoi) return {...page, articleMismatch: citedDoi};

    const cookie = oneTrustCookie();
    if (cookie?.step === 'cookie_settings') {
        const reject = document.querySelector('#onetrust-banner-sdk #onetrust-reject-all-handler');
        if (isClickable(reject)) cookie.control = reject;
    }
    const consent = cookieState(cookie);
    if (consent) return consent;
    page.onArticle = true;
    page.articleReady = document.readyState === 'complete';
    if (!page.articleReady || !arguments[1]) return page;

    const suffix = /(?:\\.full)?\\.pdf$/i;
    const pdfLinks = [...document.querySelectorAll('a[href*=".pdf" i]')].filter(link =>
        link.origin === location.origin && suffix.test(link.pathname) &&
        articlePath(link.pathname).replace(suffix, '') === article);
    const download = findControl(pdfLinks, /^(?:download )?pdf$/i);
    // Open the visible button's link in the collecting tab so Chrome associates the PDF with it.
    if (download) page.pdfUrl = download.href;
    return page;
}

if (location.hostname === 'spj.science.org') {
    if (location.protocol !== 'https:') return page;
    const article = location.pathname.match(/^\\/doi\\/(?:(?:abs|full)\\/)?(10\\..+?)\\/?$/i);
    if (!article) return page;
    const expectedDoi = decodeURIComponent(resolver.pathname.slice(1)).toLowerCase();
    const articleDoi = decodeURIComponent(article[1]).toLowerCase();
    const citedDoi = normalize(document.querySelector('meta[name="citation_doi" i]')?.content).toLowerCase();
    if (articleDoi !== expectedDoi || (citedDoi && citedDoi !== expectedDoi)) {
        return {...page, articleMismatch: articleDoi !== expectedDoi ? articleDoi : citedDoi};
    }
    const consent = cookieState();
    if (consent) return consent;
    page.onArticle = true;
    page.articleReady = document.readyState === 'complete';
    if (!page.articleReady || !arguments[1]) return page;

    const pdfLinks = [...document.querySelectorAll('a[href*="/doi/pdf/" i]')].filter(link => {
        const target = link.pathname.match(/^\\/doi\\/pdf\\/(10\\..+?)\\/?$/i);
        if (link.origin !== location.origin || !target) return false;
        try {
            return decodeURIComponent(target[1]).toLowerCase() === expectedDoi;
        } catch {
            return false;
        }
    });
    const download = pdfLinks.find(isClickable);
    if (download) return [page, download];

    // The PDF icon can open View Options before the article's download link becomes visible.
    const controls = accessRegion.querySelectorAll('button, [role="button"], a[href^="#"]');
    const menu = findControl(controls, /^(?:pdf|(?:download|view) (?:article )?pdf|view options)$/i) ||
        [...controls].find(control => {
            if (!isClickable(control)) return false;
            const target = control.getAttribute('aria-controls') || control.getAttribute('data-bs-target') ||
                control.getAttribute('data-target') || control.getAttribute('href');
            const panel = target && document.getElementById(target.replace(/^#/, ''));
            return panel && pdfLinks.some(link => panel.contains(link));
        });
    if (menu) return [{...page, pdfMenu: true}, menu];
    return page;
}

const isSpringerLink = location.hostname === 'link.springer.com';
if (isSpringerLink || natureHost(location.hostname)) {
    const consent = springerNatureCookie(isShown);
    if (consent) return [{...page, cookiePrompt: true}, consent.control];
    const inspect = isSpringerLink ? springerLinkArticle : natureArticle;
    const article = inspect(findControl, isShown, normalize);
    if (!article) return page;
    const expectedDoi = decodeURIComponent(resolver.pathname.slice(1)).toLowerCase();
    if (article.doi !== expectedDoi) return {...page, articleMismatch: article.doi};
    page.onArticle = article.onArticle;
    page.articleReady = document.readyState === 'complete';
    if (article.download) return arguments[1] ? [page, article.download] : page;
    if (page.articleReady && article.denial) {
        page.subscriptionUnavailable = article.denial;
    } else if (page.articleReady && (article.institution || article.purchase || article.preview)) {
        if (isSpringerLink && institutionalDownload) page.subscriptionUnavailable = campus.zh;
        else page.paidAccess = true;
    }
    return page;
}

const webvpnArticle = institutionalDownload && location.origin === """ + repr(FUDAN_WEBVPN_ORIGIN) + """;
const rsnaOrigin = 'https://""" + RSNA_HOST + """';
const proxyRoute = webvpnArticle && location.pathname.match(/^(\\/https\\/[^/]+)\\/doi\\/(?:[a-z]+\\/)?10\\.1016\\//i);
const isJaccOrigin = origin => /^https:\\/\\/(?:www\\.)?jacc\\.org$/i.test(origin);
const jacc = isJaccOrigin(location.origin) || Boolean(proxyRoute);
if (location.origin === rsnaOrigin || jacc) {
    const prefix = proxyRoute ? proxyRoute[1] : '';
    const article = atyponDoiPage(location.pathname.slice(prefix.length));
    if (!article) return page;
    const expected = decodeURIComponent(resolver.pathname.slice(1)).toLowerCase();
    const cited = normalize(document.querySelector('meta[name="publication_doi" i], meta[name="citation_doi" i]')?.content);
    for (const doi of [article.doi, cited]) {
        if (doi && doi.toLowerCase() !== expected) return {...page, articleMismatch: doi};
    }
    if (jacc) {
        const reject = document.querySelector('#onetrust-banner-sdk #onetrust-reject-all-handler');
        if (isClickable(reject)) return [{...page, cookiePrompt: true}, reject];
        const consent = cookieState();
        if (consent) return consent;
    } else {
        const ok = document.querySelector('#cookie-popup button#agree');
        if (isClickable(ok)) return [{...page, cookiePrompt: true}, ok];
    }
    page.onArticle = !article.pdf;
    page.articleReady = document.readyState === 'complete';
    // RSNA's article PDF icon can be usable while unrelated resources are still loading.
    const earlyRsnaArticle = !jacc && page.onArticle && document.readyState === 'interactive';
    if (!page.articleReady && !earlyRsnaArticle) return page;

    // The purchase page includes a PDF URL even when the article is locked.
    const paywall = jacc && [...document.querySelectorAll('.denial-block')].some(block =>
        isShown(block) && /this article requires a subscription or purchase/i.test(normalize(block.innerText)));
    if (paywall || findControl(document.querySelectorAll('.btn--access'), /^get access$/i)) {
        if (proxyRoute) page.subscriptionUnavailable = campus.zh;
        else page.paidAccess = true;
        return page;
    }
    const matches = link => {
        const publisher = jacc ? isJaccOrigin(link.origin) : link.origin === rsnaOrigin;
        if (!publisher && !(proxyRoute && link.origin === location.origin &&
            link.pathname.startsWith(prefix + '/doi/'))) return false;
        const path = publisher ? link.pathname : link.pathname.slice(prefix.length);
        const route = atyponDoiPage(path);
        return route?.pdf && route.doi === expected && link.href !== location.href;
    };
    if (article.pdf) {
        const download = [...document.querySelectorAll('#app-navbar a.navbar-download[href]')]
            .find(link => isClickable(link) && matches(link) && new URL(link.href).searchParams.get('download') === 'true');
        if (download) return {...page, pdfUrl: download.href, pdfFollowup: true};
        return page;
    }
    if (!arguments[1]) return page;
    const icon = [...document.querySelectorAll('a.btn--pdf[href]')].find(link => isClickable(link) && matches(link));
    if (!icon) return page;
    // The proxied reader can stall. Click the article's own download control via WebVPN.
    const direct = document.querySelector('a#downloadPdfUrl[href]');
    if (proxyRoute && direct && isVisible(direct) && matches(direct) &&
        direct.dataset.doi?.toLowerCase() === expected) return [page, direct];
    return [page, icon];
}

// AACR shares the WebVPN origin but uses /article/ paths, not AJR's /doi/ routes.
const ajrProxy = webvpnArticle && !aacrProxyArticle;
if (ajrProxy || location.origin === 'https://www.ajronline.org' || location.origin === 'https://ajronline.org') {
    const prefix = ajrProxy ? location.pathname.match(/^\\/https\\/[^/]+(?=\\/doi\\/)/)?.[0] : '';
    if (ajrProxy && !prefix) return page;
    const route = (url, base = prefix) => url.pathname.slice(base.length)
        .match(/^\\/doi\\/(?:(abs|abstract|full|epdf|pdf|pdfdirect)\\/)?(10\\.\\d{4,9}\\/[^/]+)\\/?$/i);
    const article = route(location);
    if (!article) return page;
    const expected = decodeURIComponent(resolver.pathname.slice(1)).toLowerCase();
    const cited = normalize(document.querySelector('meta[name="publication_doi" i], meta[name="citation_doi" i]')?.content);
    for (const doi of [decodeURIComponent(article[2]), cited]) {
        if (doi && doi.toLowerCase() !== expected) return {...page, articleMismatch: doi};
    }
    const consent = cookieState();
    if (consent) return consent;
    const format = (article[1] || '').toLowerCase();
    const reader = format === 'epdf';
    page.articleReady = document.readyState === 'complete';
    if (!page.articleReady) return page;
    const pdfRoute = link => {
        // WebVPN can expose the publisher URL on the DOM link and rewrite it only on click.
        if (link.origin === location.origin && link.pathname.startsWith(prefix + '/doi/')) return route(link);
        if (ajrProxy && ['https://www.ajronline.org', 'https://ajronline.org'].includes(link.origin)) {
            return route(link, '');
        }
        return null;
    };
    const matches = link => {
        // AJR marks the visible Download PDF and Get Access panels aria-hidden.
        if (!isVisible(link) || link.matches(':disabled, [aria-disabled="true"], [inert]')) return false;
        const target = pdfRoute(link);
        return target && decodeURIComponent(target[2]).toLowerCase() === expected &&
            (reader ? /^(pdf|pdfdirect)$/i : /^(epdf|pdf|pdfdirect)$/i).test(target[1]);
    };
    if (reader) {
        // AJR's reader offers both the article PDF and a separate PDF Plus.
        const pdf = [...document.querySelectorAll('a.download.list-button[href]')].find(matches);
        if (pdf) return {...page, pdfFollowup: true, pdfUrl: pdf.href};
        // The toolbar appears before the reader has initialized its menu handlers.
        if (!document.querySelector('.page[data-page-number] canvas')) return page;
        const menu = document.querySelector('button#new-download-btn');
        if (isClickable(menu) && menu.getAttribute('aria-expanded') !== 'true') {
            return [{...page, pdfMenu: true}, menu];
        }
        return page;
    }
    if (format === 'pdf' || format === 'pdfdirect') return page;
    page.onArticle = true;
    const links = [...document.querySelectorAll('a.btn--pdf[href]')].filter(matches);
    // WebVPN rewrites navigation on click. Prefer the verified Download PDF control over the reader.
    const pdf = (ajrProxy && links.find(link => /^pdf$/i.test(pdfRoute(link)[1]))) || links[0];
    if (pdf) return arguments[1] ? [page, pdf] : page;
    page.paidAccess = [...document.querySelectorAll('.btn--access')].some(control =>
        isVisible(control) && /^get access$/i.test(normalize(control.innerText)));
    if (ajrProxy && page.paidAccess) page.subscriptionUnavailable = campus.zh;
    page.missingPdf = !page.paidAccess;
    return page;
}

if (isScience || isAua || isAsco(location.hostname)) {
    const article = atyponDoiPage(location.pathname);
    if (!article) return page;
    const expectedDoi = decodeURIComponent(resolver.pathname.slice(1)).toLowerCase();
    const doiMeta = isAua || isScience ? 'meta[name="publication_doi" i], meta[name="citation_doi" i]' : 'meta[name="citation_doi" i]';
    const citedDoi = normalize(document.querySelector(doiMeta)?.content).toLowerCase();
    if (article.doi !== expectedDoi || (citedDoi && citedDoi !== expectedDoi)) {
        page.articleMismatch = article.doi !== expectedDoi ? article.doi : citedDoi;
        return page;
    }
    page.onArticle = !article.pdf;
    page.articleReady = document.readyState === 'complete';
    if (isScience) {
        const consent = cookieState(scienceCookie(isClickable));
        if (consent) return consent;
        if (!page.articleReady) return page;
        if (scienceRestricted(isShown)) {
            if (institutionalDownload) page.subscriptionUnavailable = campus.zh;
            else page.paidAccess = true;
            return page;
        }
        const pdf = sciencePdf(expectedDoi, isClickable, article.pdf);
        if (article.pdf && pdf) return {...page, pdfUrl: pdf.href, pdfFollowup: true};
        if (pdf && arguments[1]) return [page, pdf];
        return page;
    }
    const consent = cookieState();
    if (consent) return consent;

    if (isAua) {
        if (!page.articleReady) return page;
        // Restricted AUA pages also expose PDF links. They open a login or purchase page.
        if (auaAccessDenied(isShown)) {
            if (institutionalDownload) page.subscriptionUnavailable = campus.zh;
            else page.paidAccess = true;
            return page;
        }
        const links = [...document.querySelectorAll('a[href*="/doi/"]')].filter(link => {
            if (!isClickable(link) || link.origin !== location.origin) return false;
            const route = atyponDoiPage(link.pathname);
            return route?.pdf && route.doi === expectedDoi && link.href !== location.href;
        });
        if (article.pdf) {
            const download = links.find(link => link.matches('#app-navbar a.navbar-download') &&
                link.pathname.toLowerCase().startsWith('/doi/pdf/') &&
                new URL(link.href).searchParams.get('download') === 'true');
            if (download) return {...page, pdfUrl: download.href, pdfFollowup: true};
            return page;
        }
        if (!arguments[1]) return page;
        const icon = links.find(link => link.matches('a.main-link[aria-label="PDF" i]'));
        const pdf = icon || findControl(links, /^download pdf$/i);
        if (pdf) return [page, pdf];
        return page;
    }

    if (findControl(document.querySelectorAll('.btn--access'), /^get access$/i)) {
        if (institutionalDownload) page.subscriptionUnavailable = campus.zh;
        else page.paidAccess = true;
        return page;
    }
    const candidates = [...document.querySelectorAll('a[href]')].flatMap(link => {
        if (!isClickable(link) || link.closest('footer, nav') || typeof link.href !== 'string') return [];
        if (link.protocol !== 'https:' || !isAsco(link.hostname)) return [];
        const route = atyponDoiPage(link.pathname);
        if (!route?.pdf || route.doi !== expectedDoi || link.href === location.href ||
            (article.pdf && (!route.direct || article.direct))) return [];
        return [{link, direct: route.direct}];
    });
    const pdf = candidates.find(candidate => candidate.direct) || candidates[0];
    if (pdf) {
        if (!arguments[1] && !article.pdf) return page;
        page.pdfFollowup = article.pdf;
        page.pdfUrl = pdf.link.href;
        return page;
    }

    const subscriptionControl = findControl(
        [...(accessRegion?.querySelectorAll('a[href], button, [role="button"]') || [])]
            .filter(control => !control.closest('header, footer, nav')),
        /^(?:get access|purchase (?:access|(?:this )?article)|buy (?:this )?article|institutional log.?in|sign in via (?:your )?institution|log in via (?:your )?institution)$/i,
    );
    const denied = subscriptionNotice.test(normalize(accessRegion?.innerText)) ||
        Array.from(document.querySelectorAll('h1, h2')).some(heading =>
            isShown(heading) && /^(?:access denied|purchase (?:access|(?:this )?article)|subscription required)$/i.test(normalize(heading.innerText)));
    if (denied || subscriptionControl) {
        if (institutionalDownload) page.subscriptionUnavailable = campus.zh;
        else page.paidAccess = true;
    } else if (page.articleReady && !article.pdf) {
        page.missingPdf = true;
    }
    return page;
}

if (isWiley) {
    const consent = cookieState();
    if (consent) return consent;

    const expectedDoi = wileyDoi(resolver.pathname.slice(1));
    const article = wileyArticle(expectedDoi, findControl, isShown, normalize);
    if (!article) return page;
    if (article.doi !== expectedDoi) {
        page.articleMismatch = article.doi;
        return page;
    }
    if (article.denied && document.readyState === 'complete') {
        if (institutionalDownload) page.subscriptionUnavailable = campus.zh;
        else if (article.restricted) page.downloadRestricted = true;
        else page.paidAccess = true;
        return page;
    }

    if (article.cookiePrompt) return [{...page, cookiePrompt: true}, article.consent];
    if (article.reader) {
        if (article.readerMenu) {
            page.pdfMenu = true;
            return [page, article.readerMenu];
        }
        if (article.pdfUrl && (article.readerDownload || !arguments[1] || institutionalDownload)) {
            // Keep the PDF request in the current collection tab.
            page.pdfFollowup = true;
            page.pdfUrl = article.pdfUrl;
        }
        return page;
    }

    page.onArticle = true;
    page.articleReady = document.readyState === 'complete';
    if (!page.articleReady) return page;
    if (!article.hasAccess) {
        page.paidAccess = true;
        return page;
    }
    if (!arguments[1]) return page;

    return article.button ? [page, article.button] : page;
}

if (isScienceDirect) {
    const consent = cookieState();
    if (consent) return consent;

    const article = scienceDirectArticle(findControl, isShown, normalize);
    page.onArticle = Boolean(article);
    if (!article) return page;
    const {content, controls, view, institution, subscriptionUnavailable} = article;
    const citedDoi = normalize(document.querySelector('meta[name="citation_doi" i]')?.content).toLowerCase();
    if (subscriptionUnavailable && citedDoi === decodeURIComponent(resolver.pathname.slice(1)).toLowerCase()) {
        page.subscriptionUnavailable = subscriptionUnavailable;
        return page;
    }
    if (view && arguments[1]) return [page, view];

    page.articleReady = document.readyState === 'complete';
    page.paidAccess = page.articleReady && !view && Boolean(
        institution || findControl(controls, purchaseLabel) ||
        subscriptionNotice.test(normalize(content?.innerText))
    );
    return page;
}

if (isElsevierSubscriptionJournal) {
    const consent = cookieState();
    if (consent) return consent;

    const article = elsevierSubscriptionArticle(findControl, isClickable, normalize);
    if (!article || !normalize(document.querySelector('meta[name="citation_doi" i]')?.content)) return page;
    page.onArticle = true;
    page.articleReady = document.readyState === 'complete';
    if (!page.articleReady) return page;
    if (article.denied) page.subscriptionUnavailable = '当前机构';
    else if (article.download) return arguments[1] ? [page, article.download] : page;
    else if (institutionalDownload && article.restricted) page.subscriptionUnavailable = campus.zh;
    else page.paidAccess = article.restricted;
    return page;
}

if (isEsmoOpen || isLancet) {
    const consent = cookieState();
    if (consent) return consent;

    const article = isLancet ? elsevierAccessArticle(lancetHost, findControl, isClickable) :
        elsevierJournalArticle(esmoOpenHost, isClickable);
    if (!article) return page;
    page.onArticle = article.onArticle;
    page.articleReady = document.readyState === 'complete';

    if (isLancet) {
        if (!page.onArticle || !page.articleReady) return page;
        if (article.getAccess && (!institutionalDownload || !article.download)) {
            page.paidAccess = true;
            return page;
        }
        return article.download && arguments[1] ? [page, article.download] : page;
    }

    const {pdfLinks: [pdf], accessControls} = article;
    const accessLabel = /^(?:get access|access through your (?:organization|institution))$/i;
    page.paidAccess = page.articleReady && Boolean(subscriptionNotice.test(normalize(accessRegion.innerText)) ||
        (!pdf && (findControl(accessControls, accessLabel) || findControl(accessControls, purchaseLabel))));
    if (pdf && page.onArticle && arguments[1] && !page.paidAccess) return [page, pdf];
    return page;
}

const purchaseControls = accessRegion?.querySelectorAll('a[href], button, [role="button"], input[type="submit"]') || [];
const aacrPurchaseLabel = isAacrArticle &&
    Array.from(document.querySelectorAll('h1')).some(heading =>
        isVisible(heading) && /\\bavailable to purchase$/i.test(normalize(heading.innerText)));

// A generic sign-in prompt or missing PDF link does not establish paid access.
page.paidAccess = aacrPurchaseLabel ||
    subscriptionNotice.test(normalize(accessRegion?.innerText)) ||
    (Boolean(document.querySelector('h1, meta[name="citation_title"]')) &&
        Array.from(purchaseControls).some(control =>
            !control.closest('footer, nav') && isVisible(control) &&
            [control.innerText, control.getAttribute('aria-label'), control.value].some(
                label => purchaseLabel.test(normalize(label)))));
if (page.paidAccess) return page;

if (isCell) {
    const cookieBanner = document.querySelector('#onetrust-banner-sdk');
    const cookiePreferences = document.querySelector('#onetrust-pc-sdk');
    const consent = cookieState();
    if (consent) return consent;
    if (!cookieBanner && !cookiePreferences && document.readyState !== 'complete' &&
        document.querySelector('script[src*="/scripttemplates/otSDKStub.js"]')) return page;

    const controls = document.querySelectorAll('a, button, [role="button"], [role="menuitem"], ' +
        'input[type="button"], input[type="submit"]');

    const extended = findControl(controls, /^extended pdf\\b/i);
    if (extended) {
        page.extendedPdf = true;
        return [page, extended];
    }
    // The same button can start a download or reveal the available PDF versions.
    const download = findControl(controls, /^download (?:article )?pdf(?: \\([^)]*\\))?$/i);
    if (download && arguments[1]) return [page, download];
    if (!download && document.querySelector('meta[name="citation_title" i], meta[name="citation_doi" i]')) {
        const articleTools = Array.from(controls).filter(control => control.closest('.article-tools'));
        page.paidAccess = Boolean(findControl(articleTools, /^get access$/i));
    }
    page.articleReady = document.readyState === 'complete';
    return page;
}

if (!arguments[1]) return page;

const pdfUrl = value => {
    if (!value?.trim()) return null;
    try {
        const url = new URL(value, document.baseURI);
        return /^https?:$/.test(url.protocol) && url.href.split('#')[0] !== location.href.split('#')[0]
            ? url.href : null;
    } catch {
        return null;
    }
};

const pdfLabel = /^(?:(?:download|view|read|open|get)\\s+)?(?:full(?:[ -]text)?(?: article)?\\s+)?pdf(?:\\s+(?:download|version))?(?:\\s*\\([^)]*\\))?$/i;
const supplementary = /supplement|supporting[-_ ](?:information|data)/i;
const pdfLabels = link => [link.getAttribute('aria-label'), link.title, link.innerText];
const isPdfLabel = label => label && pdfLabel.test(label.trim().replace(/\\s+/g, ' '));

if (isAacrArticle) {
    // AACR includes a citation PDF URL on articles that require a subscription.
    const citedPdf = pdfUrl(document.querySelector('meta[name="citation_pdf_url" i]')?.content);
    const proxyPrefix = aacrProxyArticle?.[1];
    const publisherPath = path => proxyPrefix && path.startsWith(proxyPrefix + '/')
        ? path.slice(proxyPrefix.length) : path;
    const citedPath = citedPdf ? publisherPath(new URL(citedPdf).pathname) : null;
    const articlePdfPrefix = aacrProxyArticle &&
        aacrProxyArticle[2].replace(/\\/article(?:-abstract)?\\//i, '/article-pdf/');
    for (const link of document.querySelectorAll('a[href*="/article-pdf/"]')) {
        if (!isVisible(link) || link.getAttribute('aria-disabled') === 'true') continue;
        const url = pdfUrl(link.href);
        if (!url) continue;
        const target = new URL(url);
        const labels = pdfLabels(link);
        const proxyLink = aacrProxyArticle && target.origin === location.origin &&
            target.pathname.startsWith(proxyPrefix + '/');
        const aacrLink = isAacr(target.hostname) && (!aacrProxyArticle || target.protocol === 'https:');
        const targetPath = publisherPath(target.pathname);
        if (!(aacrLink || proxyLink) || !targetPath.includes('/article-pdf/') ||
            supplementary.test(target.pathname) || labels.some(label => label && supplementary.test(label))) continue;
        if (targetPath === citedPath || labels.some(isPdfLabel)) {
            if (aacrProxyArticle) {
                // The portal rewrites the clicked AACR link into the authenticated WebVPN route.
                if (!targetPath.startsWith(articlePdfPrefix) || (citedPath && targetPath !== citedPath)) continue;
                return [page, link];
            }
            page.pdfUrl = url;
            return page;
        }
    }
    page.missingPdf = document.readyState === 'complete' &&
        (Boolean(aacrProxyArticle) || /^\\/[^/]+\\/article(?:-abstract)?\\//.test(location.pathname)) &&
        Boolean(document.querySelector('meta[name="citation_title"], h1'));
    return page;
}

const metadata = document.querySelectorAll('meta[name="citation_pdf_url" i][content], ' +
    'link[rel~="alternate"][type="application/pdf"][href]');
for (const entry of metadata) {
    page.pdfUrl = pdfUrl(entry.content || entry.href);
    if (page.pdfUrl) return page;
}

for (const link of document.querySelectorAll('a[href]')) {
    const labels = pdfLabels(link);
    if (supplementary.test(link.pathname) || labels.some(label => label && supplementary.test(label))) continue;
    if (labels.some(isPdfLabel)) {
        page.pdfUrl = pdfUrl(link.href);
        if (page.pdfUrl) return page;
    }
}

page.articleReady = document.readyState === 'complete';
return page;
""")

DOI_PAGE_STATE = "const institutionalDownload = false, aacrWebVpnOrigin = null, jamaWebVpnOrigin = null;\n" + _DOI_PAGE_STATE
INSTITUTION_DOI_PAGE_STATE = (
    "const institutionalDownload = true, aacrWebVpnOrigin = null, jamaWebVpnOrigin = null;\n" + _DOI_PAGE_STATE
)
AACR_WEBVPN_DOI_PAGE_STATE = (
    f"const institutionalDownload = true, aacrWebVpnOrigin = '{FUDAN_WEBVPN_ORIGIN}', jamaWebVpnOrigin = null;\n"
    + _DOI_PAGE_STATE
)
JAMA_WEBVPN_DOI_PAGE_STATE = (
    f"const institutionalDownload = true, aacrWebVpnOrigin = null, jamaWebVpnOrigin = '{FUDAN_WEBVPN_ORIGIN}';\n"
    + _DOI_PAGE_STATE
)


def doi_request(doi: str) -> tuple[str, str]:
    """Return the validated DOI and its resolver URL."""
    doi = doi.strip()
    if re.match(r"https?://", doi, re.IGNORECASE):
        resolver_url = urlsplit(doi)
        if resolver_url.hostname in {"doi.org", "dx.doi.org"}:
            doi = unquote(resolver_url.path.removeprefix("/"))

    if not re.fullmatch(r"10\.[0-9]+(?:\.[0-9]+)*/[^\s\x00-\x1f\x7f]+", doi):
        raise ValueError(f"请输入有效的 DOI，例如 {_EXAMPLE}。")

    prefix, suffix = doi.split("/", 1)
    return doi, f"{DOI_URL}{prefix}/{quote(suffix, safe='')}"


def collect(
    doi: str, *, output_dir: str | Path = DEFAULT_OUTPUT_DIR, debug_port: int = DEFAULT_PORT,
    tab=None, stopped=None,
) -> Path:
    """Resolve a DOI and return the absolute path of the article PDF saved by Chrome."""
    doi, article_url = doi_request(doi)
    prefix, suffix = doi.split("/", 1)
    encoded_suffix = quote(suffix, safe="")
    filename = f"{prefix}_{encoded_suffix}"
    if len(filename) > 200:
        digest = sha256(doi.encode()).hexdigest()[:20]
        filename = f"{filename[:170]}-{digest}"
    destination = Path(output_dir).expanduser().resolve() / f"{filename}.pdf"
    return collect_pdf(article_url, destination, page_script=FUDAN.script(DOI_PAGE_STATE), article_id=doi, debug_port=debug_port,
                       tab=tab, stopped=stopped)


def main(argv: list[str] | None = None) -> int:
    return run_cli(collect, description="在 Chrome 中解析 DOI 并下载一篇文章的 PDF。",
                   argument="doi", example=_EXAMPLE, default_output=DEFAULT_OUTPUT_DIR, argv=argv)


if __name__ == "__main__":
    raise SystemExit(main())
