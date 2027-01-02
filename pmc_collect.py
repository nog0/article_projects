"""Download a single PMC article PDF through Chrome."""

import re
from pathlib import Path

from browser_pdf import DEFAULT_PORT, PAGE_STATE_JS, collect_pdf, run_cli


PMC_ARTICLES_URL = "https://pmc.ncbi.nlm.nih.gov/articles/"
DEFAULT_OUTPUT_DIR = Path(__file__).resolve().parent / "sources" / "pmc"

_PMC_PAGE_STATE = PAGE_STATE_JS + """
if (responseStatus === 403) return {...page, forbidden: true};

const article = new URL(arguments[0]);
const articlePath = article.pathname.replace(/\\/$/, '');
const onArticle = location.origin === article.origin &&
                  location.pathname.replace(/\\/$/, '') === articlePath;
page.onArticle = onArticle && Boolean(document.querySelector('article, meta[name="citation_title"]'));

if (onArticle && arguments[1]) {
    const links = document.querySelectorAll('a[href*="pdf"], meta[name="citation_pdf_url"][content]');
    const pdfPath = articlePath + '/pdf';
    for (const link of links) {
        const url = new URL(link.href || link.content, location.href);
        if (url.origin === article.origin &&
            (url.pathname === pdfPath || url.pathname.startsWith(pdfPath + '/'))) {
            const rect = link.getBoundingClientRect();
            if (link.matches('a[href]') && rect.width > 0 && rect.height > 0 &&
                getComputedStyle(link).visibility === 'visible') {
                page.pdfLink = url.href;
                break;
            }
            page.pdfUrl ??= url.href;
        }
    }
    page.missingPdf = !page.pdfLink && !page.pdfUrl && document.readyState === 'complete' && page.onArticle;
}
return page;
"""


def collect(
    pmcid: str, *, output_dir: str | Path = DEFAULT_OUTPUT_DIR, debug_port: int = DEFAULT_PORT,
    tab=None, stopped=None,
) -> Path:
    """Download the PMC PDF and return its absolute path. Verification waits for the user."""
    pmcid = pmcid.strip().upper()
    if not re.fullmatch(r"PMC[0-9]+", pmcid):
        raise ValueError("PMCID 格式应为 PMC 加数字，例如 PMC6248326。")

    destination = Path(output_dir).expanduser().resolve() / f"{pmcid}.pdf"
    return collect_pdf(f"{PMC_ARTICLES_URL}{pmcid}/", destination,
                       page_script=_PMC_PAGE_STATE, article_id=pmcid, debug_port=debug_port, tab=tab, stopped=stopped)


def main(argv: list[str] | None = None) -> int:
    return run_cli(collect, description="在 Chrome 中打开 PMC 并下载一篇文章的 PDF。",
                   argument="pmcid", example="PMC6248326", default_output=DEFAULT_OUTPUT_DIR, argv=argv)


if __name__ == "__main__":
    raise SystemExit(main())
