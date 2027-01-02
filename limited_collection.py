"""Ready-first dispatch and recovery for module 3 collection."""
import hashlib
import re
import sqlite3
import sys
import time
from concurrent.futures import CancelledError, ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from random import uniform
from threading import Condition, Event
from urllib.parse import urlsplit

import domain_limits as limits
from runtime_platform import IS_WINDOWS
from browser_pdf import ArticleMismatchError, PaidAccessError, VerificationTimeoutError
from institution_collect import RSNA_HOST, UnsupportedPublisherError
from oa_archive import archive_pdf, has_pdf, is_pdf, lookup, open_catalog


@contextmanager
def directory_lock(directory, name=".collection.lock"):
    with (Path(directory) / name).open("a+b") as file:
        try:
            if IS_WINDOWS:
                import msvcrt
                # Lock the first byte even when the lock file is empty.
                file.seek(0)
                msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (BlockingIOError, PermissionError):
            raise RuntimeError("该任务目录已有运行中的实例") from None
        yield


class Queue:
    def __init__(self, ledger, jobs, citations, exists):
        self.ledger = ledger
        self.policy = ledger.policy
        self.exists = exists
        self.changed = Condition()
        self.stopped = Event()
        self.pending = []
        self.rows = []
        self.active = 0
        self.idle_since = None
        seen = set()
        serials = set()
        self.hints = {}
        self.delays = {}
        self.settlements = {}
        self.unsupported_requeues = {}
        self.access = set()
        for job in jobs:
            row, serial, doi, resolver, _ = job
            key = doi.strip().casefold()
            if key in seen:
                continue
            if serial in serials:
                raise ValueError("不同论文不能共用清单序号")
            serials.add(serial)
            seen.add(key)
            citation = citations[row["item"]]
            for field in ("article_url", "pdf_url", "resolver"):
                try:
                    url = urlsplit(resolver if field == "resolver" else citation.get(field, ""))
                    host = limits.publisher(url.hostname, self.policy)
                except ValueError:
                    continue
                if (host and url.scheme == "https" and not url.username and not url.password
                        and url.path.strip("/") and (field != "pdf_url" or doi.lower() in url.path.lower())):
                    self.hints[serial] = host
                    break
            self.pending.append(job)
            self.rows.append(dict(serial=serial, predicted="", actual="", unexpected=0, attempts=0,
                                  status="deferred", institution="", next_at="", reason="尚未启动"))
        self.reports = {r["serial"]: r for r in self.rows}
        self.position = {r["serial"]: i for i, r in enumerate(self.rows)}

    def stop(self):
        self.stopped.set()
        with self.changed:
            self.changed.notify_all()

    def next(self):
        with self.changed:
            while self.pending and not self.stopped.is_set():
                now = self.ledger.clock()
                if not self.active and self.idle_since is None:
                    self.idle_since = time.monotonic()
                earliest = float("inf")
                blocked = {}
                waiting_for_reset = False
                # One routing snapshot per scan. Admission still runs in a fresh write transaction.
                with self.ledger.transaction() as (db, ts):
                    routes = dict(self.policy.journals)
                    learned = {}
                    for journal, site in db.execute("SELECT journal,site FROM journal_routes WHERE ts>?", (ts-30*86400,)):
                        learned.setdefault(journal, set()).add(self.policy.host(site))
                    for journal, sites in learned.items():
                        if len(sites) == 1:
                            routes.setdefault(journal, next(iter(sites)))
                for job in self.pending.copy():
                    row, serial, doi, _, access = job
                    record = self.reports[serial]
                    journal = row.get("nlm_id", "").strip().upper()
                    hint = self.hints.get(serial)
                    site = self.policy.journals.get(journal) or hint or routes.get(journal, limits.UNKNOWN)
                    if not record["attempts"]:
                        record["predicted"] = site
                    if self.exists(row):
                        record.update(status="existing", reason="", next_at="")
                        self.pending.remove(job)
                        continue
                    # Open articles and authenticated articles can have different budgets.
                    authenticated = access != "yes" or serial in self.access
                    settlement = self.settlements.get(serial, "")
                    key = (site, authenticated, settlement, journal if settlement else "")
                    result = self.delays.get(serial) or blocked.get(key)
                    if not result or result.until <= now:
                        result = self.ledger.claim(doi, journal, hint or "", authenticated=authenticated,
                                                   settlement_site=settlement)
                        if isinstance(result, limits.Wait) and result.reason != "同篇正在处理" and site != limits.UNKNOWN:
                            blocked[key] = result
                    if isinstance(result, limits.Wait):
                        record.update(reason=result.reason, next_at=limits.utc(result.until))
                        waiting_for_reset |= result.wait_for_reset
                        earliest = min(earliest, result.until)
                        if self.policy.order == "strict":
                            break
                        continue
                    self.pending.remove(job)
                    self.settlements.pop(serial, None)
                    self.active += 1
                    self.idle_since = None
                    for field in ("error_message", "current_domain", "last_action"):
                        record.pop(field, None)
                    record.update(reason="", next_at="", status="active")
                    return job, result
                if not self.pending:
                    return
                delay = max(0.05, earliest - self.ledger.clock())
                # Keep polling live reservations and known reset times even when all workers
                # are idle. An explicit zero idle budget still requests an immediate report.
                if not self.active and (not waiting_for_reset or self.policy.idle == 0):
                    if self.idle_since is None:
                        continue
                    budget = self.policy.idle - (time.monotonic()-self.idle_since)
                    if budget <= 0 or (earliest == float("inf") and all(
                            w.reason in {"指定账号未获该站授权", "无匹配的授权账号", "人工验证"}
                            for w in blocked.values())):
                        return
                    delay = min(budget, delay)
                self.changed.wait(min(2, delay))

    def done(self, job, task, status):
        with self.changed:
            self.active -= 1
            serial = job[1]
            record = self.reports[serial]
            if task.touched:
                record["actual"] = ",".join(dict.fromkeys(filter(None, [record["actual"], *task.touched])))
                record["unexpected"] += int(task.predicted != task.touched[0])
            record["status"] = status
            if task.bound:
                record["institution"] = task.school
            if task.waiting:
                record.update(reason=task.waiting.reason, next_at=limits.utc(task.waiting.until))
            if status == "deferred" and not self.stopped.is_set():
                if task.unsupported_browser:
                    retries = self.unsupported_requeues.get(serial, 0)
                    if retries >= 3:
                        print(f"序号 {serial} {task.waiting.reason}，已重排 3 次，本轮不再重试。", flush=True)
                        self.changed.notify_all()
                        return
                    self.unsupported_requeues[serial] = retries + 1
                    print(f"序号 {serial} {task.waiting.reason}，5 分钟后可重试（重排第 {retries + 1}/3 次）。",
                          flush=True)
                if task.site != limits.UNKNOWN:
                    self.hints[serial] = task.site
                if task.bound or task.paid:
                    self.access.add(serial)
                if task.waiting and task.waiting.reason == "等待在途下载结算":
                    self.settlements[serial] = task.site
                if task.waiting and task.waiting.until < float("inf"):
                    self.delays[serial] = task.waiting
                # Admission waits can recur across any number of quota windows.
                if not task.waiting or task.waiting.reason not in {
                        "指定账号未获该站授权", "无匹配的授权账号", "需核对跨站机构授权", "机构入口未确认"}:
                    self.pending.append(job)
                    self.pending.sort(key=lambda j: self.position[j[1]])
            self.changed.notify_all()


def report_failure(record, task, error):
    """Preserve the exception chain without writing login redirects or credentials."""
    messages = []
    seen = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        messages.append(f"{type(error).__name__}: {error}")
        error = error.__cause__ or (None if error.__suppress_context__ else error.__context__)
    message = " ← ".join(reversed(messages))
    message = re.sub(r"(?i)https?://(?:[^/\s]*@)?([^/?#\s]+)\S*", r"\1", message)
    message = re.sub(r"(?i)\b(password|token|cookie|authorization)\s*[:=]\s*[^\r\n]+", r"\1=[已隐藏]", message)
    host = task.current_domain
    if task.current_tab is not None:
        try:
            host = urlsplit(task.current_tab.url).hostname or host
        except Exception:
            # A closed or disconnected tab must not hide the original error.
            pass
    record.update(error_message=message, current_domain=host, last_action=task.last_action)
    print(f"序号 {record['serial']} 采集失败，当前域名 {host or '未知'}，最后操作 {task.last_action}，"
          f"{message}", file=sys.stderr, flush=True)


def collect(policy, jobs, citations, directory, sources, school, workers, port, intervals, counts, paid_items,
            test, browser_class, download, profile_limit):
    directory = Path(directory)
    spool = directory if test else directory / ".pending-pdf"
    if spool.is_symlink():
        raise ValueError("暂存目录不能为符号链接")
    spool.mkdir(mode=0o700, parents=True, exist_ok=True)

    def exists(row):
        if test:
            return False
        with open_catalog(sources) as db:
            return has_pdf(sources, lookup(db, row)[1])

    def path(job):
        name = job[1] if test else hashlib.sha256(job[2].casefold().encode()).hexdigest()
        return spool / f"{name}.pdf"

    def publish(job, pdf):
        row, serial, _, resolver, access = job
        if test:
            return "downloaded"
        result = archive_pdf(sources, row, directory.name, pdf=pdf, version="published", url=resolver,
                             serial_no=serial, open_access=access)
        pdf.unlink(missing_ok=True)
        return result["status"]

    with limits.Ledger(policy) as ledger:
        queue = Queue(ledger, jobs, citations, exists)
        # A valid staged file survives a catalog failure. Retry locally, without a new visit.
        in_use = ledger.staged_files_in_use()
        for job in queue.pending.copy():
            pdf = path(job)
            if pdf.is_symlink():
                raise ValueError("暂存 PDF 不能为符号链接")
            if not test and str(pdf.resolve()) not in in_use and is_pdf(pdf):
                status = publish(job, pdf)
                queue.pending.remove(job)
                queue.reports[job[1]].update(status=status, reason="")
        stop = queue.stopped

        def worker():
            lease = browser_class(port)
            try:
                first = True
                direct_count = 0
                session_uid = ""
                while not stop.is_set():
                    if not first and stop.wait(uniform(*intervals)):
                        return
                    selected = queue.next()
                    if not selected:
                        return
                    job, task = selected
                    row, serial, doi, resolver, access = job
                    record = queue.reports[serial]
                    task.serial = serial
                    pdf = path(job)
                    status = "cancelled"
                    failure = None
                    token = limits.CURRENT.set(task)
                    try:
                        if exists(row):
                            status = "existing"
                            continue
                        # For sites with journal overrides, wait for the actual page before binding.
                        late_login = policy.needs_landing(task.predicted)
                        if session_uid and task.authenticated and not late_login and task.uid != session_uid:
                            lease.close()
                        if lease.browser is None:
                            task.last_action = "启动 Chrome"
                            lease.open()
                            session_uid = ""
                            direct_count = 0
                        if stop.is_set() or exists(row):
                            status = "cancelled" if stop.is_set() else "existing"
                            continue
                        task.last_action = "检查采集配额"
                        task.start(pdf)
                        first = False
                        record["attempts"] += 1
                        task.school = school.key
                        # Open articles can reuse Chrome without reserving an institutional download.
                        task.session_uid = session_uid
                        article_school = task.login(school) if session_uid and task.authenticated and not late_login else school
                        print(f"序号 {serial} 开始采集，预判站点 {task.predicted}", flush=True)
                        task.last_action = "打开论文页"
                        pdf, direct = download(lease.browser, doi, resolver, pdf, stopped=stop,
                                               webvpn_session=lease.webvpn_session, school=article_school)
                        task.last_action = "校验 PDF"
                        if not is_pdf(pdf):
                            raise ValueError("PDF 校验失败")
                        task.finish("downloaded")
                        task.last_action = "归档 PDF"
                        status = publish(job, pdf)
                        if direct and status == "downloaded":
                            direct_count += 1
                            if direct_count >= profile_limit:
                                lease.close()
                    except limits.Deferred:
                        status = "deferred"
                    except ArticleMismatchError as error:
                        failure = error
                        status = "deferred" if record["attempts"] == 1 else "failed"
                        record["reason"] = type(error).__name__
                    except VerificationTimeoutError as error:
                        status = "deferred"
                        task.defer_verification("人工验证超时")
                        print(f"序号 {serial} {error}，该篇保留在队列，5 分钟后可重试。", flush=True)
                    except PaidAccessError as error:
                        paid_items.add(row["item"])
                        status = "paid"
                        if task.site == RSNA_HOST:
                            record["reason"] = "RSNA 需要订阅，跳过"
                        elif task.public_only():
                            record["reason"] = str(error)
                            print(f"序号 {serial} {error}", flush=True)
                    except UnsupportedPublisherError:
                        status = "skipped"
                    except CancelledError:
                        return
                    except (OSError, RuntimeError, ValueError, sqlite3.Error) as error:
                        status = "failed"
                        record["reason"] = "归档失败" if task.finished else type(error).__name__
                        failure = error
                    finally:
                        if failure is not None and status == "failed":
                            report_failure(record, task, failure)
                        limits.CURRENT.reset(token)
                        task.finish(status)
                        # A task outcome alone says nothing about the health of Chrome.
                        states = getattr(lease.browser, "states", None)
                        if task.switch_account or (task.bound and not task.bound_uid) or (states is not None and not states.is_alive):
                            lease.close()
                        if lease.browser is None:
                            session_uid = ""
                        elif task.bound:
                            session_uid = task.bound_uid
                        queue.done(job, task, status)
            except BaseException:
                queue.stop()
                raise
            finally:
                lease.close()

        try:
            with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="limited") as pool:
                futures = [pool.submit(worker) for _ in range(min(workers, len(jobs)))]
                try:
                    for future in futures:
                        future.result()
                except BaseException:
                    queue.stop()
                    raise
        finally:
            for row in queue.rows:
                if row["status"] == "active":
                    row["status"] = "cancelled"
                counts[row["status"]] += 1
                if row["reason"] == "人工验证超时":
                    counts["verification"] += 1
            summary = ledger.report(directory, queue.rows, counts)
            if counts["deferred"]:
                print(f"配额延期 {counts['deferred']} 篇，下次检查 {summary['next_at'] or '需复核'}", flush=True)
    if not test and not any(spool.iterdir()):
        spool.rmdir()
