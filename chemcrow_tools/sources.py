"""Independent metadata adapters. None of these calls retrieve files."""
import html
import os
import re
import threading
from contextlib import nullcontext
from hashlib import sha256

import providers
from providers import ApiError
from .titles import title_fields

NAMES = {"europepmc": "Europe PMC", "semantic_scholar": "Semantic Scholar"}
S2 = "https://api.semanticscholar.org/graph/v1/paper"


class SearchNetwork:
    """One shared policy per search. Never change process-wide proxy settings."""
    def __init__(self, log=None):
        self.log = log
        self.proxy = os.getenv("SEARCH_HTTPS_PROXY", "").strip()
        self.serial = threading.Event()
        self.lock = threading.Lock()
        self.defer_retries = False
        self.proxy_routes = set()

    def read(self, name, fetch):
        via_proxy = self.defer_retries and name in self.proxy_routes

        def attempt():
            nonlocal via_proxy
            # Let existing first attempts finish. Queue retries and subsequent pages.
            with self.lock if self.serial.is_set() else nullcontext():
                opts = {"proxies": {"https": self.proxy}} if via_proxy else {}
                try:
                    return fetch(**opts)
                except providers.TransportError:
                    self.serial.set()
                    if self.proxy:
                        via_proxy = not via_proxy
                        if self.defer_retries:
                            if via_proxy:
                                self.proxy_routes.add(name)
                            else:
                                self.proxy_routes.discard(name)
                    raise

        def report(message):
            if self.log:
                prefix = "逐路重试 · " if self.serial.is_set() else ""
                self.log(prefix + message)

        return attempt() if self.defer_retries else providers.retry_read(attempt, log=report)


def clean(text):
    return " ".join(html.unescape(re.sub("<[^>]*>", " ", str(text or ""))).split())


def doi(text):
    value = re.sub(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", "", str(text or "").strip().lower())
    # Some legacy Wiley SICI suffixes end in a literal '#', escaped as %23 in URLs.
    return value if re.fullmatch(r"10\.\d{1,9}/[^\s?#\\]{1,300}#?", value) else ""


def identifier(kind, value):
    # Safe stable filenames and short, opaque identifiers for the screening prompt.
    return "L" + str(int(sha256(f"{kind}:{value}".encode()).hexdigest()[:15], 16))


def record(kind, key, title, abstract, year, journal, authors, raw_doi, date, *, exact=False, **extra):
    fields, abstract = title_fields(title), clean(abstract)
    year = int(year) if re.fullmatch(r"\d{4}", str(year)) else None
    if not fields["title"] or not key or (not exact and (not abstract or year is None)):
        return None
    return dict(id=identifier(kind, key), **fields, abstract=abstract, year=year,
                journal=clean(journal), authors=[clean(a) for a in authors if a], doi=doi(raw_doi),
                date=date, available=False, **extra)


def s2_key():
    return os.getenv("SEMANTIC_SCHOLAR_API_KEY", "").strip()


def s2_get(path, params, **opts):
    key = s2_key()
    if not key:
        raise ApiError("Semantic Scholar 未配置密钥，已暂停")
    return providers.parse(providers.request("Semantic Scholar", "GET", S2 + path, params=params,
        headers={"x-api-key": key}, timeout=(30, 30), allow_redirects=False, **opts))


def s2_row(row, *, exact=False):
    refs = row.get("externalIds") or {}
    types = row.get("publicationTypes") or []
    key = row.get("paperId") or ""
    if not re.fullmatch("[a-fA-F0-9]{40}", key) or any("retract" in t.lower() for t in types):
        return None
    pmcid = re.sub("^PMC", "", str(refs.get("PubMedCentral") or ""))
    pmid = str(refs.get("PubMed") or "")
    pdf = row.get("openAccessPdf")
    url = pdf.get("url") if isinstance(pdf, dict) else None
    return record("s2", key, row.get("title"), row.get("abstract"), row.get("year"), row.get("venue"),
                  [a.get("name") for a in row.get("authors") or []], refs.get("DOI"), row.get("publicationDate"),
                  exact=exact, s2_id=key, s2_pdf=url if isinstance(url, str) else "",
                  pmcid="PMC"+pmcid if pmcid.isdigit() else "", pmid=pmid if pmid.isdigit() else "",
                  preprint="Preprint" in types or (bool(refs.get("ArXiv")) and not row.get("venue")))


S2_FIELDS = "title,year,abstract,authors,venue,publicationDate,externalIds,publicationTypes,openAccessPdf"


def semantic_scholar(query, size, offset, years, **opts):
    params = dict(query=query, limit=size, offset=offset, fields=S2_FIELDS)
    if years:
        params["year"] = f"{years[0] or ''}-{years[1]}"
    data = s2_get("/search", params, **opts)
    rows = data["data"]
    nxt = data.get("next")
    return [s2_row(r) for r in rows], nxt if isinstance(nxt, int) and offset < nxt < 1000 else None


def page(source, query, size, offset, years, log, *, network=None):
    if source != "semantic_scholar":
        raise ApiError("不支持该检索渠道")
    try:
        net = network or SearchNetwork(log)
        items, nxt = net.read(NAMES[source], lambda **opts: semantic_scholar(query, size, offset, years, **opts))
        return [item for item in items if item], nxt
    except (TypeError, KeyError, ValueError, AttributeError, IndexError):
        raise ApiError(f"{NAMES[source]} 题录格式异常") from None
