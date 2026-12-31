"""Find openly available full text through PMC and OpenAlex."""

import json
import re
import xml.etree.ElementTree as ET
from concurrent.futures import CancelledError
from contextlib import contextmanager
from dataclasses import dataclass
from time import sleep
from urllib.parse import quote, unquote, urlencode, urlsplit

from curl_cffi import CurlECode, CurlError, CurlOpt
from curl_cffi.requests import Session
from curl_cffi.requests.exceptions import HTTPError


PMC_CLOUD = "https://pmc-oa-opendata.s3.amazonaws.com/"
PMC_ARTICLES = "https://pmc.ncbi.nlm.nih.gov/articles/"
OPENALEX_WORKS = "https://api.openalex.org/works"
OPENALEX_BATCH_SIZE = 100
AUTO_DOWNLOAD_STATUSES = {"diamond", "gold", "hybrid", "green", "bronze"}
OPENALEX_VERSIONS = {
    "publishedVersion": "published", "acceptedVersion": "accepted_manuscript", "submittedVersion": "preprint",
}
REQUEST_ERRORS = (OSError, CurlError, ValueError)
RETRY_DELAYS = (1, 2, 4)
RETRYABLE_CURL_CODES = {
    CurlECode.COULDNT_RESOLVE_PROXY, CurlECode.COULDNT_RESOLVE_HOST, CurlECode.SSL_CONNECT_ERROR,
    CurlECode.RECV_ERROR, CurlECode.OPERATION_TIMEDOUT, CurlECode.PARTIAL_FILE,
}


@dataclass(frozen=True)
class Source:
    url: str
    version: str = "unknown"


@dataclass(frozen=True)
class Access:
    label: str = "unknown"
    page: str = ""
    sources: tuple[Source, ...] = ()


def public_url(value):
    if not isinstance(value, str):
        return ""
    value = value.strip()
    try:
        url = urlsplit(value)
        if url.scheme in {"http", "https"} and url.hostname and url.username is None and url.password is None:
            return value
    except ValueError:
        pass
    return ""


def pmc_cloud_url(value):
    if isinstance(value, str) and value.startswith("s3://pmc-oa-opendata/"):
        return PMC_CLOUD + value.removeprefix("s3://pmc-oa-opendata/")
    url = public_url(value)
    return url if url.startswith(PMC_CLOUD) else ""


@contextmanager
def get(url, timeout, *, direct=False, stream=False, headers=None):
    if not public_url(url):
        raise ValueError("Expected an HTTP(S) URL.")
    # An empty libcurl proxy setting disables proxy environment variables for direct OpenAlex lookups.
    curl_options = {CurlOpt.PROXY: ""} if direct else None
    with Session(impersonate="chrome", curl_options=curl_options) as session:
        response = session.get(url, timeout=timeout, stream=stream, headers=headers)
        try:
            response.raise_for_status()
            yield response
        finally:
            if stream:
                response.close()


def _is_retryable(error):
    if isinstance(error, HTTPError):
        return error.response is not None and error.response.status_code in (408, 504)
    return isinstance(error, CurlError) and error.code in RETRYABLE_CURL_CODES


def retry_request(operation, *, stopped=None):
    for attempt in range(len(RETRY_DELAYS) + 1):
        if stopped is not None and stopped.is_set():
            raise CancelledError()
        try:
            return operation()
        except (OSError, CurlError) as error:
            if attempt == len(RETRY_DELAYS) or not _is_retryable(error):
                raise
        delay = RETRY_DELAYS[attempt]
        if stopped is None:
            sleep(delay)
        else:
            stopped.wait(delay)


def _metadata(url, timeout, stopped, *, direct=False):
    def read():
        with get(url, timeout, direct=direct) as response:
            return response.content

    return retry_request(read, stopped=stopped)


def _json(url, timeout, stopped, *, direct=False):
    data = json.loads(_metadata(url, timeout, stopped, direct=direct))
    if not isinstance(data, dict):
        raise ValueError("Expected an API metadata object.")
    return data


def find_pmc(pmcid, timeout, *, stopped=None):
    if not re.fullmatch(r"PMC[0-9]+", pmcid):
        raise ValueError("Invalid PMCID.")
    query = urlencode({"list-type": 2, "prefix": f"{pmcid}.", "delimiter": "/"})
    root = ET.fromstring(_metadata(f"{PMC_CLOUD}?{query}", timeout, stopped))
    namespace = {"s3": "http://s3.amazonaws.com/doc/2006-03-01/"}
    if root.tag != f"{{{namespace['s3']}}}ListBucketResult":
        raise ValueError("Unexpected PMC Cloud Service response.")
    prefixes = [node.text for node in root.findall("s3:CommonPrefixes/s3:Prefix", namespace)
                if node.text and re.fullmatch(rf"{pmcid}\.\d+/", node.text)]
    pdfs = []
    for prefix in sorted(prefixes, key=lambda value: int(value.rstrip("/").split(".")[-1]), reverse=True):
        data = _json(f"{PMC_CLOUD}{prefix}{prefix.rstrip('/')}.json", timeout, stopped)
        if data.get("pmcid") != pmcid or data.get("is_pmc_openaccess") is not True:
            continue
        if url := pmc_cloud_url(data.get("pdf_url")):
            version = "accepted_manuscript" if data.get("is_manuscript") is True else "published"
            pdfs.append(Source(url, version))
    pdfs.sort(key=lambda source: source.version != "published")
    return Access("yes", f"{PMC_ARTICLES}{pmcid}/", tuple(pdfs))


def _is_pmc_article_url(url):
    parsed = urlsplit(url)
    host = parsed.hostname.rstrip(".")
    return host == "pmc.ncbi.nlm.nih.gov" or (
        host in {"ncbi.nlm.nih.gov", "www.ncbi.nlm.nih.gov"} and parsed.path.lower().startswith("/pmc/")
    )


def _openalex_access(work, doi):
    access = work.get("open_access") or {}
    is_oa = access.get("is_oa")
    if is_oa is not True:
        return Access("no" if is_oa is False else "unknown")

    best = work.get("best_oa_location")
    locations = [best] if isinstance(best, dict) and best.get("is_oa") is not False else []
    locations.extend(location for location in (work.get("locations") or [])
                     if isinstance(location, dict) and location.get("is_oa") is True)
    pdfs = {}
    for location in locations:
        url = public_url(location.get("pdf_url"))
        if url and not _is_pmc_article_url(url):
            pdfs.setdefault(url, Source(url, version=OPENALEX_VERSIONS.get(location.get("version"), "unknown")))
    page = next((url for location in locations if (url := public_url(location.get("landing_page_url")))), "")
    fallback = page or next(iter(pdfs), "") or public_url(access.get("oa_url"))
    if not fallback and doi:
        fallback = f"https://doi.org/{quote(doi, safe='/')}"
    sources = tuple(pdfs.values()) if access.get("oa_status") in AUTO_DOWNLOAD_STATUSES else ()
    return Access("yes", fallback, sources)


def _doi_key(value):
    if not isinstance(value, str):
        return ""
    value = re.sub(r"^(doi:|https?://(?:dx\.)?doi\.org/)", "", value.strip(), flags=re.IGNORECASE)
    return unquote(value).lower()


def _pmcid_key(value):
    if not isinstance(value, str):
        return ""
    match = re.fullmatch(r"(?:PMC)?([0-9]+)", value.strip().rstrip("/").rsplit("/", 1)[-1], re.IGNORECASE)
    return f"PMC{match[1]}" if match else ""


def find_openalex(identifiers, timeout, *, field="doi", api_key=None, direct=True, stopped=None):
    """Look up one batch of identifiers of the same type in OpenAlex."""
    if not 1 <= len(identifiers) <= OPENALEX_BATCH_SIZE:
        raise ValueError(f"OpenAlex batches must contain 1 to {OPENALEX_BATCH_SIZE} identifiers.")
    if field not in {"doi", "pmcid"}:
        raise ValueError("OpenAlex lookup field must be doi or pmcid.")
    normalize = _doi_key if field == "doi" else _pmcid_key
    requested = {identifier: normalize(identifier) for identifier in identifiers}
    # Quotes protect separators such as commas and plus signs inside a DOI.
    values = "|".join(json.dumps(key, ensure_ascii=False) for key in dict.fromkeys(requested.values()))
    filter_name = "doi" if field == "doi" else "ids.pmcid"
    parameters = {"filter": f"{filter_name}:{values}", "per_page": OPENALEX_BATCH_SIZE,
                  "select": "doi,ids,open_access,best_oa_location,locations"}
    if api_key:
        parameters["api_key"] = api_key
    data = _json(f"{OPENALEX_WORKS}?{urlencode(parameters)}", timeout, stopped, direct=direct)
    works = data.get("results")
    if not isinstance(works, list):
        raise ValueError("OpenAlex response is missing the works list.")

    exact, aliases = {}, {}
    for work in works:
        if not isinstance(work, dict):
            continue
        identifier = work.get("doi") if field == "doi" else (work.get("ids") or {}).get("pmcid")
        if key := normalize(identifier):
            exact.setdefault(key, work)
        if field == "doi":
            for location in work.get("locations") or []:
                if isinstance(location, dict) and (key := _doi_key(location.get("doi"))):
                    aliases.setdefault(key, work)
    results = {}
    for identifier, key in requested.items():
        work = exact.get(key) or aliases.get(key) or {}
        doi = key if field == "doi" else _doi_key(work.get("doi"))
        results[identifier] = _openalex_access(work, doi)
    return results
