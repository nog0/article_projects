"""Deduplicate citations and archive verified open-access PDFs under sources/."""

import csv
import filecmp
import json
import os
import re
import shutil
import sqlite3
import tempfile
import unicodedata
from contextlib import closing, contextmanager
from pathlib import Path
from urllib.parse import urlsplit

from runtime_platform import IS_WINDOWS


PAPERS_PER_DIRECTORY = 999
CITATION_FIELDS = ("pmid", "doi", "pmcid", "title", "first_author", "source", "publication_year", "nlm_id")
VERSIONS = ("published", "accepted_manuscript", "preprint", "unknown")
IDENTIFIERS = ("doi", "pmid", "pmcid", "citation")


def _words(value):
    return " ".join(re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", value).casefold()))


def _key_fields(row):
    journal = "nlm:" + row["nlm_id"] if row["nlm_id"] else _words(row["source"])
    citation = (_words(row["title"]), _words(row["first_author"]), journal)
    return {**{key: row[key] for key in IDENTIFIERS[:-1]}, "citation": "\x1f".join(citation) if all(citation) else ""}


def _same_paper(left, right, matched_field):
    if left["doi"] and right["doi"] and left["doi"] != right["doi"]:
        return False
    if matched_field != "citation":
        return True
    return all(not left[field] or not right[field] or left[field] == right[field]
               for field in ("pmid", "pmcid", "publication_year"))


def load_citations(path, *, allow_unidentified=False):
    """Keep each input row with the item ID of its deduplicated citation."""
    rows = []
    input_rows = []
    seen = {field: {} for field in IDENTIFIERS}
    with path.open(encoding="utf-8-sig", newline="") as file:
        reader = csv.reader(file, strict=True)
        fieldnames = next(reader, [])
        if "title" not in fieldnames:
            raise ValueError("The input CSV needs a title column and PubMed citation fields.")
        for number, values in enumerate((values for values in reader if values), 1):
            if len(values) != len(fieldnames):
                raise ValueError(f"CSV record {number} has the wrong number of columns.")
            raw = dict(zip(fieldnames, values))
            row = {field: " ".join(raw.get(field, "").split()) for field in CITATION_FIELDS}
            row["doi"] = re.sub(r"^(?:doi:\s*|https?://(?:dx\.)?doi\.org/)", "", row["doi"].lower())
            row["pmcid"] = row["pmcid"].upper()
            row["nlm_id"] = row["nlm_id"].upper()
            if row["nlm_id"] and not re.fullmatch(r"[0-9A-Z]{1,32}", row["nlm_id"]):
                raise ValueError(f"CSV record {number} has an invalid NLM ID.")
            keys = _key_fields(row)
            if not allow_unidentified and not any(keys.values()):
                raise ValueError(f"CSV record {number} needs an identifier or title, first author and source.")
            duplicate = next(
                (candidate for field, value in keys.items() if value
                 for candidate in seen[field].get(value, []) if _same_paper(row, candidate, field)),
                None,
            )
            if duplicate is None:
                row["item"] = number
                rows.append(row)
            else:
                for field in CITATION_FIELDS:
                    duplicate[field] = duplicate[field] or row[field]
                row = duplicate
            input_rows.append((row["item"], values))
            for field, value in _key_fields(row).items():
                if value:
                    candidates = seen[field].setdefault(value, [])
                    if row not in candidates:
                        candidates.append(row)
    return rows, fieldnames, input_rows


def write_citation_csv(path, fieldnames, rows):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="", dir=path.parent,
                                         delete=False) as file:
            temporary = Path(file.name)
            writer = csv.writer(file)
            writer.writerow(fieldnames)
            writer.writerows(rows)
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


@contextmanager
def open_catalog(sources):
    if sources.is_symlink():
        raise ValueError(f"Archive directory must not be a symlink: {sources}")
    sources.mkdir(parents=True, exist_ok=True)
    database = sources / ".oa-index.sqlite3"
    if database.is_symlink():
        raise ValueError(f"Archive catalog must not be a symlink: {database}")
    with closing(sqlite3.connect(database, timeout=60)) as connection:
        connection.execute("PRAGMA foreign_keys = ON")
        connection.executescript("""
            CREATE TABLE IF NOT EXISTS journals (
                nlm_id TEXT PRIMARY KEY NOT NULL,
                title TEXT NOT NULL,
                directory TEXT NOT NULL COLLATE NOCASE UNIQUE
            );
            CREATE TABLE IF NOT EXISTS papers (
                doi TEXT NOT NULL, pmid TEXT NOT NULL, pmcid TEXT NOT NULL,
                citation TEXT NOT NULL, result TEXT NOT NULL,
                nlm_id TEXT REFERENCES journals(nlm_id)
            );
            CREATE INDEX IF NOT EXISTS papers_nlm_id ON papers(nlm_id);
            CREATE INDEX IF NOT EXISTS papers_doi ON papers(doi);
            CREATE INDEX IF NOT EXISTS papers_pmid ON papers(pmid);
            CREATE INDEX IF NOT EXISTS papers_pmcid ON papers(pmcid);
            CREATE INDEX IF NOT EXISTS papers_citation ON papers(citation);
        """)
        yield connection


def lookup(connection, row):
    for field, value in _key_fields(row).items():
        if value:
            for identifier, data in connection.execute(f"SELECT rowid, result FROM papers WHERE {field} = ?", (value,)):
                result = json.loads(data)
                if _same_paper(row, result, field):
                    return identifier, result
    return None, {}


def is_pdf(path):
    try:
        if path.suffix.lower() != ".pdf" or not path.is_file():
            return False
        with path.open("rb") as file:
            if file.read(5) != b"%PDF-":
                return False
            size = file.seek(0, os.SEEK_END)
            file.seek(max(0, size - 4096))
            return b"%%EOF" in file.read()
    except OSError:
        return False


def has_pdf(sources, record):
    return bool(record.get("path")) and is_pdf(sources / record["path"])


def _safe_name(value, default, limit):
    value = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", unicodedata.normalize("NFKC", value)).strip(" .")
    return value.encode("utf-8")[:limit].decode("utf-8", errors="ignore").rstrip(" .") or default


def _journal_directory(connection, sources, row):
    """Run inside the same write transaction as the paper insert."""
    nlm_id = row["nlm_id"]
    if not nlm_id:
        # Books and unclassified citations have no journal identity.
        return sources / "Unassigned"
    if not re.fullmatch(r"[0-9A-Z]{1,32}", nlm_id):
        raise ValueError(f"Invalid NLM ID: {nlm_id}")
    entry = connection.execute("SELECT directory FROM journals WHERE nlm_id=?", (nlm_id,)).fetchone()
    if entry:
        name = entry[0]
        if not name or Path(name).name != name or name in (".", ".."):
            raise ValueError(f"Invalid journal directory for {nlm_id}: {name}")
        return sources / name

    title = row["source"] or f"Journal {nlm_id}"
    base = _safe_name(title, f"Journal {nlm_id}", 120)
    taken = {name.casefold() for name, in connection.execute("SELECT directory FROM journals")}
    taken.update(path.name.casefold() for path in sources.iterdir())
    taken.add("unassigned")
    name = base
    number = 1
    while name.casefold() in taken:
        suffix = nlm_id if number == 1 else f"{nlm_id}-{number}"
        name = f"{base} [{suffix}]"
        number += 1
    connection.execute("INSERT INTO journals (nlm_id, title, directory) VALUES (?, ?, ?)", (nlm_id, title, name))
    return sources / name


def _store_pdf(sources, journal_path, row, pdf, serial_no):
    if not re.fullmatch(r"[1-9][0-9]{0,19}", serial_no):
        raise ValueError("serial_no must be a positive decimal number.")
    if journal_path.is_symlink():
        raise ValueError(f"Journal directory is a symlink: {journal_path}")
    journal_path.mkdir(exist_ok=True)
    title = _safe_name(row["title"], "Paper", 250 - len(serial_no))
    name = f"{serial_no}-{title}.pdf"
    # Recover an already published file if a previous run stopped before committing its catalog row.
    for shard in journal_path.iterdir():
        candidate = shard / name
        if shard.name.isdecimal() and not shard.is_symlink() and not candidate.is_symlink() and is_pdf(candidate):
            if filecmp.cmp(candidate, pdf, shallow=False):
                return candidate.relative_to(sources).as_posix()

    number = 0
    while True:
        shard = journal_path / str(number)
        if shard.is_symlink():
            raise ValueError(f"Numbered directory is a symlink: {shard}")
        shard.mkdir(exist_ok=True)
        pdf_count = sum(entry.suffix.lower() == ".pdf" for entry in shard.iterdir())
        destination = shard / name
        if pdf_count < PAPERS_PER_DIRECTORY and not destination.exists() and not destination.is_symlink():
            break
        number += 1

    # Close the staged file before publishing it. Windows rename refuses to
    # overwrite an existing file, while POSIX needs link for that guarantee.
    with tempfile.NamedTemporaryFile(dir=sources, prefix=".pdf-stage-", delete=False) as temporary:
        staged = Path(temporary.name)
    try:
        shutil.copyfile(pdf, staged)
        if IS_WINDOWS:
            staged.rename(destination)
        else:
            os.link(staged, destination)
    finally:
        staged.unlink(missing_ok=True)
    return destination.relative_to(sources).as_posix()


def archive_pdf(sources, row, run, *, pdf, version, url, serial_no, open_access="yes"):
    """Store a downloaded PDF, or reuse the valid archive entry for the same paper."""
    if not is_pdf(pdf):
        raise ValueError("Cannot archive a missing or incomplete PDF.")
    if version not in VERSIONS:
        raise ValueError(f"Unknown PDF version: {version}")
    if open_access not in {"yes", "no", "unknown"}:
        raise ValueError(f"Unknown open access status: {open_access}")
    source = urlsplit(url)
    if source.scheme not in ("http", "https") or not source.hostname or source.username or source.password:
        raise ValueError("Provide the public HTTP(S) source URL without credentials.")

    with open_catalog(sources) as connection, connection:
        # Serialize PDF placement and catalog updates across simultaneous downloads.
        connection.execute("BEGIN IMMEDIATE")
        identifier, previous = lookup(connection, row)
        row = {field: row.get(field) or previous.get(field, "") for field in CITATION_FIELDS}
        if has_pdf(sources, previous):
            row["nlm_id"] = previous["nlm_id"]
            result = {**previous, **row, "run": run, "status": "existing"}
        else:
            journal_path = _journal_directory(connection, sources, row)
            path = _store_pdf(sources, journal_path, row, pdf, serial_no)
            result = {**row, "status": "downloaded", "path": path, "version": version, "url": url, "run": run}
        result["open_access"] = "yes" if open_access == "yes" else previous.get("open_access", open_access)
        fields = _key_fields(row)
        values = (*fields.values(), json.dumps(result, ensure_ascii=False), row["nlm_id"] or None)
        if identifier is None:
            connection.execute("INSERT INTO papers (doi, pmid, pmcid, citation, result, nlm_id) VALUES (?, ?, ?, ?, ?, ?)", values)
        else:
            connection.execute("UPDATE papers SET doi=?, pmid=?, pmcid=?, citation=?, result=?, nlm_id=? WHERE rowid=?",
                               (*values, identifier))
        return result
