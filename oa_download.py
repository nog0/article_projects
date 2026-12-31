"""Download open-access PDFs through PMC and OpenAlex."""

import argparse
import csv
import hashlib
import os
import re
import sqlite3
import sys
from collections import Counter
from concurrent.futures import CancelledError, ThreadPoolExecutor, as_completed, wait
from contextlib import suppress
from functools import partial
from pathlib import Path
from threading import Event
from urllib.parse import quote, unquote, urlsplit
from xml.etree.ElementTree import ParseError

from curl_cffi import CurlError
from curl_cffi.requests.exceptions import HTTPError

from oa_archive import archive_pdf, has_pdf, is_pdf, load_citations, lookup, open_catalog, write_citation_csv
from oa_sources import (
    Access, OPENALEX_BATCH_SIZE, PMC_ARTICLES, REQUEST_ERRORS, find_openalex, find_pmc, get, retry_request,
)
from run_paths import WORKSPACE, add_sources_argument, sources_path, stage_output


MISSING_CSV_NAME = "download_report.csv"
DEFAULT_TIMEOUT = 30
DEFAULT_PMC_WORKERS = 8
DEFAULT_DOWNLOAD_WORKERS = 5
PDF_URL_FIELD = "pdf_url"
DOI_PATTERN = re.compile(r"10\.[0-9]+(?:\.[0-9]+)*/[^\s\x00-\x1f\x7f]+")
STRONG_ETAG = re.compile(r'"[!#-~]*"')


def _error_message(error, *, api_key=None):
    # Network diagnostics can include the OpenAlex API key in the request URL.
    if isinstance(error, HTTPError) and error.response is not None:
        return f"HTTP {error.response.status_code}"
    if isinstance(error, CurlError):
        return f"{type(error).__name__} (curl {error.code})"
    if api_key:
        return type(error).__name__
    return str(error) or type(error).__name__


def _find_access(find, identifier, serial_no, fallback):
    try:
        access = find(identifier)
    except (*REQUEST_ERRORS, ParseError) as error:
        print(f"序号 {serial_no} 查询失败：{_error_message(error)}", file=sys.stderr, flush=True)
        return "error", fallback
    return (None if access.sources else "not_found"), access


def _fetch_pdf(url, pdf, timeout, stopped):
    """Publish a complete staging file; keep interrupted transfers separate from PDFs."""
    part = pdf.with_suffix(".part")
    validator = pdf.with_suffix(".etag")
    if any(path.is_symlink() for path in (pdf, part, validator)):
        raise ValueError("Unexpected symlink in the download cache.")
    if is_pdf(pdf):
        validator.unlink(missing_ok=True)
        return
    # If-Range needs a strong validator. A weak tag or no tag requires a fresh copy.
    offset = part.stat().st_size if part.is_file() and validator.is_file() else 0
    etag = validator.read_text(encoding="utf-8") if offset else ""
    if not STRONG_ETAG.fullmatch(etag):
        offset = 0

    while True:
        headers = {"Accept-Encoding": "identity"}
        if offset:
            headers.update({"Range": f"bytes={offset}-", "If-Range": etag})
        try:
            with get(url, timeout, stream=True, headers=headers) as response:
                identity = response.headers.get("Content-Encoding", "identity").lower() == "identity"
                current = response.headers.get("ETag", "")
                if response.status_code == 200:
                    # The server may ignore Range or return a newer representation.
                    offset = 0
                    size = response.headers.get("Content-Length")
                    total = int(size) if size and identity else None
                    validator.unlink(missing_ok=True)
                elif offset and response.status_code == 206:
                    match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", response.headers.get("Content-Range", ""))
                    if (not match or not identity or (current and current != etag)
                            or int(match[1]) != offset or int(match[2]) + 1 != int(match[3])
                            or int(match[3]) <= offset):
                        validator.unlink(missing_ok=True)
                        offset = 0
                        continue
                    total = int(match[3])
                    print(f"从第 {offset:,} 字节继续下载 {pdf.name}", flush=True)
                else:
                    raise ValueError(f"Unexpected PDF status {response.status_code}.")
                with part.open("ab" if offset else "wb") as file:
                    if not offset and identity and current and STRONG_ETAG.fullmatch(current):
                        validator.write_text(current, encoding="utf-8")
                    for chunk in response.iter_content():
                        if stopped.is_set():
                            raise CancelledError()
                        file.write(chunk)
                    if total is not None and file.tell() != total:
                        raise ValueError("Incomplete PDF response.")
        except HTTPError as error:
            if offset and error.response is not None and error.response.status_code in (412, 416):
                validator.unlink(missing_ok=True)
                offset = 0
                continue
            raise
        part.replace(pdf)
        validator.unlink(missing_ok=True)
        return


def _download_pdf(row, serial_no, access, *, sources, staging, timeout, stopped):
    if staging.is_symlink():
        raise ValueError(f"下载缓存不能是符号链接：{staging}")
    staging.mkdir(mode=0o700, parents=True, exist_ok=True)
    for source in dict.fromkeys(access.sources):
        key = hashlib.sha256(f"{row['item']}:{row['doi']}:{row['pmcid']}:{source.url}".encode()).hexdigest()
        pdf = staging / f"{key}.pdf"
        try:
            retry_request(partial(_fetch_pdf, source.url, pdf, timeout, stopped), stopped=stopped)
            if stopped.is_set():
                return None, access
            if not is_pdf(pdf):
                pdf.unlink(missing_ok=True)
                raise ValueError("Response is not a complete PDF.")
            result = archive_pdf(sources, row, staging.parent.name, pdf=pdf, url=source.url,
                                 version=source.version, serial_no=serial_no)
        except CancelledError:
            return None, access
        except (*REQUEST_ERRORS, RuntimeError, sqlite3.Error) as error:
            print(f"序号 {serial_no} 获取 PDF 失败：{_error_message(error)}", file=sys.stderr, flush=True)
            if isinstance(error, HTTPError) and error.response is not None and error.response.status_code == 403:
                break
            continue
        pdf.unlink(missing_ok=True)
        print(f"序号 {serial_no} PDF 已入库 {sources / result['path']}", flush=True)
        return result["status"], access
    return "error", access


def _run_pending(pmc_jobs, doi_jobs, *, sources, staging, api_key, openalex_direct, timeout,
                 pmc_workers, download_workers, counts, results):
    stopped = Event()
    download = partial(_download_pdf, sources=sources, staging=staging, timeout=timeout, stopped=stopped)
    lookup_pmc = partial(find_pmc, timeout=timeout, stopped=stopped)

    def process_pmc(row, serial_no):
        if stopped.is_set():
            return None, None
        pmcid = row["pmcid"]
        page = f"{PMC_ARTICLES}{pmcid}/" if re.fullmatch(r"PMC[0-9]+", pmcid) else ""
        fallback = Access("yes", page)
        try:
            status, access = _find_access(lookup_pmc, pmcid, serial_no, fallback)
        except CancelledError:
            return None, fallback
        if status is not None:
            return status, access
        return download(row, serial_no, access)

    futures = {}
    try:
        with (
            ThreadPoolExecutor(max_workers=pmc_workers, thread_name_prefix="pmc") as pmc_pool,
            ThreadPoolExecutor(max_workers=download_workers, thread_name_prefix="openalex-pdf") as download_pool,
        ):
            queues = {"doi": [], "pmcid": []}

            def submit_openalex(field):
                batch = queues[field]
                if not batch:
                    return
                queues[field] = []
                print(f"OpenAlex 批量查询 {len(batch)} 条 {field.upper()}", flush=True)
                try:
                    accesses = find_openalex([row[field] for row, _ in batch], timeout, field=field,
                                             api_key=api_key, direct=openalex_direct, stopped=stopped)
                except REQUEST_ERRORS as error:
                    print(f"OpenAlex {field.upper()} 批次查询失败：{_error_message(error, api_key=api_key)}",
                          file=sys.stderr, flush=True)
                    counts["error"] += len(batch)
                    return
                for row, serial_no in batch:
                    item = row["item"]
                    access = accesses[row[field]]
                    results[item] = access
                    if access.sources:
                        futures[download_pool.submit(download, row, serial_no, access)] = item
                    else:
                        counts["not_found"] += 1

            def queue_openalex(row, serial_no, field):
                queues[field].append((row, serial_no))
                if len(queues[field]) == OPENALEX_BATCH_SIZE:
                    submit_openalex(field)

            try:
                pmc_futures = {}
                for row, serial_no in pmc_jobs:
                    future = pmc_pool.submit(process_pmc, row, serial_no)
                    pmc_futures[future] = (row, serial_no)
                    futures[future] = row["item"]
                for row, serial_no in doi_jobs:
                    queue_openalex(row, serial_no, "doi")
                for future in as_completed(pmc_futures):
                    row, serial_no = pmc_futures[future]
                    status, access = future.result()
                    futures.pop(future)
                    if access is not None:
                        results[row["item"]] = access
                    if status == "not_found":
                        field = "doi" if DOI_PATTERN.fullmatch(row["doi"]) else "pmcid"
                        queue_openalex(row, serial_no, field)
                    elif status is not None:
                        counts[status] += 1
                for field in queues:
                    submit_openalex(field)
                wait(futures)
            except BaseException:
                stopped.set()
                for future in futures:
                    future.cancel()
                raise
    finally:
        for future, item in futures.items():
            if not future.done() or future.cancelled():
                continue
            status, access = future.result()
            if status is not None:
                counts[status] += 1
            if access is not None:
                results[item] = access


def _write_missing(sources, output, rows, fieldnames, inputs, results):
    fields = list(fieldnames)
    fields.extend(field for field in ("open_access", PDF_URL_FIELD) if field not in fieldnames)
    with open_catalog(sources) as connection:
        missing = {row["item"]: row for row in rows if not has_pdf(sources, lookup(connection, row)[1])}
    remaining = []
    for item, values in inputs:
        citation = missing.get(item)
        if citation is None:
            continue
        row = dict(zip(fieldnames, values))
        pmcid = row.get("pmcid", "").strip().upper() or citation["pmcid"]
        access = results.get(item)
        if re.fullmatch(r"PMC[0-9]+", pmcid):
            row["open_access"] = "yes"
            row[PDF_URL_FIELD] = f"{PMC_ARTICLES}{pmcid}/"
        else:
            if access is not None:
                row["open_access"] = access.label
            doi = citation["doi"]
            raw_doi = row.get("doi", "").strip()
            if DOI_PATTERN.fullmatch(doi) and raw_doi.lower().startswith(("http://", "https://")):
                doi = unquote(urlsplit(raw_doi).path.removeprefix("/")).lower()
            row[PDF_URL_FIELD] = f"https://doi.org/{quote(doi, safe='/')}" if DOI_PATTERN.fullmatch(doi) else ""
        row["open_access"] = row.get("open_access") or "unknown"
        remaining.append([row.get(field, "") for field in fields])
    write_citation_csv(output, fields, remaining)


def download_open_access(
    csv_path, *, output=None, sources_dir=None, timeout=DEFAULT_TIMEOUT, openalex_api_key=None,
    openalex_direct=True, pmc_workers=DEFAULT_PMC_WORKERS, download_workers=DEFAULT_DOWNLOAD_WORKERS,
):
    """Download missing PDFs and return the remaining CSV path and status counts."""
    if min(timeout, pmc_workers, download_workers) < 1:
        raise ValueError("Timeout and worker counts must be positive.")
    csv_path = Path(csv_path)
    rows, fieldnames, inputs = load_citations(csv_path, allow_unidentified=True)
    sources = sources_path(WORKSPACE, sources_dir)
    output = stage_output(WORKSPACE, MISSING_CSV_NAME, csv_path, output, sources_dir=sources)
    if output.resolve() == csv_path.resolve():
        raise ValueError("输入 CSV 和缺件报告须使用不同路径。")
    api_key = (openalex_api_key if openalex_api_key is not None else os.getenv("OPENALEX_API_KEY", "")).strip()
    counts = Counter()
    results = {}
    by_item = {}
    for item, values in inputs:
        by_item.setdefault(item, dict(zip(fieldnames, values)))

    pmc_jobs, doi_jobs = [], []
    with open_catalog(sources) as connection:
        for row in rows:
            _, prior = lookup(connection, row)
            row["pmcid"] = row["pmcid"] or prior.get("pmcid", "")
            item = row["item"]
            if has_pdf(sources, prior):
                counts["existing"] += 1
                continue
            serial_no = by_item[item].get("serial_no", "").strip() or str(item)
            if row["pmcid"]:
                pmc_jobs.append((row, serial_no))
            elif DOI_PATTERN.fullmatch(row["doi"]):
                doi_jobs.append((row, serial_no))
            else:
                counts["not_found"] += 1
                results[item] = Access()

    print(f"Workspace: {WORKSPACE}\nSources: {sources}\nUnique citations: {len(rows)}", flush=True)
    print(f"PMC queue: {len(pmc_jobs)} ({pmc_workers} workers); "
          f"OpenAlex initial queue: {len(doi_jobs)} (up to {OPENALEX_BATCH_SIZE} identifiers per lookup, "
          f"{download_workers} download workers)", flush=True)
    staging = output.parent / ".oa-partials"
    try:
        _run_pending(pmc_jobs, doi_jobs, sources=sources, staging=staging, api_key=api_key,
                     openalex_direct=openalex_direct, timeout=timeout, pmc_workers=pmc_workers,
                     download_workers=download_workers, counts=counts, results=results)
    finally:
        # rmdir only removes an empty cache; interrupted transfers must survive a restart.
        with suppress(OSError):
            staging.rmdir()
        _write_missing(sources, output, rows, fieldnames, inputs, results)
    return output, counts


def print_download_summary(missing_csv, counts):
    summary = ", ".join(f"{status}={count}" for status, count in sorted(counts.items())) or "no citations"
    print(f"{summary}\nMissing PDF CSV: {missing_csv}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--csv", required=True, type=Path, help="input CSV from pubmed_fetch")
    add_sources_argument(parser)
    parser.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT, help="HTTP timeout in seconds")
    parser.add_argument("--openalex-api-key", metavar="KEY",
                        help="OpenAlex API 密钥，优先于环境变量 OPENALEX_API_KEY")
    parser.add_argument("--openalex-direct", action=argparse.BooleanOptionalAction, default=True,
                        help="connect directly for OpenAlex metadata (default: enabled)")
    parser.add_argument("--pmc-workers", type=int, default=DEFAULT_PMC_WORKERS,
                        help=f"PMC lookup and download workers (default: {DEFAULT_PMC_WORKERS})")
    parser.add_argument("--download-workers", type=int, default=DEFAULT_DOWNLOAD_WORKERS,
                        help=f"OpenAlex PDF download workers (default: {DEFAULT_DOWNLOAD_WORKERS})")
    args = parser.parse_args(argv)
    try:
        missing_csv, counts = download_open_access(
            args.csv, sources_dir=args.sources_dir, timeout=args.timeout,
            openalex_api_key=args.openalex_api_key, openalex_direct=args.openalex_direct,
            pmc_workers=args.pmc_workers, download_workers=args.download_workers,
        )
    except (OSError, ValueError, csv.Error, sqlite3.Error) as error:
        parser.exit(1, f"Download failed: {error}\n")
    except KeyboardInterrupt:
        return 130
    print_download_summary(missing_csv, counts)
    return int(bool(counts["error"]))


if __name__ == "__main__":
    raise SystemExit(main())
