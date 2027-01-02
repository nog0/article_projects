"""Collect remaining PDFs through Chrome, with institutional access when needed."""

import argparse
import csv
import json
import re
import sqlite3
import sys
from collections import Counter
from contextlib import ExitStack, nullcontext
from functools import partial
from math import isfinite
from pathlib import Path
from tempfile import TemporaryDirectory, mkdtemp
from urllib.parse import unquote, urlsplit

import domain_limits
import limited_collection
from browser_pdf import DEFAULT_PORT, PAGE_TIMEOUT, ArticleMismatchError, isolated_collection_tabs
from doi_collect import SCIENCE_DIRECT_HOSTS, doi_request
from fudan_login import (FUDAN, INSTITUTIONS, account_school, institution_key, save_login_interactively,
                         validate_accounts)
from institution_collect import FudanWebVpnSession, collect_article
from oa_archive import has_pdf, load_citations, lookup, open_catalog, write_citation_csv
from oa_download import DOI_PATTERN, MISSING_CSV_NAME
from oa_sources import public_url
from run_paths import WORKSPACE, add_sources_argument, latest_stage_input, sources_path, stage_output


REMAINING_CSV_NAME = "remaining.csv"
DEFAULT_INTERVAL_RANGE = (1.2, 2.0)
DEFAULT_WORKERS = 4
SCIENCE_DIRECT_DOWNLOADS_PER_PROFILE = 90
SCIENCE_DIRECT_DOWNLOAD_HOSTS = SCIENCE_DIRECT_HOSTS | {"pdf.sciencedirectassets.com"}


def _doi_from_link(value):
    url = public_url(value)
    if not url:
        return ""
    address = urlsplit(url)
    if address.hostname in {"doi.org", "dx.doi.org"}:
        doi = unquote(address.path).removeprefix("/")
        if DOI_PATTERN.fullmatch(doi):
            return doi
    return ""


def _doi_route(row, citation, doi_from_link):
    raw_doi = citation.get("doi", "").strip()
    doi = raw_doi if raw_doi.lower().startswith(("http://", "https://")) else row["doi"]
    try:
        return doi_request(doi or doi_from_link) if doi or doi_from_link else ("", "")
    except ValueError:
        if doi_from_link:
            return doi_request(doi_from_link)
        raise


def _download(browser, doi, resolver, destination, stopped=None, webvpn_session=None, school=FUDAN,
              *, page_timeout=PAGE_TIMEOUT):
    source_urls = []
    try:
        pdf = collect_article(browser, doi, resolver, destination, record_sources=source_urls.extend,
                              stopped=stopped, webvpn_session=webvpn_session, school=school, page_timeout=page_timeout)
    except ArticleMismatchError as error:
        if domain_limits.CURRENT.get():
            raise
        print(f"{error}换用新的 Chrome 会话重试一次。", flush=True)
        with isolated_collection_tabs(1, queue="doi") as [fresh]:
            pdf = collect_article(fresh.browser, doi, resolver, destination, stopped=stopped, school=school,
                                  page_timeout=page_timeout)
    sciencedirect = any(urlsplit(url).hostname in SCIENCE_DIRECT_DOWNLOAD_HOSTS for url in source_urls)
    return pdf, sciencedirect


class _BrowserLease:
    """Own one temporary Chrome user-data directory for one collection worker."""

    def __init__(self, preferred_port):
        self._preferred_port = preferred_port
        self._stack = None
        self.browser = None
        self.webvpn_session = None

    def open(self):
        if self._stack is not None:
            raise RuntimeError("浏览器租约已处于打开状态。")
        stack = ExitStack()
        try:
            [tab] = stack.enter_context(
                isolated_collection_tabs(1, queue="doi", preferred_port=self._preferred_port)
            )
        except BaseException:
            stack.close()
            raise
        self._stack = stack
        self.browser = tab.browser
        self.webvpn_session = FudanWebVpnSession()

    def close(self):
        stack, self._stack = self._stack, None
        self.browser = None
        self.webvpn_session = None
        if stack is not None:
            stack.close()


def collect_remaining(csv_path, *, output=None, sources_dir=None, debug_port=DEFAULT_PORT, interval=None,
                      interval_range=None, workers=DEFAULT_WORKERS, test=False, serials=(), institution="fudan", policy=None,
                      page_timeout=PAGE_TIMEOUT):
    """Process DOI citations and report the records still missing a PDF."""
    school = INSTITUTIONS[institution_key(institution)]
    if policy is None:
        policy = domain_limits.Policy(domain_limits.DEFAULT_POLICY, institution=institution)
    print(f"模块 3 启用配额策略 {policy.digest[:12]}，未单独配置的站点默认使用{school.chinese}。", flush=True)
    if page_timeout < 1:
        raise ValueError("--page-timeout 必须是正整数（秒）。")
    if not 1 <= debug_port <= 65535:
        raise ValueError("Chrome 调试端口须在 1 到 65535 之间。")
    if interval_range is None:
        interval_range = DEFAULT_INTERVAL_RANGE if interval is None else (interval, interval)
    minimum, maximum = interval_range
    if not (isfinite(minimum) and isfinite(maximum) and 0 <= minimum <= maximum):
        raise ValueError("采集间隔须为有限的非负秒数，且下限不能超过上限。")
    if workers < 1:
        raise ValueError("并发数须为正整数。")
    if test and output is not None:
        raise ValueError("测试模式不输出清单，请去掉 --output。")

    csv_path = Path(csv_path)
    rows, fields, original = load_citations(csv_path, allow_unidentified=True)
    if "serial_no" not in fields:
        raise ValueError("模块 3 输入清单须包含 serial_no 列。")
    sources = sources_path(WORKSPACE, sources_dir)
    report = None if test else stage_output(WORKSPACE, REMAINING_CSV_NAME, csv_path, output, sources_dir=sources)
    if report and report.resolve() == csv_path.resolve():
        raise ValueError("模块 3 的输入和输出清单须使用不同路径。")

    requested = set(serials)
    citations = {}
    links = {}
    found = set()
    for item, values in original:
        citation = dict(zip(fields, values))
        serial = citation["serial_no"].strip()
        found.add(serial)
        if not requested or serial in requested:
            citations.setdefault(item, citation)
        if linked_doi := _doi_from_link(citation.get("pdf_url")):
            links.setdefault(item, linked_doi)
    if missing := requested - found:
        raise ValueError(f"指定序号在缺件清单中未找到：{', '.join(sorted(missing))}。")

    paid_items = set()
    counts = Counter()
    if test:
        parent = WORKSPACE / "test_downloads" if sources_dir is None else sources
        parent.mkdir(parents=True, exist_ok=True)
        destination = Path(mkdtemp(prefix="module3-test-", dir=parent))
        print(f"模块 3 测试 PDF 目录 {destination}", flush=True)
        staging = nullcontext(destination)
        catalog = nullcontext(None)
    else:
        staging = TemporaryDirectory(prefix="article-module3-")
        catalog = open_catalog(sources)

    with ExitStack() as resources:
        if report and report.resolve() in {(report.parent / file).resolve() for file in
                                          ("domain_report.csv", "article_report.csv", "collection_summary.json", "run.json")}:
            raise ValueError("缺件清单不能覆盖任务记录和配额报告")
        validate_accounts(policy)
        if report:
            report.parent.mkdir(parents=True, exist_ok=True)
            resources.enter_context(limited_collection.directory_lock(report.parent))
        connection = resources.enter_context(catalog)
        directory = resources.enter_context(staging)
        try:
            jobs = []
            for row in rows:
                item = row["item"]
                citation = citations.get(item)
                doi = resolver = ""
                doi_error = None
                try:
                    doi, resolver = _doi_route(row, citation or {}, links.get(item, ""))
                except ValueError as error:
                    doi_error = error
                if doi:
                    row["doi"] = doi.lower()
                if connection is not None and has_pdf(sources, lookup(connection, row)[1]):
                    counts["existing"] += 1
                    continue
                if not citation:
                    counts["skipped"] += 1
                    continue

                serial = citation["serial_no"].strip()
                if doi_error:
                    print(f"序号 {serial} 保留在清单中，{doi_error}", file=sys.stderr, flush=True)
                    counts["failed"] += 1
                    continue
                if not doi:
                    counts["skipped"] += 1
                    continue
                if not re.fullmatch(r"[1-9][0-9]{0,19}", serial):
                    print(f"序号 {serial!r} 无效，题录保留在清单中。", file=sys.stderr, flush=True)
                    counts["failed"] += 1
                    continue

                open_access = citation.get("open_access", "").strip().lower()
                if open_access not in {"yes", "no"}:
                    open_access = "unknown"
                archive_row = {**row, "title": citation["title"].strip() or row["title"],
                               "source": citation.get("source", "").strip() or row["source"]}
                jobs.append((archive_row, serial, doi, resolver, open_access))

            target = Path(directory) if test else report.parent
            target.mkdir(parents=True, exist_ok=True)
            limited_collection.collect(
                policy, jobs, citations, target, sources, school, workers, debug_port, interval_range,
                counts, paid_items, test, _BrowserLease, partial(_download, page_timeout=page_timeout),
                SCIENCE_DIRECT_DOWNLOADS_PER_PROFILE,
            )
        finally:
            if connection is not None:
                missing = {row["item"] for row in rows if not has_pdf(sources, lookup(connection, row)[1])}
                remaining = []
                oa_column = fields.index("open_access") if "open_access" in fields else None
                for item, values in original:
                    if item in missing:
                        if item in paid_items and oa_column is not None:
                            values[oa_column] = "no"
                        remaining.append(values)
                write_citation_csv(report, fields, remaining)
                print(f"模块 3 缺件共 {len(remaining)} 条，保存到 {report}", flush=True)
    return (destination if test else report), counts


def main(argv=None):
    parser = argparse.ArgumentParser(description="模块 3 在 Chrome 中补齐 PDF，需要时使用机构访问。")
    parser.add_argument("--csv", type=Path, help="模块 2 的缺 PDF 清单，默认使用最近的 download_report.csv")
    parser.add_argument("--output", type=Path, help="最终缺件清单，默认保存在任务目录的 remaining.csv")
    add_sources_argument(parser)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="优先使用的 Chrome 调试端口")
    intervals = parser.add_mutually_exclusive_group()
    intervals.add_argument("--interval", type=float,
                           help="同一浏览器连续任务之间固定等待的秒数")
    minimum, maximum = DEFAULT_INTERVAL_RANGE
    intervals.add_argument("--interval-range", type=float, nargs=2, metavar=("MIN", "MAX"),
                           help=f"每个浏览器在连续任务之间随机等待的秒数范围，默认 {minimum:g}–{maximum:g} 秒")
    parser.add_argument("--page-timeout", type=int, default=PAGE_TIMEOUT,
                        help=f"文章页和机构访问每步等待上限（秒），默认 {PAGE_TIMEOUT}")
    parser.add_argument("--workers", type=int, default=DEFAULT_WORKERS,
                        help=f"并发浏览器数，每个浏览器使用独立临时用户数据目录，默认 {DEFAULT_WORKERS}")
    parser.add_argument("--serial", action="append", default=[], help="只处理指定序号，可重复传入")
    parser.add_argument("--test", action="store_true", help="测试下载，每次在 test_downloads/ 或 --sources-dir 下新建独立目录")
    parser.add_argument("--institution", type=institution_key, choices=INSTITUTIONS,
                        help="机构登录方式，默认 fudan（复旦大学），szu 为深圳大学")
    parser.add_argument("--save-login", action="store_true", help="交互保存所选机构的账号密码到本机 JSON 配置")
    domain_limits.options(parser)
    args = parser.parse_args(argv)
    try:
        if args.save_login:
            policy = domain_limits.load_policy(args, {})
            school = INSTITUTIONS[args.institution or "fudan"]
            if args.account:
                info = policy.accounts[args.account]
                school = account_school(INSTITUTIONS[info["institution"]], info["id"])
            config = save_login_interactively(school)
            print(f"{school.chinese}登录配置已保存到 {config}。", flush=True)
            return 0
        source = args.csv if args.csv is not None else latest_stage_input(
            WORKSPACE, MISSING_CSV_NAME, sources_dir=args.sources_dir)
        # A direct invocation on a managed run must honor its saved policy too.
        parent = source.expanduser().resolve().parent
        manifest = parent / "run.json"
        state = {}
        if manifest.is_file() and source.name in {MISSING_CSV_NAME, REMAINING_CSV_NAME}:
            state = json.loads(manifest.read_text(encoding="utf-8"))
            if not isinstance(state, dict):
                raise ValueError("任务记录无效")
        policy = domain_limits.load_policy(args, state)
        _, counts = collect_remaining(source, output=args.output, sources_dir=args.sources_dir,
                                      debug_port=args.port, interval=args.interval,
                                      interval_range=args.interval_range, workers=args.workers,
                                      test=args.test, serials=args.serial, page_timeout=args.page_timeout,
                                      institution=args.institution or state.get("institution") or "fudan", policy=policy)
        print(f"模块 3 结束 {dict(counts)}", flush=True)
        return 1 if counts["failed"] else 2 if counts["deferred"] else 0
    except KeyboardInterrupt:
        print("模块 3 退出原因：收到停止请求。", file=sys.stderr, flush=True)
        return 130
    except ModuleNotFoundError as error:
        if error.name != "DrissionPage":
            raise
        print(f'请先运行 "{sys.executable}" -m pip install -r requirements.txt 安装依赖。', file=sys.stderr, flush=True)
        return 1
    except (OSError, RuntimeError, ValueError, csv.Error, sqlite3.Error) as error:
        print(f"模块 3 失败：{error}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
