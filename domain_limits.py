"""Module 3 admission control. All scheduling decisions use the same local ledger."""
import csv
import hashlib
import json
import math
import os
import re
import sqlite3
import time
import uuid
from contextlib import closing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from threading import Event, Lock, Thread
from urllib.parse import urlsplit

from fudan_login import INSTITUTIONS

CURRENT = ContextVar("collection_attempt", default=None)
WEEK = 7 * 86400
DEFAULT_POLICY = Path(__file__).resolve().parent / "config" / "domain_limits.json"
UNKNOWN = "unknown"
NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}")
IGNORED = {"doi.org", "dx.doi.org", "linkinghub.elsevier.com", "auth.elsevier.com",
           "id.elsevier.com", "login.wolterskluwer.com", "wayfinder.openathens.net",
           "webvpn.fudan.edu.cn", "id.fudan.edu.cn", "idp.szu.edu.cn", "authserver.szu.edu.cn",
           "idp.fudan.edu.cn", "authserver-443.webvpn.szu.edu.cn"}


def host_name(value):
    host = value.lower().removesuffix(".") if isinstance(value, str) else ""
    if (host in IGNORED or "." not in host or len(host) > 253 or
            any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", part) for part in host.split("."))):
        raise ValueError(f"无效的出版商主机名 {value!r}")
    return host


def unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"重复的配置键 {key}")
        result[key] = value
    return result


def check(obj, fields):
    if not isinstance(obj, dict) or obj.keys() - set(fields.split()):
        raise ValueError(f"配置对象只允许以下字段 {fields}")


def number(n, minimum=1, maximum=2**31-1):
    if type(n) is not int or not minimum <= n <= maximum:
        raise ValueError(f"配额参数须为 {minimum} 至 {maximum} 的整数")
    return n


def validate_rule(rule, extra=""):
    check(rule, "max_active min_gap_seconds windows " + extra)
    number(rule.get("max_active", 1))
    number(rule.get("min_gap_seconds", 0), 0, WEEK)
    windows = rule.get("windows", [])
    if not isinstance(windows, list):
        raise ValueError("windows 必须是数组")
    seen = set()
    for window in windows:
        check(window, "seconds max mode offset_seconds")
        seconds = number(window.get("seconds"), 1, WEEK)
        number(window.get("max"))
        mode = window.get("mode", "rolling")
        if mode not in ("rolling", "fixed") or (mode, seconds) in seen:
            raise ValueError("窗口重复或模式无效")
        if "offset_seconds" in window:
            if mode != "fixed":
                raise ValueError("只有固定窗口允许指定起点")
            number(window["offset_seconds"], 0, seconds - 1)
        seen.add((mode, seconds))


class Policy:
    def __init__(self, path, account=None, institution=None):
        self.path = Path(path).expanduser().resolve()
        raw = self.path.read_bytes()
        self.digest = hashlib.sha256(raw).hexdigest()
        cfg = json.loads(raw, object_pairs_hook=unique_keys)
        check(cfg, "version order max_idle_seconds unknown default global groups sites accounts journals institutions cooldown_seconds")
        if number(cfg.get("version")) != 1:
            raise ValueError("仅支持 version 1")
        self.order = cfg.get("order", "ready_first")
        self.idle = number(cfg.get("max_idle_seconds", 300), 0)
        self.cooldown = number(cfg.get("cooldown_seconds", 1800))
        unknown = cfg.get("unknown", {})
        validate_rule(unknown, "mode")
        self.strict = unknown.get("mode", "serial") == "strict"
        if (self.order not in ("ready_first", "strict") or unknown.get("mode", "serial") not in
                ("serial", "strict") or unknown.get("max_active", 1) != 1):
            raise ValueError("调度顺序或未知域名策略无效")
        self.global_rule = cfg.get("global", {"max_active": 2, "min_gap_seconds": 5})
        self.unknown = {"max_active": 1, "min_gap_seconds": 60, **unknown}
        self.default = {"max_active": 1, "min_gap_seconds": 180, "windows": [{"seconds": 3600, "max": 20}]}
        validate_rule(cfg.get("default", {}))
        self.default.update(cfg.get("default", {}))
        validate_rule(self.global_rule)
        for k in ("groups", "sites", "accounts", "journals", "institutions"):
            if not isinstance(cfg.get(k, {}), dict):
                raise ValueError(f"{k} 须为对象")
        self.groups = cfg.get("groups", {})
        self.schools = cfg.get("institutions", {})
        for name, rule in self.groups.items():
            if not NAME.fullmatch(name):
                raise ValueError("配额组名称无效")
            validate_rule(rule)
        for name, rule in self.schools.items():
            if name not in INSTITUTIONS:
                raise ValueError("未知机构")
            validate_rule(rule)
        self.accounts = cfg.get("accounts", {})
        self.ids = {}
        for alias, info in self.accounts.items():
            check(info, "id institution")
            uid = info.get("id")
            if (not NAME.fullmatch(alias) or not isinstance(uid, str) or not NAME.fullmatch(uid)
                    or uid in self.ids or info.get("institution") not in INSTITUTIONS):
                raise ValueError("账号 ID 或机构无效，禁止重复登记")
            self.ids[uid] = info["institution"]
        if institution and institution not in INSTITUTIONS:
            raise ValueError("指定的机构不存在")
        if account and account not in self.accounts:
            raise ValueError("--account 须为已配置的账号别名")
        self.account, self.institution = account, institution
        if account and institution and self.accounts[account]["institution"] != institution:
            raise ValueError("指定账号与机构不一致")
        self.sites, self.aliases = {}, {}
        for name, rule in cfg.get("sites", {}).items():
            site = host_name(name)
            validate_rule(rule, "aliases group account_order per_account")
            if "group" in rule and (not isinstance(rule["group"], str) or rule["group"] not in self.groups):
                raise ValueError("未知配额组")
            aliases = rule.get("aliases", [])
            if not isinstance(aliases, list):
                raise ValueError("aliases 须为数组")
            for alias in [site, *aliases]:
                host = host_name(alias)
                if host in self.aliases:
                    raise ValueError(f"重复域名 {host}")
                self.aliases[host] = site
            if "account_order" in rule or "per_account" in rule:
                order = rule.get("account_order")
                if (not isinstance(order, list) or not order or
                        any(not isinstance(a, str) or a not in self.accounts for a in order)
                        or len(set(order)) != len(order)):
                    raise ValueError("账号顺序无效")
                quota = rule.get("per_account", {})
                check(quota, "count windows")
                if quota.get("count") != "successful_pdf" or not quota.get("windows"):
                    raise ValueError("账号限额须为 successful_pdf 并提供有效窗口")
                validate_rule({"windows": quota["windows"]})
            self.sites[site] = {**self.default, **rule}
        self.journals = {}
        for key, target in cfg.get("journals", {}).items():
            if not re.fullmatch("[A-Za-z0-9]{1,32}", key) or key.upper() in self.journals:
                raise ValueError("期刊 NLM ID 无效或重复")
            self.journals[key.upper()] = self.host(host_name(target))

    def host(self, host):
        host = (host or "").lower().removesuffix(".")
        return self.aliases.get(host, host)

    def scopes(self, site):
        if site == UNKNOWN:
            return {"unknown": self.unknown}
        rule = self.sites.get(site, self.default)
        result = {"site:" + site: rule}
        if group := rule.get("group"):
            result["group:" + group] = self.groups[group]
        return result

    def roster(self, site):
        return [a for a in self.sites.get(site, {}).get("account_order", [])
                if (not self.account or self.account == a)
                and (not self.institution or self.institution == self.accounts[a]["institution"])]

    def manifest(self):
        return {"path": str(self.path), "sha256": self.digest, "account": self.account,
                "institution": self.institution, "account_ids": self.ids}


def options(parser):
    parser.add_argument("--domain-limits", type=Path, help="模块 3 域名和账号配额 JSON，默认 config/domain_limits.json")
    parser.add_argument("--account", help="只使用策略中指定的授权账号别名")
    parser.add_argument("--accept-limit-changes", action="store_true", help="确认恢复时使用修改后的策略，保留历史用量")


def load_policy(args, state):
    prior = state.get("domain_limits", {})
    path = args.domain_limits or prior.get("path") or DEFAULT_POLICY
    policy = Policy(path, args.account or prior.get("account"), args.institution or prior.get("institution"))
    if prior and prior != policy.manifest() and not args.accept_limit_changes:
        raise ValueError("配额策略或身份选择已更改，核对后请加 --accept-limit-changes，历史用量将保留。")
    state["domain_limits"] = policy.manifest()
    return policy


def boundary(window, now):
    seconds = window["seconds"]
    if window.get("mode") == "fixed":
        offset = window.get("offset_seconds", 0)
        start = (now - offset) // seconds * seconds + offset
        return start, start + seconds
    return now - seconds, None


def usage(times, window, now):
    start, reset = boundary(window, now)
    count = sum(t >= start if reset else t > start for t in times)
    limit = window["max"]
    return count, (reset or times[limit - 1] + window["seconds"]) if count >= limit else now


def retry_after(value, now):
    if value and str(value).strip().isdigit():
        return now + int(value)
    try:
        date = parsedate_to_datetime(str(value))
        return (date if date.tzinfo else date.replace(tzinfo=timezone.utc)).timestamp()
    except (ValueError, TypeError, OverflowError):
        return 0


@dataclass
class Wait:
    until: float
    reason: str


class Deferred(Exception):
    """Stop this navigation before clicking or authenticating."""


SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions(owner TEXT PRIMARY KEY, expires REAL);
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS leases(
    token TEXT PRIMARY KEY, item TEXT UNIQUE, owner TEXT, expires REAL,
    site TEXT, account TEXT, school TEXT, file TEXT, started REAL);
CREATE TABLE IF NOT EXISTS slots(token TEXT, scope TEXT, PRIMARY KEY(token,scope));
CREATE INDEX IF NOT EXISTS active_slots ON slots(scope);
CREATE TABLE IF NOT EXISTS attempts(token TEXT, scope TEXT, ts REAL, PRIMARY KEY(token,scope));
CREATE INDEX IF NOT EXISTS frequency ON attempts(scope,ts);
CREATE TABLE IF NOT EXISTS successes(site TEXT, account TEXT, item TEXT, ts REAL,
    PRIMARY KEY(site,account,item));
CREATE INDEX IF NOT EXISTS volumes ON successes(site,account,ts);
CREATE TABLE IF NOT EXISTS journal_routes(journal TEXT, site TEXT, ts REAL, PRIMARY KEY(journal,site));
CREATE TABLE IF NOT EXISTS pauses(scope TEXT PRIMARY KEY, reason TEXT, until REAL);
CREATE TABLE IF NOT EXISTS cursors(site TEXT PRIMARY KEY, account TEXT, reset REAL);
CREATE TABLE IF NOT EXISTS identities(account TEXT PRIMARY KEY, school TEXT);
CREATE TABLE IF NOT EXISTS attempts_log(token TEXT PRIMARY KEY, item TEXT, predicted TEXT, actual TEXT,
    ts REAL, outcome TEXT);
"""


class Ledger:
    """Each lease owns one DOI, concurrency slots and at most one success reservation.

    Only start()/observe() record access. Only verified institutional PDFs settle
    volume. Each method runs a short independent transaction, never browser I/O.
    """
    def __init__(self, policy, path=None, clock=time.time):
        self.policy, self.clock = policy, clock
        root = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
        self.path = path or root / "article-projects/module3-limits.sqlite3"
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.path.is_symlink():
            raise ValueError("配额数据库不能为符号链接")
        if not self.path.exists():
            self.path.touch(mode=0o600, exist_ok=True)
        self.owner = uuid.uuid4().hex
        self.stop = Event()
        self.error = None
        with closing(sqlite3.connect(self.path, timeout=15)) as db:
            db.executescript(SCHEMA)
        with self.transaction() as (db, now):
            for uid, school in policy.ids.items():
                db.execute("INSERT OR IGNORE INTO identities VALUES(?,?)", (uid, school))
                if db.execute("SELECT school FROM identities WHERE account=?", (uid,)).fetchone()[0] != school:
                    raise ValueError("账号内部 ID 已绑定其他机构")
            for table in ("attempts", "successes", "attempts_log"):
                db.execute(f"DELETE FROM {table} WHERE ts<=?", (now - WEEK,))
            db.execute("DELETE FROM journal_routes WHERE ts<=?", (now - 30*86400,))
            db.execute("DELETE FROM pauses WHERE until<=?", (now-WEEK,))
            self._reap(db, now)

    @contextmanager
    def transaction(self):
        if self.error:
            raise RuntimeError("配额心跳失败，停止派发") from self.error
        db = sqlite3.connect(self.path, timeout=15, isolation_level=None)
        try:
            db.execute("BEGIN IMMEDIATE")
            now = self.clock()
            settings = dict(db.execute("SELECT key,value FROM settings"))
            if now < float(settings.get("clock", 0)) - 2:
                raise RuntimeError("系统时钟回退，停止派发")
            now = max(now, float(settings.get("clock", 0)))
            if settings.get("policy") != self.policy.digest and db.execute(
                    "SELECT 1 FROM leases WHERE expires>? UNION ALL SELECT 1 FROM sessions WHERE expires>?",
                    (now, now)).fetchone():
                raise RuntimeError("同机仍有其他策略的活动任务")
            db.executemany("INSERT OR REPLACE INTO settings VALUES(?,?)",
                           [("clock", str(now)), ("policy", self.policy.digest)])
            yield db, now
            db.commit()
        finally:
            db.close()

    def __enter__(self):
        with self.transaction() as (db, now):
            db.execute("DELETE FROM sessions WHERE expires<=?", (now,))
            db.execute("INSERT INTO sessions VALUES(?,?)", (self.owner, now+90))

        def renew():
            while not self.stop.wait(15):
                try:
                    with self.transaction() as (db, now):
                        db.execute("UPDATE sessions SET expires=? WHERE owner=?", (now+90, self.owner))
                        db.execute("UPDATE leases SET expires=? WHERE owner=? AND expires>?",
                                   (now+90, self.owner, now))
                except Exception as error:
                    self.error = error
                    return
        self.thread = Thread(target=renew, daemon=True)
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.stop.set()
        self.thread.join()
        if not self.error:
            with self.transaction() as (db, now):
                db.execute("DELETE FROM sessions WHERE owner=?", (self.owner,))
        elif not exc[0]:
            raise RuntimeError("配额心跳失败，任务已暂停") from self.error

    def staged_files_in_use(self):
        with self.transaction() as (db, now):
            self._reap(db, now)
            return {file for file, in db.execute("SELECT file FROM leases WHERE file IS NOT NULL")}

    def _reap(self, db, now):
        for token, site, account, item, file, school in db.execute(
                "SELECT token,site,account,item,file,school FROM leases WHERE expires<=?", (now,)).fetchall():
            if account and school and file and Path(file).exists():
                # A crash after the atomic file move can precede settlement.
                from oa_archive import is_pdf
                if is_pdf(Path(file)):
                    self._settle(db, site, account, item, min(now, Path(file).stat().st_mtime))
            db.execute("UPDATE attempts_log SET outcome='expired' WHERE token=?", (token,))
            self._release(db, token)

    @staticmethod
    def _release(db, token):
        db.execute("DELETE FROM slots WHERE token=?", (token,))
        db.execute("DELETE FROM leases WHERE token=?", (token,))

    def wait(self, db, scope, rule, now, token=""):
        pause = db.execute("SELECT until,reason FROM pauses WHERE scope=? AND until>?", (scope, now)).fetchone()
        result = Wait(*pause) if pause else Wait(now, "")
        active = db.execute("SELECT count(*) FROM slots WHERE scope=? AND token!=?", (scope, token)).fetchone()[0]
        if scope.startswith("site:") and db.execute(
                "SELECT 1 FROM slots WHERE scope=? AND token!=?", ("verify:"+scope[5:], token)).fetchone():
            return Wait(float("inf"), "人工验证")
        if active >= rule.get("max_active", 1):
            return Wait(float("inf"), "并发占满")
        horizon = max([rule.get("min_gap_seconds", 0), *(w["seconds"] for w in rule.get("windows", []))])
        times = [r[0] for r in db.execute(
            "SELECT ts FROM attempts WHERE scope=? AND ts>? AND token!=? ORDER BY ts DESC",
            (scope, now-horizon, token))]
        if times and times[0]+rule.get("min_gap_seconds", 0) > result.until:
            result = Wait(times[0]+rule["min_gap_seconds"], "最小间隔")
        for window in rule.get("windows", []):
            _, ready = usage(times, window, now)
            if ready > result.until:
                result = Wait(ready, "访问窗口")
        return result

    def volumes(self, db, site, uid, now, token=""):
        times = [r[0] for r in db.execute(
            "SELECT ts FROM successes WHERE site=? AND account=? AND ts>? ORDER BY ts DESC",
            (site, uid, now-WEEK))]
        held = db.execute("SELECT count(*) FROM leases WHERE site=? AND account=? AND token!=?",
                          (site, uid, token)).fetchone()[0]
        for window in self.policy.sites[site]["per_account"]["windows"]:
            used, ready = usage(times, window, now)
            yield window, used, held, ready

    def choose(self, db, site, item, now, token="", *, pinned=None):
        rule = self.policy.sites.get(site, {})
        if not rule.get("account_order"):
            if self.policy.account:
                return "", Wait(float("inf"), "指定账号未获该站授权")
            return "", Wait(now, "")
        names = self.policy.roster(site)
        last = db.execute("SELECT account,reset FROM cursors WHERE site=?", (site,)).fetchone()
        if pinned is not None:
            names = [n for n in names if self.policy.accounts[n]["id"] == pinned]
        elif last and last[1] > now:
            names = sorted(names, key=lambda name: self.policy.accounts[name]["id"] != last[0])
        earliest = Wait(float("inf"), "无匹配的授权账号")
        for name in names:
            info = self.policy.accounts[name]
            uid = info["id"]
            volumes = list(self.volumes(db, site, uid, now, token))
            ready = max(v[3] for v in volumes)
            if ready > now:
                if ready < earliest.until:
                    earliest = Wait(ready, "成功下载配额已满")
                continue
            if any(used + held >= w["max"] for w, used, held, _ in volumes):
                return "", Wait(float("inf"), "等待在途下载结算")
            scope = "school:" + info["institution"]
            wait = self.wait(db, scope, self.policy.schools.get(info["institution"], {"max_active": 1}), now, token)
            return uid, wait
        # All accounts have settled their full window. Start at the head on reset.
        if names and not pinned and not self.policy.account and not self.policy.institution:
            db.execute("DELETE FROM cursors WHERE site=?", (site,))
        return "", earliest

    def predict(self, db, journal, now):
        if journal in self.policy.journals:
            return self.policy.journals[journal]
        sites = db.execute("SELECT site FROM journal_routes WHERE journal=? AND ts>?",
                           (journal, now-30*86400)).fetchall()
        candidates = {self.policy.host(site) for site, in sites}
        return candidates.pop() if len(candidates) == 1 else UNKNOWN

    def claim(self, doi, journal="", hint="", *, authenticated=True):
        """Reserve all slots, including the final account place, or change no article state."""
        doi = re.sub(r"^(?:doi:\s*|https?://(?:dx\.)?doi\.org/)", "", doi.strip().casefold())
        item = hashlib.sha256(doi.encode()).hexdigest()
        token = uuid.uuid4().hex
        with self.transaction() as (db, now):
            self._reap(db, now)
            site = self.policy.host(hint) if hint else self.predict(db, journal, now)
            if site == UNKNOWN and self.policy.strict:
                return Wait(float("inf"), "等待确认期刊域名")
            if db.execute("SELECT 1 FROM leases WHERE item=?", (item,)).fetchone():
                return Wait(float("inf"), "同篇正在处理")
            scopes = {"global": self.policy.global_rule, **self.policy.scopes(site)}
            wait = max((self.wait(db, key, rule, now) for key, rule in scopes.items()), key=lambda w: w.until)
            if wait.until > now:
                return wait
            uid = ""
            if authenticated and site != UNKNOWN:
                uid, wait = self.choose(db, site, item, now)
                if wait.until > now:
                    return wait
            db.execute("INSERT INTO leases VALUES(?,?,?,?,?,?,?,NULL,NULL)",
                       (token, item, self.owner, now+90, site, uid, None))
            self.reserve(db, token, scopes)
            return Attempt(self, token, item, journal, site, uid, authenticated)

    @staticmethod
    def reserve(db, token, scopes):
        db.executemany("INSERT OR IGNORE INTO slots VALUES(?,?)", [(token, s) for s in scopes])

    @staticmethod
    def record(db, token, scopes, now):
        db.executemany("INSERT OR IGNORE INTO attempts VALUES(?,?,?)", [(token, s, now) for s in scopes])

    def _settle(self, db, site, uid, item, now):
        if not uid:
            return
        windows = self.policy.sites.get(site, {}).get("per_account", {}).get("windows", [])
        earliest = min((boundary(w, now)[0] for w in windows), default=now-WEEK)
        db.execute("""INSERT INTO successes VALUES(?,?,?,?) ON CONFLICT(site,account,item)
                   DO UPDATE SET ts=excluded.ts WHERE successes.ts<=?""", (site, uid, item, now, earliest))
        reset = min((boundary(w, now)[1] for w in windows if w.get("mode") == "fixed"),
                    default=now+max((w["seconds"] for w in windows), default=WEEK))
        db.execute("INSERT OR REPLACE INTO cursors VALUES(?,?,?)", (site, uid, reset))


    def report(self, directory, rows, counts):
        with self.transaction() as (db, now):
            self._reap(db, now)
            sites = set(self.policy.sites)
            for record in rows:
                sites.update(record["actual"].split(","))
                sites.add(record["predicted"])
            summaries = []
            for site in sorted(sites - {""}):
                entries = [r for r in rows if site in r["actual"].split(",") or
                           (not r["actual"] and site == r["predicted"])]
                scopes = {"global": self.policy.global_rule, **self.policy.scopes(site)}
                wait = max((self.wait(db, s, rule, now) for s, rule in scopes.items()), key=lambda w: w.until)
                common = dict(site=site, started=sum(r["attempts"] for r in entries),
                              successful=sum(r["status"] == "downloaded" for r in entries),
                              failed=sum(r["status"] == "failed" for r in entries),
                              pending=sum(r["status"] == "deferred" for r in entries))
                for scope, rule in scopes.items():
                    times = [r[0] for r in db.execute(
                        "SELECT ts FROM attempts WHERE scope=? ORDER BY ts DESC", (scope,))]
                    for window in rule.get("windows") or [None]:
                        used = usage(times, window, now)[0] if window else len(times)
                        summaries.append(dict(**common, scope=scope, alias="", seconds=window["seconds"] if window else "",
                                              used=used, reserved="", limit=window["max"] if window else "",
                                              remaining="", next_at=utc(wait.until), reason=wait.reason))
                for alias in self.policy.sites.get(site, {}).get("account_order", []):
                    uid = self.policy.accounts[alias]["id"]
                    for w, used, held, ready in self.volumes(db, site, uid, now):
                        key = self.policy.ids[uid]
                        school = self.wait(db, "school:"+key, self.policy.schools.get(key, {}), now)
                        shared = max((wait, school), key=lambda w: w.until)
                        reason = shared.reason
                        if ready > now:
                            reason = "成功下载配额已满"
                        elif used+held >= w["max"]:
                            reason, ready = "等待在途下载结算", float("inf")
                        summaries.append(dict(**common, scope="successful_pdf", alias=alias, seconds=w["seconds"],
                                              used=used, reserved=held, limit=w["max"], remaining=max(0,w["max"]-used-held),
                                              next_at=utc(max(shared.until, ready)), reason=reason))
        for name, records, fields in (
                ("domain_report.csv", summaries, "site started successful failed pending scope alias seconds used reserved limit remaining next_at reason"),
                ("article_report.csv", rows, "serial predicted actual unexpected attempts status institution next_at reason")):
            with (directory / name).open("w", newline="", encoding="utf-8-sig") as file:
                writer = csv.DictWriter(file, fieldnames=fields.split())
                writer.writeheader()
                writer.writerows(records)
        pending = [r for r in rows if r["status"] == "deferred"]
        summary = dict(counts=dict(counts), next_at=min((r["next_at"] for r in pending if r["next_at"]), default=None),
                       needs_attention=any(not r["next_at"] for r in pending) or bool(counts.get("verification")) or bool(counts.get("failed")))
        (directory / "collection_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        return summary


def utc(ts):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(math.ceil(ts))) if ts and ts < float("inf") else ""


class Attempt:
    """State of one browser dispatch, including redirects and institutional access."""
    def __init__(self, ledger, token, item, journal, site, uid, authenticated):
        self.ledger, self.token, self.item, self.journal = ledger, token, item, journal
        self.policy = ledger.policy
        self.predicted = self.site = site
        self.uid = uid
        self.authenticated = authenticated
        self.touched = []
        self.learned = set()
        self.file = None
        self.verified_download = False
        self.bound = False
        self.bound_uid = ""
        self.verifying = False
        self.waiting = None
        self.paid = False
        self.school = ""
        self.responses = {}
        self.listeners = []
        self.response_lock = Lock()
        self.finished = False

    def check(self, db, now):
        if not db.execute("SELECT 1 FROM leases WHERE token=? AND expires>?", (self.token, now)).fetchone():
            raise RuntimeError("配额租约已过期")

    def start(self, file):
        self.file = Path(file).resolve()
        with self.ledger.transaction() as (db, now):
            self.check(db, now)
            scopes = {"global": self.policy.global_rule, **self.policy.scopes(self.site)}
            for scope, rule in scopes.items():
                wait = self.ledger.wait(db, scope, rule, now, self.token)
                if wait.until > now:
                    self.waiting = wait
                    raise Deferred
            db.execute("UPDATE leases SET file=?,started=? WHERE token=?", (str(self.file), now, self.token))
            db.execute("INSERT INTO attempts_log VALUES(?,?,?,?,?,?)",
                       (self.token, self.item, self.site, "", now, "active"))
            self.ledger.record(db, self.token, scopes, now)

    def observe(self, host, *, confirmed=False, challenge=False, status=0, retry=None):
        site = self.policy.host(host)
        if site in IGNORED or not site:
            site = self.site
        if (site == self.site and site in self.touched and not challenge and not self.verifying
                and (not confirmed or site in self.learned) and status != 429):
            return
        with self.ledger.transaction() as (db, now):
            self.check(db, now)
            if site != self.site and site not in self.touched:
                old = self.policy.scopes(self.site)
                scopes = self.policy.scopes(site)
                if not self.touched:
                    for scope in old.keys()-scopes.keys():
                        db.execute("DELETE FROM slots WHERE token=? AND scope=?", (self.token, scope))
                        if self.site != UNKNOWN:
                            db.execute("DELETE FROM attempts WHERE token=? AND scope=?", (self.token, scope))
                additions = {s: rule for s, rule in scopes.items() if not db.execute(
                    "SELECT 1 FROM slots WHERE token=? AND scope=?", (self.token, s)).fetchone()}
                wait = max((self.ledger.wait(db, s, rule, now, self.token) for s, rule in additions.items()),
                           key=lambda w: w.until, default=Wait(now, ""))
                self.ledger.reserve(db, self.token, scopes)
                self.ledger.record(db, self.token, scopes, now)
                if wait.until > now:
                    self.waiting = wait
                if not self.bound:
                    self.uid = ""
                db.execute("UPDATE leases SET site=?,account=? WHERE token=?", (site, self.uid, self.token))
                if (self.authenticated or self.bound) and not self.waiting:
                    uid, wait = self.ledger.choose(db, site, self.item, now, self.token,
                                                   pinned=self.uid if self.bound else None)
                    if wait.until > now:
                        self.waiting = wait
                    elif self.bound and uid != self.uid:
                        self.waiting = Wait(float("inf"), "需核对跨站机构授权")
                    else:
                        self.uid = uid
                        db.execute("UPDATE leases SET account=? WHERE token=?", (uid, self.token))
            if site != self.site and site in self.touched:
                db.execute("UPDATE leases SET site=? WHERE token=?", (site, self.token))
                if self.bound and self.uid:
                    _, wait = self.ledger.choose(db, site, self.item, now, self.token, pinned=self.uid)
                    if wait.until > now:
                        self.waiting = wait
            self.site = site
            if site not in self.touched:
                self.touched.append(site)
            if confirmed and not challenge and site != UNKNOWN and status < 400 and site not in self.learned:
                self.learned.add(site)
                if self.journal:
                    db.execute("INSERT OR REPLACE INTO journal_routes VALUES(?,?,?)", (self.journal, site, now))
            if self.verifying != challenge:
                if challenge:
                    self.ledger.reserve(db, self.token, ["verify:" + site])
                    self.pause(db, "site:"+site if site != UNKNOWN else "unknown", "人工验证", now+600)
                else:
                    db.execute("DELETE FROM slots WHERE token=? AND scope LIKE 'verify:%'", (self.token,))
                    if not db.execute("SELECT 1 FROM slots WHERE scope=?", ("verify:"+site,)).fetchone():
                        db.execute("DELETE FROM pauses WHERE scope=? AND reason='人工验证'", ("site:"+site if site != UNKNOWN else "unknown",))
                self.verifying = challenge
            if status == 429:
                scope = "site:"+site if site != UNKNOWN else "unknown"
                prior = db.execute("SELECT until FROM pauses WHERE scope=? AND reason='HTTP 429'", (scope,)).fetchone()
                delay = self.policy.cooldown * (2 if prior and prior[0] > now-self.policy.cooldown else 1)
                until = max(now+1, retry_after(retry, now) or now+delay)
                self.pause(db, scope, "HTTP 429", until)
                self.waiting = Wait(until, "HTTP 429")
            db.execute("UPDATE attempts_log SET actual=? WHERE token=?", (",".join(self.touched), self.token))
        if self.waiting:
            raise Deferred

    @staticmethod
    def pause(db, scope, reason, until):
        db.execute("""INSERT INTO pauses VALUES(?,?,?) ON CONFLICT(scope) DO UPDATE SET
                   reason=excluded.reason,until=excluded.until WHERE pauses.until<=excluded.until""",
                   (scope, reason, until))

    def login(self, fallback):
        from fudan_login import account_school
        with self.ledger.transaction() as (db, now):
            self.check(db, now)
            if self.site == UNKNOWN:
                self.waiting = Wait(float("inf"), "机构入口未确认")
            else:
                uid, wait = self.ledger.choose(db, self.site, self.item, now, self.token,
                                                pinned=self.uid or None)
                if not self.uid:
                    self.uid = uid
                school = self.policy.ids.get(self.uid, fallback.key)
                scope = "school:" + school
                rule = self.policy.schools.get(school, {"max_active": 1})
                waits = [wait, self.ledger.wait(db, scope, rule, now, self.token)]
                for key in self.policy.scopes(self.site):
                    # The current article already owns its site and group slots.
                    pause = db.execute("SELECT until,reason FROM pauses WHERE scope=? AND until>?", (key, now)).fetchone()
                    if pause:
                        waits.append(Wait(*pause))
                self.waiting = max(waits, key=lambda w: w.until)
                if self.waiting.until <= now:
                    self.waiting = None
                    self.ledger.reserve(db, self.token, [scope])
                    if not self.bound:
                        self.ledger.record(db, self.token, [scope], now)
                    db.execute("UPDATE leases SET account=?,school=? WHERE token=?", (self.uid, school, self.token))
                    self.bound = True
                    self.bound_uid = self.uid
        if self.waiting:
            raise Deferred
        self.school = school
        print(f"机构入口 {self.site}，使用{INSTITUTIONS[school].chinese}。", flush=True)
        return account_school(INSTITUTIONS[school], self.uid)

    def signal(self, reason, *, school=None, seconds=None):
        with self.ledger.transaction() as (db, now):
            scope = "school:"+school if school else ("site:"+self.site if self.site != UNKNOWN else "unknown")
            self.pause(db, scope, reason, now+(seconds or self.policy.cooldown))

    def watch(self, tab):
        # Only navigation responses are relevant. No URLs, cookies or headers are logged.
        driver = getattr(tab, "driver", None)
        event = "Network.responseReceived"
        if not driver or event in getattr(driver, "event_handlers", {}) or driver in self.listeners:
            return

        def received(response=None, **kwargs):
            if kwargs.get("type") != "Document" or not response:
                return
            try:
                host = urlsplit(response.get("url", "")).hostname
            except ValueError:
                return
            if host and response.get("status") == 429:
                retry = next((v for k, v in response.get("headers", {}).items() if k.lower() == "retry-after"), None)
                with self.response_lock:
                    self.responses[host] = retry

        driver.set_callback(event, received)
        self.listeners.append(driver)
        tab.run_cdp("Network.enable")

    def finish(self, outcome):
        if self.finished:
            return
        for driver in self.listeners:
            driver.set_callback("Network.responseReceived", None)
        self.listeners.clear()
        with self.ledger.transaction() as (db, now):
            self.check(db, now)
            if (self.verified_download or outcome == "downloaded") and self.bound:
                self.ledger._settle(db, self.site, self.bound_uid, self.item, now)
            if outcome == "failed" and self.site != UNKNOWN and not self.verified_download:
                recent = db.execute("""SELECT outcome FROM attempts_log WHERE actual=? AND outcome!='active'
                                     ORDER BY ts DESC LIMIT 2""", (self.site,)).fetchall()
                if recent == [("failed",), ("failed",)]:
                    self.pause(db, "site:"+self.site, "连续故障", now+self.policy.cooldown)
            db.execute("UPDATE attempts_log SET outcome=? WHERE token=?", (outcome, self.token))
            self.ledger._release(db, self.token)
        self.finished = True



def publisher(host, policy):
    """Reuse the DOI handlers' whitelist. Never infer a site from a generic CDN suffix."""
    host = (host or "").lower().removesuffix(".")
    if not host or host in IGNORED:
        return ""
    if host in policy.aliases:
        return policy.host(host)
    from institution_collect import (PUBLISHER_HOSTS, WEBVPN_DOI_PREFIXES, OVID_HOSTS,
                                     JAMA_HOSTS, _is_wiley_host)
    if (host in PUBLISHER_HOSTS or host in WEBVPN_DOI_PREFIXES or
            host in OVID_HOSTS or host in JAMA_HOSTS or host == "aacrjournals.org" or
            host.endswith(".aacrjournals.org") or _is_wiley_host(host)):
        return policy.host(host)
    return ""


def watch(tab):
    if task := CURRENT.get():
        task.watch(tab)


def page_event(page):
    task = CURRENT.get()
    if not task or not isinstance(page, dict):
        return
    host = page.get("quotaHost")
    if not host:
        return
    site = publisher(host, task.policy)
    challenge = bool(page.get("challenge") or page.get("manualVerification"))
    status = page.get("quotaStatus") or 0
    with task.response_lock:
        if host in task.responses:
            status = 429
        retry = task.responses.pop(host, None)
    confirmed = bool(page.get("onArticle") or page.get("paidAccess") or page.get("articleReady")
                     or page.get("quotaArticle") or page.get("inlinePdf"))
    if task.bound and status == 429 and host in {
            INSTITUTIONS[task.school].login_host, INSTITUTIONS[task.school].idp_host}:
        task.signal("机构限流", school=task.school, seconds=max(task.policy.cooldown,
                    retry_after(retry, task.ledger.clock()) - task.ledger.clock()))
        task.waiting = Wait(float("inf"), "机构限流")
        raise Deferred
    if site or challenge or status == 429 or task.verifying:
        task.observe(site, confirmed=confirmed and bool(site) and not page.get("articleMismatch"), challenge=challenge,
                     status=status, retry=retry)
    if page.get("credentialError") and task.bound:
        task.signal("机构认证失败", school=task.school)
        task.waiting = Wait(task.ledger.clock()+task.policy.cooldown, "机构认证失败")
        raise Deferred
    if page.get("quotaBlocked") and not challenge:
        task.signal("站点拒绝访问，请人工核对", seconds=10*365*86400)
        task.waiting = Wait(float("inf"), "站点拒绝访问，请人工核对")
        raise Deferred


def before_pdf(url):
    task = CURRENT.get()
    if task and (site := publisher(urlsplit(url).hostname, task.policy)):
        if site != task.site:
            task.observe(site)


def completed_pdf(download_url, page_url):
    task = CURRENT.get()
    if not task:
        return
    task.verified_download = True
    host = publisher(urlsplit(download_url or "").hostname, task.policy)
    final = host or publisher(urlsplit(page_url or "").hostname, task.policy) or task.site
    try:
        task.observe(final, confirmed=True)
    except Deferred:
        # A direct attachment can finish before Chrome exposes the redirect.
        # Settle the file already received and stop issuing further requests.
        if task.bound and task.policy.sites.get(final, {}).get("account_order"):
            task.signal("意外附件来源，需核对授权")
    task.finish("downloaded")
