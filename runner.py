"""Run the paper pipeline from a PubMed query, a CSV input, or a saved run."""

import argparse
import csv
import hashlib
import json
import os
import shutil
import sqlite3
import sys
import tempfile
from contextlib import ExitStack
from math import isfinite
from pathlib import Path

import domain_limits
import limited_collection
import oa_collect
import oa_download
import pubmed_fetch
from runtime_platform import resume_command
from fudan_login import INSTITUTIONS, institution_key, validate_accounts
from oa_archive import has_pdf, load_citations, lookup, open_catalog, write_citation_csv
from run_paths import add_sources_argument, csv_destination, new_run_dir, sources_path


def _digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _checkpoint(run_dir, state):
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=run_dir, delete=False) as file:
            temporary = Path(file.name)
            json.dump(state, file, ensure_ascii=False, indent=2)
            file.flush()
            os.fsync(file.fileno())
        temporary.replace(run_dir / "run.json")
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _resume(run_dir, args, workspace):
    if not run_dir.is_dir():
        raise ValueError(f"任务目录不存在：{run_dir}")
    manifest = run_dir / "run.json"
    if not manifest.exists():
        # Older runs have an atomically exported citation CSV but no stage information.
        citations = run_dir / pubmed_fetch.DEFAULT_OUTPUT
        if not citations.is_file():
            raise ValueError("任务目录缺少 run.json 和完整题录，无法恢复。")
        with citations.open(encoding="utf-8-sig", newline="") as file:
            if not {"serial_no", "title", "pmid"}.issubset(next(csv.reader(file), [])):
                raise ValueError(f"原任务题录格式不完整：{citations}")
        return {"output": str(citations), "csv_sha256": _digest(citations),
                "sources_dir": str(sources_path(workspace, args.sources_dir))}
    state = json.loads(manifest.read_text(encoding="utf-8"))
    if not isinstance(state, dict) or not all(isinstance(state.get(k), str) for k in ("output", "sources_dir")):
        raise ValueError("任务记录无效，请检查 run.json。")
    if not Path(state["output"]).is_absolute() or not Path(state["sources_dir"]).is_absolute():
        raise ValueError("任务记录中的题录和归档路径须为绝对路径。")
    if (args.sources_dir is not None
            and sources_path(workspace, args.sources_dir).resolve() != Path(state["sources_dir"]).resolve()):
        raise ValueError("恢复时须使用原任务的归档目录，请省略 --sources-dir。")
    return state


def _import_csv(source, destination, start_module):
    """Keep a task-local copy, including stable serial numbers for Chrome and resume."""
    with source.open(encoding="utf-8-sig", newline="") as file:
        reader = csv.reader(file, strict=True)
        fields = next(reader, [])
        if "title" not in fields:
            raise ValueError("输入 CSV 必须包含 title 列。")
        if "serial_no" in fields:
            shutil.copyfile(source, destination)
        elif start_module == 3:
            raise ValueError("模块 3 输入清单必须包含 serial_no 列。")
        else:
            records = (row for row in reader if row)
            write_citation_csv(destination, ["serial_no", *fields],
                               ([i, *values] for i, values in enumerate(records, 1)))


def _reuse_report(state, citations, report, sources):
    # The CSV alone can be partial: stage 2 also writes it from its finally block.
    if not state.get("report_sha256") or not report.is_file() or _digest(report) != state["report_sha256"]:
        return False
    if not sources.is_dir():
        return False
    with report.open(encoding="utf-8-sig", newline="") as file:
        pending = {row["serial_no"] for row in csv.DictReader(file)}
    rows, fields, original = load_citations(citations, allow_unidentified=True)
    serial_column = fields.index("serial_no")
    serials = {i: values[serial_column] for i, (_, values) in enumerate(original, 1)}
    with open_catalog(sources) as connection:
        return all(serials[row["item"]] in pending or has_pdf(sources, lookup(connection, row)[1])
                   for row in rows)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    task = parser.add_mutually_exclusive_group(required=True)
    task.add_argument("--resume", type=Path, metavar="RUN_DIR", help="从指定的已有任务目录继续下载")
    task.add_argument("--query", help="PubMed advanced-search expression")
    task.add_argument("--csv", type=Path, help="从 CSV 开始，默认从模块 2 运行到模块 3")
    parser.add_argument("--start-module", type=int, choices=(2, 3), help="CSV 交给哪个模块开始处理，须与 --csv 一起使用")
    add_sources_argument(parser)
    parser.add_argument("--limit", type=int, help="maximum number of PubMed records to fetch")
    parser.add_argument("--output", type=Path, help="full citation CSV (default: pubmed_results.csv in the run directory)")
    parser.add_argument("--email", help="NCBI contact email (defaults to NCBI_EMAIL)")
    parser.add_argument("--fetch-batch-size", type=int, default=pubmed_fetch.DEFAULT_BATCH_SIZE,
                        help=f"records per EFetch request (default: {pubmed_fetch.DEFAULT_BATCH_SIZE})")
    parser.add_argument("--timeout", type=int, default=oa_download.DEFAULT_TIMEOUT,
                        help=f"HTTP timeout for open-access downloads (default: {oa_download.DEFAULT_TIMEOUT})")
    parser.add_argument("--openalex-api-key", metavar="KEY",
                        help="OpenAlex API 密钥，优先于环境变量 OPENALEX_API_KEY")
    parser.add_argument("--openalex-direct", action=argparse.BooleanOptionalAction, default=True,
                        help="connect directly for OpenAlex metadata (default: enabled)")
    parser.add_argument("--pmc-workers", type=int, default=oa_download.DEFAULT_PMC_WORKERS,
                        help=f"PMC lookup and download workers (default: {oa_download.DEFAULT_PMC_WORKERS})")
    parser.add_argument("--download-workers", type=int, default=oa_download.DEFAULT_DOWNLOAD_WORKERS,
                        help=f"OpenAlex PDF download workers (default: {oa_download.DEFAULT_DOWNLOAD_WORKERS})")
    parser.add_argument("--collect", action="store_true",
                        help="run stage 3 in Chrome, including institutional access when needed")
    parser.add_argument("--institution", nargs="?", const="fudan", type=institution_key, choices=INSTITUTIONS,
                        help="run stage 3 with Fudan University (default) or Shenzhen University (szu)")
    parser.add_argument("--collect-port", type=int, default=oa_collect.DEFAULT_PORT,
                        help=f"preferred Chrome debugging port for stage 3 (default: {oa_collect.DEFAULT_PORT})")
    interval_min, interval_max = oa_collect.DEFAULT_INTERVAL_RANGE
    parser.add_argument("--collect-interval", type=float,
                        help=("fixed seconds between consecutive tasks on one stage 3 Chrome browser "
                              f"(default: random {interval_min:g}–{interval_max:g} seconds)"))
    parser.add_argument("--page-timeout", type=int, default=oa_collect.PAGE_TIMEOUT,
                        help=f"stage 3 article and institutional access timeout in seconds (default: {oa_collect.PAGE_TIMEOUT})")
    parser.add_argument("--collect-workers", type=int, default=oa_collect.DEFAULT_WORKERS,
                        help=f"stage 3 concurrent Chrome workers (default: {oa_collect.DEFAULT_WORKERS})")
    domain_limits.options(parser)
    args = parser.parse_args(argv)
    if args.start_module is not None and args.csv is None:
        parser.error("--start-module 须与 --csv 一起使用。")
    if args.query is None and (args.output is not None or args.limit is not None):
        parser.error("--output 和 --limit 仅用于 --query 新检索。")

    if args.page_timeout < 1:
        parser.error("--page-timeout must be positive.")
    if min(args.timeout, args.pmc_workers, args.download_workers) < 1:
        parser.error("--timeout, --pmc-workers and --download-workers must be positive.")
    deferred = False
    locks = ExitStack()
    stage = "Run setup"
    run_dir = None
    try:
        workspace = oa_download.WORKSPACE
        if args.resume is not None:
            run_dir = args.resume.expanduser().resolve()
            if run_dir.is_dir():
                locks.enter_context(limited_collection.directory_lock(run_dir, ".runner.lock"))
            state = _resume(run_dir, args, workspace)
        else:
            if args.csv is not None and not args.csv.expanduser().is_file():
                raise FileNotFoundError(f"未找到输入清单：{args.csv}")
            run_dir = new_run_dir(workspace)
            locks.enter_context(limited_collection.directory_lock(run_dir, ".runner.lock"))
            start_module = (args.start_module or 2) if args.csv is not None else 1
            filename = oa_download.MISSING_CSV_NAME if start_module == 3 else pubmed_fetch.DEFAULT_OUTPUT
            output = args.output if args.output is not None else run_dir / filename
            state = {"start_module": start_module, "output": str(output.absolute()),
                     "sources_dir": str(sources_path(workspace, args.sources_dir))}
            if start_module == 1:
                state.update(query=args.query, limit=args.limit)
        start_module = state.get("start_module", 1)
        if start_module not in (1, 2, 3):
            raise ValueError("任务记录中的起始模块无效。")
        institution = args.institution or state.get("institution")
        if not institution and (args.collect or args.domain_limits or args.account or start_module > 1):
            institution = "fudan"
        run_collection = institution is not None
        policy = domain_limits.load_policy(args, state) if run_collection else None
        sources = sources_path(workspace, state["sources_dir"])
        output = csv_destination(workspace, state["output"], sources_dir=sources)
        missing_csv = run_dir / oa_download.MISSING_CSV_NAME
        reserved = {(run_dir / oa_collect.REMAINING_CSV_NAME).resolve(), (run_dir / "run.json").resolve()}
        if policy:
            reserved.update((run_dir / name).resolve() for name in (
                "domain_report.csv", "article_report.csv", "collection_summary.json"))
        if start_module != 3:
            reserved.add(missing_csv.resolve())
        if output.resolve() in reserved:
            raise ValueError("输入清单不能覆盖任务记录或下载报告。")
        if run_collection and not 1 <= args.collect_port <= 65535:
            parser.error("--collect-port must be between 1 and 65535.")
        if (run_collection and args.collect_interval is not None
                and (not isfinite(args.collect_interval) or args.collect_interval < 0)):
            parser.error("--collect-interval must be a finite, non-negative number.")
        if run_collection and args.collect_workers < 1:
            parser.error("--collect-workers must be positive.")
        if institution is not None and institution not in INSTITUTIONS:
            raise ValueError("任务记录中的机构无效。")
        state["institution"] = institution
        if policy:
            validate_accounts(policy)
        print(f"Run directory: {run_dir}", flush=True)
        stage = "CSV import" if start_module > 1 else "PubMed export"
        if args.csv is not None:
            _import_csv(args.csv.expanduser(), output, start_module)
            state["csv_sha256"] = _digest(output)
            print(f"模块 {start_module} 输入清单已保存到 {output}", flush=True)
        elif "csv_sha256" in state:
            if not output.is_file() or _digest(output) != state["csv_sha256"]:
                raise ValueError(f"原任务题录丢失或已更改，无法按原序号恢复：{output}")
            print(f"继续使用原任务题录 {output}", flush=True)
        else:
            if not state.get("query"):
                raise ValueError("缺少原检索式，无法恢复检索。")
            _checkpoint(run_dir, state)
            print("Searching PubMed", flush=True)
            result = pubmed_fetch.fetch_pubmed(
                state["query"], limit=state.get("limit"), batch_size=args.fetch_batch_size, email=args.email,
            )
            pubmed_fetch.write_csv(result, output)
            state["csv_sha256"] = _digest(output)
            print(f"Matched {result['matched_count']:,}, wrote {result['fetched_count']:,} records to {output}",
                  flush=True)
        _checkpoint(run_dir, state)

        failed = False
        if start_module == 3:
            missing_csv = output
        elif _reuse_report(state, output, missing_csv, sources):
            print(f"模块 2 已完成，沿用缺件清单 {missing_csv}", flush=True)
        else:
            stage = "Open-access download"
            if state.pop("report_sha256", None) is not None:
                _checkpoint(run_dir, state)
            missing_csv, counts = oa_download.download_open_access(
                output, output=missing_csv, sources_dir=sources,
                timeout=args.timeout, openalex_api_key=args.openalex_api_key,
                openalex_direct=args.openalex_direct,
                pmc_workers=args.pmc_workers, download_workers=args.download_workers,
            )
            oa_download.print_download_summary(missing_csv, counts)
            failed = bool(counts.get("error"))
            if not failed:
                state["report_sha256"] = _digest(missing_csv)
                _checkpoint(run_dir, state)
        if run_collection:
            stage = "Chrome collection"
            _, collection_counts = oa_collect.collect_remaining(
                missing_csv, output=run_dir / oa_collect.REMAINING_CSV_NAME, sources_dir=sources,
                debug_port=args.collect_port, interval=args.collect_interval,
                workers=args.collect_workers, institution=institution, policy=policy, page_timeout=args.page_timeout,
            )
            failed = failed or bool(collection_counts.get("failed"))
            deferred = bool(collection_counts.get("deferred"))
            summary = run_dir / "collection_summary.json"
            if summary.is_file():
                state["collection"] = json.loads(summary.read_text(encoding="utf-8"))
                _checkpoint(run_dir, state)
    except (RuntimeError, OSError, ValueError, csv.Error, sqlite3.Error) as error:
        print(f"{stage} failed: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print(f"{stage} interrupted.", file=sys.stderr)
        return 130
    except ModuleNotFoundError as error:
        if error.name != "DrissionPage":
            raise
        print(f'请先运行 "{sys.executable}" -m pip install -r requirements.txt 安装依赖。', file=sys.stderr)
        return 1
    finally:
        locks.close()
        if run_dir is not None and (run_dir / "run.json").is_file():
            print(f"继续此任务：{resume_command(run_dir)}", flush=True)

    return 1 if failed else 2 if deferred else 0


if __name__ == "__main__":
    raise SystemExit(main())
