"""Search PubMed and export citation lookup fields as CSV."""

import argparse
import csv
import os
import re
import sys
import tempfile
import time
from email.utils import parsedate_to_datetime
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from xml.etree import ElementTree as ET

from run_paths import WORKSPACE, csv_destination, new_run_dir


EUTILS_URL = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
PUBMED_SEARCH_LIMIT = 10_000
DEFAULT_BATCH_SIZE = 200
DEFAULT_OUTPUT = Path("pubmed_results.csv")
TOOL = "article_projects_pubmed"
CSV_FIELDS = (
    "serial_no", "pmid", "title", "first_author", "source", "publication_year", "doi", "pmcid", "pubmed_url", "nlm_id",
)


class PubMedError(RuntimeError):
    """PubMed did not return a complete, usable result."""


def _retry_delay(retry_after: str | None) -> float:
    if not retry_after:
        return 0
    if retry_after.isascii() and retry_after.isdigit():
        return float(retry_after)
    try:
        return max(0, parsedate_to_datetime(retry_after).timestamp() - time.time())
    except (ValueError, OverflowError, OSError):
        return 0


def _xml_text(node: ET.Element | None) -> str | None:
    if node is None:
        return None
    return " ".join("".join(node.itertext()).split()) or None


def _texts(nodes: list[ET.Element]) -> list[str]:
    return [value for node in nodes if (value := _xml_text(node))]


class _EutilsClient:
    def __init__(self, email: str | None, api_key: str | None):
        self.params = {"db": "pubmed", "retmode": "xml", "tool": TOOL}
        if email:
            self.params["email"] = email
        if api_key:
            self.params["api_key"] = api_key
        self.interval = 0.11 if api_key else 0.35
        self.next_request = 0.0

    def request(self, endpoint: str, **params: str | int) -> ET.Element:
        url = f"{EUTILS_URL}/{endpoint}.fcgi"
        # POST also supports long search expressions and keeps the API key out of the URL.
        request = Request(url, data=urlencode({**self.params, **params}).encode("ascii"))

        for attempt in range(4):
            delay = self.next_request - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            self.next_request = time.monotonic() + self.interval
            retry_after = 0.0
            try:
                with urlopen(request, timeout=30) as response:
                    root = ET.fromstring(response.read())
            except HTTPError as error:
                error.close()
                message = f"{endpoint} returned HTTP {error.code}"
                if error.code not in (408, 429) and not 500 <= error.code < 600:
                    raise PubMedError(message) from error
                if error.headers is not None:
                    retry_after = _retry_delay(error.headers.get("Retry-After"))
            except (URLError, TimeoutError, ConnectionError, HTTPException, ET.ParseError) as error:
                message = f"{endpoint} request failed: {error}"
            else:
                remote_error = root if root.tag == "ERROR" else root.find("ERROR")
                if remote_error is not None:
                    raise PubMedError(f"{endpoint}: {_xml_text(remote_error) or 'unknown error'}")
                return root

            if attempt < 3:
                time.sleep(max(2**attempt, retry_after))

        raise PubMedError(message)


def _publication_year(node: ET.Element | None) -> str | None:
    if node is None:
        return None
    year = _xml_text(node.find("Year"))
    if year:
        return year
    medline_date = _xml_text(node.find("MedlineDate")) or ""
    match = re.search(r"\b[0-9]{4}\b", medline_date)
    return match.group() if match else None


def _author_name(node: ET.Element | None) -> str | None:
    if node is None:
        return None
    given_name = _xml_text(node.find("ForeName")) or _xml_text(node.find("Initials"))
    family_name = _xml_text(node.find("LastName"))
    suffix = _xml_text(node.find("Suffix"))
    collective_name = _xml_text(node.find("CollectiveName"))
    personal_name = " ".join(part for part in (given_name, family_name, suffix) if part)
    return collective_name or personal_name or None


def _parse_record(node: ET.Element) -> dict[str, str | None]:
    is_book = node.tag == "PubmedBookArticle"
    if is_book:
        citation = content = node.find("BookDocument")
        data_path = "PubmedBookData"
    else:
        citation = node.find("MedlineCitation")
        content = node.find("MedlineCitation/Article")
        data_path = "PubmedData"
    if citation is None or content is None:
        raise PubMedError(f"efetch returned an incomplete {node.tag}")

    pmid = _xml_text(citation.find("PMID"))
    if not pmid or not pmid.isascii() or not pmid.isdecimal():
        raise PubMedError("efetch returned a record without a valid PMID")

    identifiers = {}
    article_ids = node.findall(f"{data_path}/ArticleIdList/ArticleId")
    article_ids.extend(content.findall("ArticleIdList/ArticleId"))
    for identifier in article_ids:
        kind = identifier.get("IdType")
        if kind in ("doi", "pmc", "pmcid") and (value := _xml_text(identifier)):
            identifiers.setdefault(kind, value)
    doi = identifiers.get("doi")
    if not doi:
        for location in content.findall("ELocationID[@EIdType='doi']"):
            if location.get("ValidYN") != "N" and (doi := _xml_text(location)):
                break

    title = _xml_text(content.find("ArticleTitle")) or _xml_text(content.find("VernacularTitle"))
    author_lists = content.findall("AuthorList")
    if is_book:
        source = _xml_text(content.find("Book/BookTitle"))
        year = _publication_year(content.find("ContributionDate")) or _publication_year(content.find("Book/PubDate"))
        if not title and not author_lists:
            author_lists = content.findall("Book/AuthorList")
        title = title or source
    else:
        source = _xml_text(content.find("Journal/Title")) or _xml_text(content.find("Journal/ISOAbbreviation"))
        year = _publication_year(content.find("Journal/JournalIssue/PubDate"))

    first_author = next(
        (
            author
            for author_list in author_lists
            if author_list.get("Type", "authors") == "authors"
            for author in author_list.findall("Author")
        ),
        None,
    )
    year = (
        year
        or _publication_year(content.find("ArticleDate[@DateType='Electronic']"))
        or _publication_year(node.find(f"{data_path}/History/PubMedPubDate[@PubStatus='epublish']"))
    )

    return {
        "pmid": pmid,
        "title": title,
        "first_author": _author_name(first_author),
        "source": source,
        "nlm_id": _xml_text(citation.find("MedlineJournalInfo/NlmUniqueID")),
        "publication_year": year,
        "doi": doi,
        "pmcid": identifiers.get("pmc") or identifiers.get("pmcid"),
        "pubmed_url": f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/",
    }


def fetch_pubmed(
    query: str,
    *,
    limit: int | None = None,
    batch_size: int = DEFAULT_BATCH_SIZE,
    email: str | None = None,
    api_key: str | None = None,
) -> dict:
    """Return search statistics and citation rows for a PubMed query."""
    query = query.strip()
    if not query:
        raise ValueError("query must not be empty")
    if limit is not None and not 1 <= limit <= PUBMED_SEARCH_LIMIT:
        raise ValueError(f"limit must be between 1 and {PUBMED_SEARCH_LIMIT}")
    if not 1 <= batch_size <= PUBMED_SEARCH_LIMIT:
        raise ValueError(f"batch size must be between 1 and {PUBMED_SEARCH_LIMIT}")

    client = _EutilsClient(email or os.getenv("NCBI_EMAIL"), api_key or os.getenv("NCBI_API_KEY"))
    search = client.request("esearch", term=query, usehistory="y", retmax=0)
    count = _xml_text(search.find("Count"))
    if search.tag != "eSearchResult" or not count or not count.isascii() or not count.isdecimal():
        raise PubMedError("esearch returned an invalid search result or count")
    matched_count = int(count)

    invalid_fields = _texts(search.findall("ErrorList/FieldNotFound"))
    if invalid_fields:
        raise PubMedError(f"esearch did not recognize these search fields: {', '.join(invalid_fields)}")
    target_count = matched_count if limit is None else min(matched_count, limit)
    if target_count > PUBMED_SEARCH_LIMIT:
        raise PubMedError(
            f"PubMed matched {matched_count:,} records. Narrow the query or specify a limit "
            f"of at most {PUBMED_SEARCH_LIMIT:,}."
        )

    webenv = _xml_text(search.find("WebEnv"))
    query_key = _xml_text(search.find("QueryKey"))
    records = []
    seen_pmids = set()
    if target_count and (not webenv or not query_key):
        raise PubMedError("esearch did not return the History Server tokens needed by efetch")

    for start in range(0, target_count, batch_size):
        size = min(batch_size, target_count - start)
        batch = client.request("efetch", WebEnv=webenv, query_key=query_key, retstart=start, retmax=size)
        if batch.tag not in ("PubmedArticleSet", "PubmedBookArticleSet"):
            raise PubMedError(f"efetch returned an unexpected XML root: {batch.tag}")
        batch_records = [_parse_record(node) for node in batch if node.tag in ("PubmedArticle", "PubmedBookArticle")]
        if len(batch_records) != size:
            raise PubMedError(f"efetch batch at offset {start} returned {len(batch_records)} of {size} records")
        for record in batch_records:
            pmid = record["pmid"]
            if pmid in seen_pmids:
                raise PubMedError(f"efetch returned duplicate PMID {pmid}")
            seen_pmids.add(pmid)
        records.extend(batch_records)

    return {
        "query": query,
        "query_translation": _xml_text(search.find("QueryTranslation")),
        "search_messages": [
            {"type": message.tag, "text": _xml_text(message)}
            for message in search.findall("WarningList/*") + search.findall("ErrorList/*")
        ],
        "matched_count": matched_count,
        "fetched_count": len(records),
        "records": records,
    }


def write_csv(result: dict, output: str | Path) -> None:
    """Replace the destination only after the complete CSV has been written."""
    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", newline="", dir=output.parent, delete=False,
        ) as file:
            temporary_path = Path(file.name)
            writer = csv.DictWriter(file, fieldnames=CSV_FIELDS)
            writer.writeheader()
            writer.writerows(
                {**record, "serial_no": number}
                for number, record in enumerate(result["records"], start=1)
            )
        temporary_path.replace(output)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Search PubMed and write citation lookup fields to a CSV file.")
    parser.add_argument("--query", required=True, help="PubMed advanced-search expression")
    parser.add_argument("--output", type=Path, help="output CSV file (default: pubmed_results.csv in a new runs directory)")
    parser.add_argument("--limit", type=int, help="maximum number of records to fetch (up to 10000)")
    parser.add_argument("--batch-size", type=int, default=DEFAULT_BATCH_SIZE,
                        help=f"records per EFetch request (default: {DEFAULT_BATCH_SIZE})")
    parser.add_argument("--email", help="NCBI contact email (defaults to NCBI_EMAIL)")
    args = parser.parse_args(argv)

    try:
        output = args.output if args.output is not None else new_run_dir(WORKSPACE) / DEFAULT_OUTPUT
        output = csv_destination(WORKSPACE, output)
        result = fetch_pubmed(args.query, limit=args.limit, batch_size=args.batch_size, email=args.email)
        write_csv(result, output)
    except (PubMedError, ValueError, OSError) as error:
        print(f"PubMed export failed: {error}", file=sys.stderr)
        return 1

    print(f"Matched {result['matched_count']:,}, wrote {result['fetched_count']:,} records to {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
