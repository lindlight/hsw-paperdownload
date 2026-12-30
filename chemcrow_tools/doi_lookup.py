"""Exact identifier lookups. No topic expansion, abstract screening or file requests."""
import re
from urllib.parse import unquote

import providers
from . import PMC_TIMEOUT, REST, normalize, sources

NAMES = {"openalex_doi": "OpenAlex DOI", **sources.NAMES}
PREFIX = r"(?:(?:https?://)?(?:dx\.)?doi\.org/|doi\s*[:：]\s*)?"
TOKEN = re.compile(r"(?<![a-z0-9])" + PREFIX + r"""(10\.\d+(?:/|%2f)[^\s，；、。！？：”“‘’（）【】"\\\u4e00-\u9fff]*)""", re.I)


def parse(question):
    # A seed paper in a request for *other* papers is still a topic search.
    if re.search(r"相似|类似|引用了|施引|参考文献|相关推荐|相关的?论文|相关的?文献|"
                 r"\b(?:similar to|related to|citing|cited by|references of)\b", question, re.I):
        return None
    text = re.sub(r"[,;|](?=" + PREFIX + r"10\.\d+(?:/|%2f))", " ", question, flags=re.I)
    valid, invalid = [], []
    for raw in TOKEN.findall(text):
        value = unquote(re.split(r"[?#]", raw, 1)[0]).rstrip(".,;:'”’")
        for start, end in (("(", ")"), ("[", "]"), ("<", ">")):
            while value.endswith(end) and value.count(end) > value.count(start):
                value = value[:-1]
        doi = sources.doi(value)
        if doi and re.fullmatch(r'10\.\d{4,9}/[^\x00-\x1f"]+', doi):
            valid.append(doi)
        else:
            invalid.append(raw)
    if not valid and not invalid:
        return None
    unique = list(dict.fromkeys(valid))
    return dict(mode="doi", dois=unique, count=len(unique), duplicates=len(valid)-len(unique),
                invalid=list(dict.fromkeys(invalid)))


def groups(dois):
    # Bound URL size even when several long publisher identifiers are supplied.
    batch, size = [], 0
    for doi in dois:
        cost = len(doi.encode()) * 3 + 50
        if batch and (len(batch) >= 20 or size + cost > 3600):
            yield batch
            batch, size = [], 0
        batch.append(doi)
        size += cost
    if batch:
        yield batch


def europe(dois, **opts):
    query = " OR ".join(f'DOI:"{doi}"' for doi in dois)
    params = dict(query=query, format="json", resultType="core", pageSize=100)
    data = providers.parse(providers.request("Europe PMC", "GET", REST + "/search",
                          params=params, timeout=PMC_TIMEOUT, allow_redirects=False, **opts))
    rows = data["resultList"]["result"]
    if not isinstance(rows, list):
        raise ValueError
    return [normalize(r, exact=True) for r in rows]


def scholar(dois, **opts):
    sources.pause("s2", 1.1)
    response = providers.request("Semantic Scholar", "POST", sources.S2 + "/batch",
                                 params={"fields": sources.S2_FIELDS},
                                 json={"ids": ["DOI:" + doi for doi in dois]},
                                 headers={"x-api-key": sources.s2_key()}, timeout=(30, 30),
                                 allow_redirects=False, read_only=True, **opts)
    rows = providers.parse(response)
    if not isinstance(rows, list) or len(rows) != len(dois):
        raise ValueError
    return [sources.s2_row(r, exact=True) for r in rows if r is not None]


def lookup(lib, route, dois):
    try:
        if route == "openalex_doi":
            parts = [f'"{d}"' if re.search(r"[,|!+]", d) else "https://doi.org/" + d for d in dois]
            rows = lib.openalex_read(providers.works, {"filter": "doi:" + "|".join(parts), "per_page": 100})
        else:
            fetch = {"europepmc": europe, "semantic_scholar": scholar}[route]
            rows = lib.network.read(NAMES[route], lambda **opts: fetch(dois, **opts))
        # Never infer a match from position, title or a fuzzy search result.
        return [p for p in rows if p and sources.doi(p["doi"]) in dois]
    except (ValueError, TypeError, AttributeError, IndexError, KeyError):
        raise providers.ApiError(f"{NAMES[route]} 题录格式异常") from None
