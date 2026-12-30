"""Probe free PDF sources and download full files only on explicit selection."""
import re
from xml.etree import ElementTree as ET

import providers
from providers import ApiError, BudgetError
from . import LitSearch, REST, PMC_TIMEOUT, public_pdf, sources

ELINK = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/elink.fcgi"


def json_get(name, url, params, timeout=(10, 30)):
    return providers.parse(providers.request(name, "GET", url, params=params, timeout=timeout, allow_redirects=False))


def preprint(p):
    doi = p.get("doi", "").lower()
    return (p.get("preprint") or doi.startswith("10.48550/arxiv.")
            or bool(re.match(r"10\.(?:1101|64898)/\d", doi)))


def discoverable(p):
    return any(p.get(k) for k in ("pmcid", "pmid", "doi", "s2_pdf", "pdf_hint_url", "epmc_links",
                                  "oa_pdf_url")) or bool(p.get("s2_id") and sources.s2_key())


def epmc_lookup(doi, *, timeout=PMC_TIMEOUT):
    if not re.fullmatch(r"10\.\d{4,9}/[-a-z0-9._;()/+:]+", doi):
        return {}
    data = json_get("Europe PMC", REST + "/search", {"query": f'DOI:"{doi}"', "format": "json",
                    "resultType": "core", "pageSize": 3}, timeout)
    for row in data["resultList"]["result"]:
        if sources.doi(row.get("doi")) == doi:
            return row
    return {}


def pubmed_links(pmid, *, timeout=(10, 30)):
    if not re.fullmatch(r"\d{1,12}", pmid):
        return []
    with providers.request("PubMed", "GET", ELINK, allow_redirects=False, timeout=timeout,
                           params=dict(dbfrom="pubmed", id=pmid, cmd="llinks", retmode="xml")) as response:
        root = ET.fromstring(response.content)
    urls = []
    for item in root.findall(".//ObjUrl"):
        attrs = " ".join(a.text or "" for a in item.findall(".//Attribute")).lower()
        url = item.findtext("Url") or ""
        if (item.findtext("Category") == "Full Text Sources" and ("free" in attrs or "open access" in attrs)
                and "subscription" not in attrs and url.startswith("https://")):
            urls.append(url)
    return urls[:3]


def rxiv_url(server, doi, *, timeout=(10, 30)):
    if not re.fullmatch(r"10\.(?:1101|64898)/[\d.]+", doi):
        return ""
    data = json_get(server, f"https://api.biorxiv.org/details/{server}/{doi}", {}, timeout)
    versions = [int(row["version"]) for row in data.get("collection", [])
                if sources.doi(row.get("doi")) == doi and str(row.get("version")).isdigit()
                and (row.get("server") or server).lower() == server]
    if versions:
        return f"https://www.{server}.org/content/{doi}v{max(versions)}.full.pdf"
    return ""


def scholar_ref(p):
    if p.get("doi"):
        return "DOI:" + p["doi"]
    if p.get("s2_id"):
        return p["s2_id"]
    if p.get("pmid"):
        return "PMID:" + p["pmid"]


def semantic_links(refs, **opts):
    """Resolve only missing links, with exact identifier checks before caching."""
    response = providers.request("Semantic Scholar", "POST", sources.S2 + "/batch",
                                 params={"fields": "openAccessPdf,externalIds"}, json={"ids": refs},
                                 headers={"x-api-key": sources.s2_key()}, timeout=(30, 30),
                                 allow_redirects=False, read_only=True, **opts)
    rows = providers.parse(response)
    if not isinstance(rows, list) or len(rows) != len(refs):
        raise ApiError("Semantic Scholar 全文链接批次格式异常")
    links = {}
    for ref, row in zip(refs, rows):
        if row is None:
            links[ref] = {}
            continue
        if not isinstance(row, dict) or not isinstance(row.get("externalIds") or {}, dict):
            continue
        ids = row.get("externalIds") or {}
        if ref.startswith("DOI:"):
            match = sources.doi(ids.get("DOI")) == ref[4:]
        elif ref.startswith("PMID:"):
            match = str(ids.get("PubMed")) == ref[5:]
        else:
            match = row.get("paperId") == ref
        if not match:
            continue
        info = {}
        pdf = row.get("openAccessPdf")
        if isinstance(pdf, dict) and isinstance(pdf.get("url"), str):
            info["s2_pdf"] = pdf["url"].strip()
        pmc = str(ids.get("PubMedCentral") or "").removeprefix("PMC")
        if pmc.isdigit():
            info["pmcid"] = "PMC" + pmc
        links[ref] = info
    return links


class Resolver:
    lookup_options = {}

    def __init__(self, log, max_mb, disabled):
        self.log = log
        self.max_mb = max_mb
        self.disabled = disabled
        self.errors = []
        self.visited = set()
        self.tried_pmc = set()
        self.challenged = set()

    def retry_progress(self, _message):
        self.log("正在重试当前来源…")

    def lookup(self, label, call):
        if label in self.disabled:
            self.errors.append(f"{label} 本批暂停")
            return None
        try:
            return providers.retry_read(call, log=self.retry_progress)
        except ApiError as exc:
            if "HTTP 404" not in str(exc):
                self.errors.append(f"{label} {exc}")
            if any(f"HTTP {code}" in str(exc) for code in (401, 429)):
                self.disabled.add(label)
        except (KeyError, ValueError, TypeError, IndexError, AttributeError, ET.ParseError):
            self.errors.append(f"{label} 返回格式异常")
        return None

    def pdf(self, name, url):
        if not isinstance(url, str) or not url or url in self.visited:
            return None
        self.visited.add(url)
        if not self.challenged:
            self.log(f"尝试 {name} PDF")
        try:
            providers.retry_read(lambda: public_pdf.fetch(url, self.target, self.max_mb), log=self.retry_progress)
            return name
        except ApiError as exc:
            if isinstance(exc, providers.BrowserChallenge):
                if exc.host in self.challenged:
                    return None
                self.challenged.add(exc.host)
            self.errors.append(f"{name} {exc}")
            if isinstance(exc, providers.BrowserChallenge) or "HTTP 403" in str(exc):
                self.log("当前来源受限，正在尝试其他来源…")
            else:
                self.log("当前来源未取得 PDF，正在尝试其他来源…")

    def pmc(self, pmcid):
        if not pmcid or pmcid in self.tried_pmc:
            return None
        self.tried_pmc.add(pmcid)
        try:
            LitSearch.download(pmcid, self.target, self.max_mb, log=self.retry_progress)
            return "ChemCrow · PMC"
        except ApiError as exc:
            self.errors.append(str(exc))
            self.log("PMC 归档未取得 PDF，正在尝试其他来源…")

    def native(self, p):
        doi = p.get("doi", "")
        if re.fullmatch(r"10\.(?:1101|64898)/[\d.]+", doi):
            servers = ["bioRxiv", "medRxiv"]
            if "medrxiv" in (p.get("journal") or "").lower():
                servers.reverse()
            for server in servers:
                link = self.lookup(server, lambda: rxiv_url(server.lower(), doi, **self.lookup_options))
                if link:
                    origin = self.pdf(server + " · 预印本", link)
                    if origin:
                        return origin

    def discover(self, p):
        doi = p.get("doi", "")
        pmid = p.get("pmid") or ""
        # Even when the archive failed, the DOI may point to another open copy.
        if doi:
            row = self.lookup("Europe PMC", lambda: epmc_lookup(doi, **self.lookup_options)) or {}
            pmid = pmid or str(row.get("pmid") or "")
            origin = self.pmc(row.get("pmcid"))
            if origin:
                return origin
            for item in (row.get("fullTextUrlList") or {}).get("fullTextUrl") or []:
                if isinstance(item, dict) and item.get("availabilityCode") in ("OA", "F") and item.get("documentStyle") == "pdf":
                    origin = self.pdf("Europe PMC", item.get("url"))
                    if origin:
                        return origin
        if pmid:
            for url in self.lookup("PubMed", lambda: pubmed_links(pmid, **self.lookup_options)) or []:
                origin = self.pdf("PubMed · 开放全文", url)
                if origin:
                    return origin

    def known(self, p):
        for label, url in ((p.get("pdf_hint") or "开放全文", p.get("pdf_hint_url")),
                           ("Semantic Scholar · 开放全文", p.get("s2_pdf"))):
            origin = self.pdf(label, url)
            if origin:
                return origin
        for url in p.get("epmc_links", []):
            origin = self.pdf("Europe PMC", url)
            if origin:
                return origin
        return self.pdf("OpenAlex · 开放链接", p.get("oa_pdf_url")) or self.pmc(p.get("pmcid"))

    def free(self, p):
        origin = self.known(p)
        if origin:
            return origin
        for resolve in (self.native, self.discover):
            try:
                origin = resolve(p)
                if origin:
                    return origin
            except (KeyError, ValueError, TypeError, AttributeError):
                self.errors.append("全文链接格式异常")

    def download(self, p, openalex):
        # Only newly supplied links can run here. visited/tried_pmc span both phases.
        origin = self.known(p)
        if origin:
            return origin
        # Both DOI resolution and PDF retrieval consume OpenAlex budget.
        can_lookup = p.get("doi") and not p.get("openalex_id") and not p["id"].startswith("W")
        if p.get("available") or can_lookup:
            self.log("免费渠道未取得 PDF，尝试 OpenAlex")
            try:
                return openalex()
            except (ApiError, BudgetError) as exc:
                self.errors.append(str(exc))
        if self.errors:
            raise ApiError("；".join(dict.fromkeys(self.errors)))
        raise ApiError("未找到公开 PDF，保留题录")


class Availability(Resolver):
    """Reuse the download adapters without saving files or retrying slow links."""
    lookup_options = {"timeout": (10, 12)}

    def __init__(self, max_mb):
        super().__init__(lambda _: None, max_mb, set())

    def lookup(self, label, call):
        try:
            return call()
        except (ApiError, KeyError, ValueError, TypeError, IndexError, AttributeError, ET.ParseError):
            return None

    def pmc(self, pmcid):
        if not pmcid or pmcid in self.tried_pmc:
            return None
        self.tried_pmc.add(pmcid)
        if self.lookup("PMC", lambda: LitSearch.archive_pdf(pmcid, probe=True)):
            return dict(pdf_hint="PMC", pmcid=pmcid, pmc_pdf=True)

    def pdf(self, name, url):
        if not isinstance(url, str) or not url or url in self.visited:
            return None
        self.visited.add(url)
        try:
            public_pdf.fetch(url, None, self.max_mb, probe=True)
        except ApiError:
            return None
        return dict(pdf_hint=name, pdf_hint_url=url)

    def check(self, p):
        return self.free(p)
