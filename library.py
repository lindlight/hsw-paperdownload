import json
import tempfile
import re
import sqlite3
import threading
import unicodedata
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import closing
from datetime import date, datetime, timedelta
from math import ceil
from pathlib import Path

import providers
import chemcrow_tools as cc
from chemcrow_tools import LitSearch, sources, fulltext, doi_lookup, retention
from chemcrow_tools.catalog import Catalog, reference
from chemcrow_tools.titles import title_fields
from providers import ApiError, BudgetError
from settings import DATA, digest

TOPIC_BACKOFF = (3, 8, 15)

SCHEMA = """
CREATE TABLE IF NOT EXISTS records(
 id TEXT PRIMARY KEY, doi TEXT, stage TEXT NOT NULL, paper TEXT, sources TEXT,
 version TEXT, reason TEXT, evidence TEXT, pdf TEXT, error TEXT, manual INTEGER DEFAULT 0
);
CREATE UNIQUE INDEX IF NOT EXISTS unique_doi ON records(doi) WHERE doi <> '';
CREATE TABLE IF NOT EXISTS state(name TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS history(time TEXT, action TEXT, detail TEXT);
"""


def dumps(obj):
    return json.dumps(obj, ensure_ascii=False)


def today():
    return date.today().isoformat()


def reusable_search(summary):
    """A web search is reusable only after every retrieval channel has finished."""
    if not isinstance(summary, dict) or not summary:
        return False
    if summary.get("interrupted") or summary.get("failed_routes") or summary.get("doi_errors"):
        return False
    # Older histories stored channel failures only as text. PDF checks are independent.
    status = summary.get("status", "")
    return isinstance(status, str) and not any(marker in status for marker in (
        "检索未完成", "未完成查询", "后台补查已停止"))


def reusable_history(db, *, web=True):
    row = db.execute("SELECT value FROM state WHERE name='summary'").fetchone()
    # The original command-line library can contain records without a web summary.
    return reusable_search(json.loads(row[0])) if row else not web


def chinese_count(value):
    if value.isdecimal():
        return int(value)
    digits = "零一二三四五六七八九"
    units = {"十": 10, "百": 100, "千": 1000}
    total = digit = 0
    for char in value.replace("两", "二").replace("〇", "零"):
        if char in units:
            total += (digit or 1) * units[char]
            digit = 0
        else:
            digit = digits.index(char)
    return total + digit


def requested_counts(question, plan):
    # Explicit 篇 counts take precedence over model guesses for simple requests.
    text = unicodedata.normalize("NFKC", question)
    matches = list(re.finditer(r"(\d+|[零〇一二两三四五六七八九十百千]+)\s*篇", text))
    count = plan.get("count", 0)
    pool = plan.get("candidate_count", 0)
    if len(matches) == 1 and not pool:
        count = chinese_count(matches[0][1])
    elif len(matches) == 2:
        first, second = (chinese_count(m[1]) for m in matches)
        between = text[matches[0].end():matches[1].start()]
        if re.search(r"挑|选|最后|最终|返回|推荐|精选|筛出|保留", between):
            pool, count = first, second
    if pool and count > pool:
        raise ValueError("要求返回的篇数超过候选数量，请调整需求")
    return count, pool


def verify_decision(item, abstract):
    if not item:
        return "review", "模型未返回唯一判断", ""
    decision = item.get("decision")
    reason = item.get("reason")
    quote = item.get("evidence")
    if decision not in ("include", "exclude", "review") or not isinstance(reason, str) or not reason.strip():
        return "review", "模型判断格式不完整", ""
    if not isinstance(quote, str) or len(quote.strip()) < 8 or quote.strip() not in abstract:
        return "review", "摘要引文未通过逐字核对，请人工判断", ""
    return decision, reason, quote.strip()


class Library:
    def __init__(self, cfg, root=DATA, log=print):
        self.cfg = cfg
        self.research = cfg["research"]
        self.search = cfg["search"]
        self.chem = cfg["chemcrow"]
        self.multi_source = cfg.get("fulltext", {}).get("multi_source", True)
        self.network = sources.SearchNetwork(log)
        self.literature = LitSearch(cfg["model"], log=log, network=self.network)
        self.failed_routes = set()
        self.deferred = {}
        self.route_warnings = {}
        self.target_warnings = []
        self.recovery_cancel = None
        self.new_includes = []
        self.limits = cfg["limits"]
        self.log = log
        self.warnings = []
        self.paused_providers = set()
        self.scholar_checked = set()
        self.version = digest([self.research, cfg["model"], providers.SCREEN])
        self.plan_key = "plan:" + digest([self.research, cfg["model"], providers.PLAN])
        self.window_key = "last:" + digest([self.version, {k: v for k, v in self.search.items() if k != "default_count"}])
        self.folder = Path(root) / digest(self.research["name"].strip())[:16]
        self.pdf_dir = self.folder / "pdf"
        self.pdf_dir.mkdir(parents=True, exist_ok=True)
        self.catalog = Catalog(root, cfg.get("owner", ""))
        self.db = sqlite3.connect(self.folder / "library.sqlite", timeout=10)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        profile = "public" if cfg.get("owner") else "local"
        self.link_days = cfg["cache"][profile]["link_days"]
        link_check = [today(), self.link_days]
        if self.link_days and self.get("link_check") != link_check:
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                retention.sweep_links(self.db, self.link_days, link_check[0])
                self.db.execute("INSERT OR REPLACE INTO state VALUES('link_check',?)", (dumps(link_check),))
        self.usage_lock = threading.RLock()
        self.usage = sqlite3.connect(Path(root) / "usage.sqlite", timeout=10, check_same_thread=False)
        self.workers = ThreadPoolExecutor(max_workers=3)
        self.usage.execute("CREATE TABLE IF NOT EXISTS usage(day TEXT PRIMARY KEY, n INTEGER)")
        self.counts = dict(rounds=0, openalex=0, model=0, chemcrow=0, chemcrow_hits=0,
                           source_hits={}, downloads=0, new=0, include=0, review=0, exclude=0, saved=0, failed=0)
        self.budget = {key: self.limits[field] for key, field in (
            ("rounds", "max_rounds"), ("openalex", "openalex_per_run"), ("model", "model_per_run")
        ) if self.limits[field] != "auto"}

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.workers.shutdown()
        self.catalog.close()
        self.db.close()
        self.usage.close()

    def get(self, name):
        row = self.db.execute("SELECT value FROM state WHERE name=?", (name,)).fetchone()
        return json.loads(row[0]) if row else None

    def put(self, name, value):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO state VALUES(?,?)", (name, dumps(value)))

    def used(self):
        with self.usage_lock:
            row = self.usage.execute("SELECT n FROM usage WHERE day=?", (today(),)).fetchone()
            return row[0] if row else 0

    def limit(self, name, automatic):
        value = self.limits[name]
        return automatic if value == "auto" else value

    def reserve(self, service):
        with self.usage_lock:
            self._reserve(service)

    def _reserve(self, service):
        cap = self.limit(service + "_per_run", float("inf"))
        if self.counts[service] >= cap:
            raise BudgetError(f"{service} 本次请求已达上限")
        if service == "openalex":
            with self.usage:
                self.usage.execute("BEGIN IMMEDIATE")
                if self.used() >= self.limit("openalex_per_day", float("inf")):
                    raise BudgetError("本项目今日 OpenAlex 请求已达上限")
                self.usage.execute("INSERT INTO usage VALUES(?,1) ON CONFLICT(day) DO UPDATE SET n=n+1", (today(),))
        elif service == "model" and self.limits.get("model_per_day", "auto") != "auto":
            with self.usage:
                self.usage.execute("BEGIN IMMEDIATE")
                self.usage.execute("CREATE TABLE IF NOT EXISTS model_usage(day TEXT PRIMARY KEY, n INTEGER)")
                day = today()
                row = self.usage.execute("SELECT n FROM model_usage WHERE day=?", (day,)).fetchone()
                if (row[0] if row else 0) >= self.limits["model_per_day"]:
                    raise BudgetError("本项目今日模型请求已达上限")
                self.usage.execute("INSERT INTO model_usage VALUES(?,1) ON CONFLICT(day) DO UPDATE SET n=n+1", (day,))
        self.counts[service] += 1

    def openalex_available(self):
        return (self.counts["openalex"] < self.limit("openalex_per_run", float("inf"))
                and self.used() < self.limit("openalex_per_day", float("inf")))

    def openalex_read(self, operation, *args):
        def fetch():
            providers.pacer.check_cooldown("api.openalex.org")
            self.reserve("openalex")
            return operation(*args)

        if self.network.defer_retries:
            return fetch()
        return providers.retry_read(fetch, log=self.log, can_retry=self.openalex_available)

    def call_model(self, operation, *, keep=0):
        def attempt():
            providers.pacer.check_cooldown("model")
            self.reserve("model")
            return operation()

        def allowed():
            return self.counts["model"] + keep < self.limit("model_per_run", float("inf"))

        # A timeout may follow a billed completion. Only repeat an explicit rejection.
        return providers.retry_read(attempt, log=self.log, can_retry=allowed, retry_on=providers.RateLimited)

    def model_result(self, prompt, data):
        # Query storage identifiers are local metadata, not part of the model input.
        if self.research["name"].startswith("检索 · "):
            if prompt == providers.PLAN:
                data = dict(data, name="文献检索")
            else:
                data = dict(data, criteria=dict(data["criteria"], name="文献检索"))
        planning = prompt == providers.PLAN
        stage = "生成检索式" if planning else "摘要精筛"
        recovery = "可点击「检索文献」重试" if planning else "已保留候选，可继续筛选"
        try:
            return self.call_model(lambda: providers.chat(self.cfg["model"], prompt, data))
        except providers.ModelOutputError as exc:
            if self.counts["model"] >= self.limit("model_per_run", float("inf")):
                raise ApiError(f"{stage}失败（{exc}），已达本次模型调用上限。{recovery}") from None
            self.log(f"{stage}时{exc}，正在重试一次…")
        try:
            return self.call_model(lambda: providers.chat(self.cfg["model"], prompt, data, retry=True))
        except providers.ModelOutputError as exc:
            raise ApiError(f"{stage}失败（重试后{exc}）。{recovery}") from None

    def plan(self):
        plan = self.get(self.plan_key)
        generated = plan is None
        if generated:
            self.log("扩展专业术语，生成检索式")
            plan = self.model_result(providers.PLAN, dict(self.research, current_year=date.today().year))
            for field in ("year_from", "year_to", "count", "candidate_count"):
                if type(plan.get(field)) is not int or plan[field] < 0:
                    plan[field] = 0
            if plan["year_from"] > (plan["year_to"] or date.today().year):
                raise ApiError("年份范围无效，请在需求中写明起止年份")
            plan["count"], plan["candidate_count"] = requested_counts(self.research["question"], plan)
        text = plan["semantic"].strip()
        limit = providers.SEMANTIC_MAX_CHARS
        if len(text) > limit:
            # Prefer a complete final word, even for previously cached descriptions.
            boundary = text.rfind(" ", 0, limit + 1)
            text = text[:boundary if boundary > 0 else limit].rstrip()
        if generated or text != plan["semantic"]:
            plan["semantic"] = text
            self.put(self.plan_key, plan)
        return plan

    def ingest(self, paper, source, *, merge_only=False):
        retention.expire_links(paper, self.link_days, today())
        if "s2_pdf" in paper and source.get("route") == "semantic_scholar":
            paper["s2_checked_day"] = today()
        if not paper.get("title_parts"):
            paper.update(title_fields(paper["title"]))
        if paper["doi"]:
            paper["doi"] = sources.doi(paper["doi"])
        row = self.db.execute("SELECT * FROM records WHERE id=? OR (doi<>'' AND doi=?) ORDER BY id=? DESC LIMIT 1",
                              (paper["id"], paper["doi"], paper["id"])).fetchone()
        if row and row["stage"] == "exclude" and (row["manual"] or row["version"] == self.version):
            return
        if row and row["paper"]:
            hits = json.loads(row["sources"])
            if source not in hits:
                hits.append(source)
            old = json.loads(row["paper"])
            if not old["abstract"] and paper["abstract"]:
                old["abstract"] = paper["abstract"]
            status = row["pdf"]
            for attr in ("pmcid", "pmid", "s2_id", "epmc_ref", "pmc_pdf", "preprint", "oa_pdf_url"):
                if paper.get(attr) and not old.get(attr):
                    old[attr] = paper[attr]
            if paper.get("s2_pdf") or ("s2_pdf" in paper and not old.get("s2_pdf")):
                old["s2_pdf"] = paper["s2_pdf"]
            if paper.get("s2_checked_day"):
                old["s2_checked_day"] = paper["s2_checked_day"]
            if paper.get("epmc_links"):
                old["epmc_links"] = paper["epmc_links"]
            for key, day in paper.get("link_dates", {}).items():
                if paper.get(key) and old.get(key) == paper[key]:
                    old.setdefault("link_dates", {})[key] = day
            if old.get("pmc_pdf") and status == "missing":
                status = "ready"
            if paper["id"].startswith("W") and not old["id"].startswith("W"):
                old["openalex_id"] = paper["id"]
            if paper["available"] and paper["id"] in (old["id"], old.get("openalex_id")):
                old["available"] = True
                if status == "missing":
                    status = "ready"
            self.db.execute("UPDATE records SET sources=?,paper=?,pdf=? WHERE id=?",
                            (dumps(hits), dumps(old), status, row["id"]))
            return
        if merge_only:
            return
        if row:
            self.db.execute("DELETE FROM records WHERE id=?", (row["id"],))
        self.db.execute("""INSERT INTO records(id,doi,stage,paper,sources,version,pdf)
                           VALUES(?,?,'pending',?,?,?,?)""",
                        (paper["id"], paper["doi"], dumps(paper), dumps([source]), self.version,
                         "ready" if paper["available"] or paper.get("pmc_pdf") or paper.get("pdf_hint") else "missing"))
        self.counts["new"] += 1
        return not row

    def totals(self):
        row = self.db.execute("""SELECT COUNT(*), COUNT(*) FILTER (WHERE stage='include'),
                              COUNT(*) FILTER (WHERE stage='pending') FROM records""").fetchone()
        return tuple(row)

    def store_round(self, batches, since, years, pool, pages, cursor_key):
        # Alternate sources for small pools and keep duplicate download options even at the cap.
        total = self.totals()[0]
        with self.db:
            for i in range(max((len(rows) for rows, _ in batches), default=0)):
                for rows, source in batches:
                    if i >= len(rows):
                        continue
                    paper = rows[i]
                    if years and (not paper.get("year") or not years[0] <= paper["year"] <= years[1]):
                        continue
                    if since and paper["date"] and paper["date"] < since.isoformat():
                        continue
                    if self.ingest(paper, source, merge_only=bool(pool and total >= pool)):
                        total += 1
            if cursor_key:
                self.db.execute("INSERT OR REPLACE INTO state VALUES(?,?)", (cursor_key, dumps(pages)))
        return total

    def literature_query(self, pages):
        search = pages.get("lit_query")
        if search:
            return search
        if self.counts["model"] + 1 >= self.limit("model_per_run", float("inf")):
            raise BudgetError("预留模型调用用于摘要精筛")
        try:
            search = self.call_model(lambda: cc.scholar2result_llm(self.cfg["model"], self.research["question"]), keep=1)
        except providers.ModelOutputError:
            # Reuse the model's topic expansion without an unbudgeted third call.
            terms = (self.get(self.plan_key) or {}).get("terms", [])
            fallback = next((s.strip() for s in terms if re.fullmatch(r"[A-Za-z0-9 +./-]{3,100}", s)
                             and len(s.split()) >= 2), None)
            if not fallback:
                raise
            self.warnings.append("ChemCrow 独立检索词格式异常，已复用检索方案中的英文术语")
            search = fallback
        pages["lit_query"] = search
        return search

    def doi_routes(self):
        routes = []
        if self.chem["enabled"]:
            routes.extend(s for s in self.chem["sources"] if s != "semantic_scholar" or sources.s2_key())
        return routes + ["openalex_doi"]

    def cache_dois(self, dois):
        """Reuse positive matches only, including papers from other visible queries."""
        found = {row[0] for row in self.db.execute("SELECT doi FROM records WHERE stage='include'")}
        remaining = set(dois) - found
        for doi in sorted(remaining):
            stored = self.catalog.find(doi, verify=True)
            if not stored:
                continue
            self.catalog.claim_public(stored)
            paper = json.loads(stored["paper"])
            with self.db:
                self.ingest(paper, {"route": "catalog"})
                row = self.db.execute("SELECT id,stage FROM records WHERE doi=?", (doi,)).fetchone()
                if row and row["stage"] in ("pending", "review"):
                    self.decide(row["id"], "include", "文献库 DOI 精确匹配，已收录全文。")
                    remaining.discard(doi)
        for name in self.cfg.get("doi_cache_names", []):
            if not remaining:
                break
            folder = self.folder.parent / digest(name.strip())[:16]
            path = folder / "library.sqlite"
            if folder == self.folder or not path.is_file():
                continue
            marks = ",".join("?" for _ in remaining)
            try:
                with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
                    db.execute("BEGIN")
                    if not reusable_history(db, web=name.startswith("检索 · ")):
                        continue
                    rows = db.execute(f"""SELECT doi, paper, sources FROM records
                                          WHERE stage <> 'exclude' AND paper IS NOT NULL
                                          AND doi IN ({marks})""", tuple(remaining)).fetchall()
            except (sqlite3.Error, json.JSONDecodeError):
                continue  # An unavailable historical library must not block online lookup.
            for doi, data, hits in rows:
                paper = json.loads(data)
                wid = paper["id"]
                if sources.doi(paper.get("doi")) != doi or not re.fullmatch(r"(?:W|L|PMC)\d+", wid):
                    continue
                paper.pop("score", None)
                paper.pop("pdf_source", None)
                with self.db:
                    self.ingest(paper, {"route": "local"})
                    row = self.db.execute("SELECT id,stage FROM records WHERE doi=?", (doi,)).fetchone()
                    if not row or row["id"] != wid:
                        continue
                    if row["stage"] != "include":
                        self.decide(wid, "include", "历史题录的 DOI 与输入完全匹配，未进行主题评分。")
                    routes = [{"route": "local"}]
                    for hit in json.loads(hits or "[]"):
                        route = {"route": hit.get("route")}
                        if route["route"] and route not in routes:
                            routes.append(route)
                    self.db.execute("UPDATE records SET sources=? WHERE id=?", (dumps(routes), wid))
                    remaining.discard(doi)
        return set(dois) - remaining

    def retrieve_dois(self, targets, retry_routes):
        self.put("targets", targets)
        errors = (self.get("summary") or {}).get("doi_errors", {}) if retry_routes else {}
        self.log("正在查询文献库和历史题录")
        cached = self.cache_dois(targets["dois"])
        online = [d for d in targets["dois"] if d not in cached]
        matched = set(cached)
        self.counts.update(doi_cache_hits=len(cached), doi_free_hits=0, doi_fallback=0)
        def collect(route, pending):
            results = []
            failures = {}
            consecutive = 0
            done = 0
            for group in doi_lookup.groups(pending):
                self.log(f"{doi_lookup.NAMES[route]} 精确查询 DOI · {done + 1}–{done + len(group)} / {len(pending)}")
                try:
                    results.extend(doi_lookup.lookup(self, route, group))
                    consecutive = 0
                except providers.ReadExhausted as exc:
                    # One interrupted batch does not imply that all later DOIs failed.
                    consecutive += 1
                    failures.update(dict.fromkeys(group, str(exc)))
                    if consecutive >= 2:
                        failures.update(dict.fromkeys(pending[done+len(group):], "连续两批连接失败，后续批次待重试"))
                        break
                except (ApiError, BudgetError) as exc:
                    failures.update(dict.fromkeys(pending[done:], str(exc)))
                    break
                done += len(group)
            return results, failures

        # Start both free catalogues together. Only dispatch OpenAlex after merging both.
        tasks = {}
        for route in self.doi_routes():
            if retry_routes and route not in retry_routes:
                continue
            pending = online if not retry_routes else [d for d in online if d in errors.get(route, {})]
            if route == "openalex_doi":
                tasks[route] = pending
            else:
                tasks[route] = (pending, self.workers.submit(collect, route, pending))
        for route, task in tasks.items():
            if route == "openalex_doi":
                pending = [d for d in task if d not in matched]
                self.counts["doi_fallback"] = len(pending)
                rows, errors[route] = collect(route, pending)
            else:
                pending, future = task
                rows, errors[route] = future.result()
                if route == "semantic_scholar":
                    self.scholar_checked.update(d for d in pending if d not in errors[route])
            for paper in rows:
                with self.db:
                    self.ingest(paper, {"route": route})
                    row = self.db.execute("SELECT id,stage FROM records WHERE doi=?", (paper["doi"],)).fetchone()
                    if row and row["stage"] in ("pending", "review"):
                        self.decide(row["id"], "include", "DOI 与输入完全匹配，未进行主题评分。")
                    if row and paper["doi"] not in matched:
                        matched.add(paper["doi"])
                        if route != "openalex_doi":
                            self.counts["doi_free_hits"] += 1
        # Remember successful misses too, including papers subsequently found via OpenAlex.
        with self.db:
            self.db.executemany("""UPDATE records SET paper=json_set(paper,'$.s2_checked_day',?)
                                    WHERE doi=? AND stage='include'""",
                                [(today(), d) for d in self.scholar_checked])
        # A fallback match resolves the DOI, but does not make a failed source successful.
        self.failed_routes = {r for r, failed in errors.items() if failed}
        errors = {r: {d: msg for d, msg in failed.items() if d not in matched}
                  for r, failed in errors.items()}
        errors = {r: failed for r, failed in errors.items() if failed}
        self.counts["doi_errors"] = errors
        for route in sorted(self.failed_routes - errors.keys()):
            self.warnings.append(f"{doi_lookup.NAMES[route]} 查询失败，相关 DOI 已由其他渠道命中")
        for route, problems in errors.items():
            self.warnings.append(f"{doi_lookup.NAMES[route]} 有 {len(problems)} 个 DOI 未完成查询（{next(iter(problems.values()))}）")

    def retryable(self):
        """Only permit the query's failed routes. Older runs saved warnings as text."""
        summary = self.get("summary") or {}
        if (self.get("targets") or {}).get("mode") == "doi":
            return [s for s in self.doi_routes() if s in summary.get("doi_errors", {})]
        if not summary or not self.get(self.plan_key):
            return []
        enabled = [s for s in ("keyword", "semantic") if self.search[s + "_limit"]]
        if self.chem["enabled"]:
            enabled.extend(s for s in self.chem["sources"] if s != "semantic_scholar" or sources.s2_key())
        failed = summary.get("failed_routes")
        if failed is None:
            status = summary.get("status", "")
            labels = {"keyword": "关键词", "semantic": "语义", **sources.NAMES}
            failed = [s for s, label in labels.items() if label + "检索未完成" in status
                      or label + " 检索未完成" in status]
        return [s for s in enabled if s in failed]

    def check_retry(self, selected):
        failed = self.retryable()
        if (not isinstance(selected, list) or not selected or any(s not in failed for s in selected)):
            raise ValueError("请选择上次检索失败且已启用的渠道")
        return set(selected)

    def route_failed(self, route, label, exc):
        self.failed_routes.add(route)
        detail = str(exc)
        if self.network.defer_retries and isinstance(exc, providers.TransientError):
            if exc.retry_after > 60:
                detail += f"，服务要求等待 {exc.retry_after} 秒，请稍后重试"
            elif route in ("keyword", "semantic") and not self.openalex_available():
                detail += "，本次或今日调用预算已用完"
            else:
                self.deferred[route] = exc.retry_after
        warning = f"{label}检索未完成（{detail}）"
        self.route_warnings[route] = warning
        self.warnings.append(warning)

    def recover_topics(self, cancel, progress):
        """Reuse the original cursors, counters and budgets. Never start a new search."""
        self.recovery_cancel = cancel
        original = dumps(self.get("summary"))
        attempted = set(self.deferred)
        for attempt, delay in enumerate(TOPIC_BACKOFF, 1):
            routes = set(self.deferred)
            if not routes or cancel.is_set():
                break
            wait = max(delay, *self.deferred.values())
            progress(sorted(routes), attempt, len(TOPIC_BACKOFF), wait)
            if cancel.wait(wait):
                return
            progress(sorted(routes), attempt, len(TOPIC_BACKOFF), 0)
            self.deferred.clear()
            # Remove only the messages being recomputed, keeping unrelated failures.
            stale = self.target_warnings + [self.route_warnings[r] for r in routes]
            self.warnings[:] = [w for w in self.warnings if w not in stale]
            self.network.defer_retries = True
            try:
                self.retrieve(False, conversational=True, retry_routes=routes)
            except (ApiError, BudgetError, ValueError) as exc:
                self.warnings.append(f"后台补查已停止（{exc}）")
                self.deferred.clear()
            finally:
                self.network.defer_retries = False
            if cancel.is_set():
                return
            if self.deferred and attempt == len(TOPIC_BACKOFF):
                self.warnings.append(f"后台已补查 {attempt} 次，可稍后手动重试")
            elif self.deferred:
                self.remember_visible()
            summary = dumps(dict(status="。".join(self.warnings) or "已完成", interrupted=False,
                                 budget=self.budget, failed_routes=sorted(self.failed_routes),
                                 new_includes=self.new_includes, recovered_routes=sorted(attempted - self.failed_routes),
                                 recovery_attempts=attempt, **self.counts))
            with self.db:
                updated = self.db.execute("UPDATE state SET value=? WHERE name='summary' AND value=?",
                                          (summary, original))
                if not updated.rowcount:
                    return
                self.db.execute("INSERT INTO history VALUES(?,?,?)",
                                (datetime.now().isoformat(timespec="seconds"), "auto_retry", summary))
            original = summary

    def literature_batches(self, active, pages, size, years):
        # Only network reads run in workers. SQLite and progress checkpoints stay on the main thread.
        routes = [s for s in self.chem["sources"] if s in active]
        progress = pages.setdefault("literature", {})
        query = self.literature_query(pages)

        def fetch(s):
            cursor = progress.get(s, {}).get("cursor", "*" if s == "europepmc" else 0)
            if s == "europepmc":
                return self.literature.run(self.research["question"], search=query,
                                           size=size, cursor=cursor, years=years)[1:]
            return sources.page(s, query, size, cursor, years, self.log, network=self.network)

        batches = []
        with ThreadPoolExecutor(max_workers=1 if self.network.serial.is_set() else len(routes)) as executor:
            futures = {s: executor.submit(fetch, s) for s in routes}
            for s in routes:
                self.counts["chemcrow"] += 1
                try:
                    rows, nxt = futures[s].result()
                except ApiError as exc:
                    self.route_failed(s, f"ChemCrow · {sources.NAMES[s]} ", exc)
                    active.discard(s)
                    continue
                self.failed_routes.discard(s)
                step = progress.get(s, {}).get("step", 0) + 1
                progress[s] = dict(cursor=nxt, step=step)
                if not nxt or step >= self.chem["max_pages"]:
                    active.discard(s)
                self.counts["chemcrow_hits"] += len(rows)
                hits = self.counts["source_hits"]
                hits[s] = hits.get(s, 0) + len(rows)
                batches.append((rows, {"route": "chemcrow" if s == "europepmc" else s, "query": query}))
        return batches

    def retrieve(self, incremental, conversational=False, retry_routes=None):
        plan = self.plan()
        last = self.get(self.window_key) if incremental else None
        since = date.fromisoformat(last) - timedelta(days=self.search["overlap_days"]) if last else None
        bounds = plan if conversational else self.search
        start = max(bounds.get("year_from", 0), since.year if since else 0)
        end = bounds.get("year_to") or date.today().year
        if start > end:
            self.log("增量日期已超出设定年份")
            return

        target = plan.get("count", 0) if conversational else 0
        pool = plan.get("candidate_count", 0) if conversational else 0
        if conversational and not target:
            target = self.search["default_count"]
            if pool:
                target = min(target, pool)
        sizes = dict(keyword=self.search["keyword_limit"], semantic=self.search["semantic_limit"])
        if self.limits["max_rounds"] == "auto" and (target or pool):
            for route in sizes:
                sizes[route] = min(sizes[route], pool or target)
        filters = ["is_retracted:false"]
        if start or bounds.get("year_to"):
            filters.append(f"publication_year:{start or ''}-{end}")
        years = (start, end) if conversational and (start or bounds.get("year_to")) else None
        if conversational:
            filters.append("has_abstract:true")
            if not self.recovery_cancel:
                self.put("targets", {"count": target, "pool": pool})
                self.screen()

        # Keep page size stable across calls so numbered pages never skip records.
        paging = dict(self.search, keyword_limit=sizes["keyword"], semantic_limit=sizes["semantic"])
        paging.pop("default_count", None)
        cursor_key = "pages:" + digest([self.plan_key, paging]) if target or pool else None
        pages = (self.get(cursor_key) or {}) if cursor_key else {}
        if conversational:
            self.counts["cursor_key"] = cursor_key
            if retry_routes and (not pages or self.get("summary").get("cursor_key", cursor_key) != cursor_key):
                raise ValueError("检索配置或分页已改变，请重新检索")
        routes = {"keyword": "search", "semantic": "search.semantic"}
        # OpenAlex's numbered pages have separate result windows for the two routes.
        windows = {"keyword": 10000, "semantic": 50}
        available = {route: ceil(windows[route] / size) - pages.get(route, 1) + 1
                     for route, size in sizes.items() if size}
        active = {route for route, remaining in available.items() if remaining > 0}
        # Old PMC-only cursors were generated with stricter filters. Start the new query at page one.
        progress = pages.setdefault("literature", {})
        if self.chem["enabled"]:
            for s in self.chem["sources"]:
                if s == "semantic_scholar" and not sources.s2_key():
                    continue
                state = progress.get(s, {})
                left = self.chem["max_pages"] - state.get("step", 0)
                if left > 0 and state.get("cursor", True):
                    active.add(s)
                    available[s] = left
        rounds = self.limit("max_rounds", max(available.values())) if target or pool else 1
        if retry_routes:
            # Failed requests never advance their saved page/cursor. Replay that page only.
            if not retry_routes.issubset(active):
                raise ValueError("失败渠道的分页已失效，请重新检索")
            active = retry_routes.copy()
            rounds = 1
            self.network.serial.set()
        previous_pages = {}
        total, included, _ = self.totals()
        stop = "" if active else "已到达 OpenAlex 分页范围末尾"
        for number in range(1, rounds + 1):
            # Existing projects can add one missing literature route on explicit resubmission.
            if not retry_routes and not pool and target and included >= target:
                active = {s for s in active if s not in routes and s not in progress}
                if not active:
                    break
            elif not retry_routes and pool and total >= pool:
                break
            if not active:
                stop = "没有更多可用的检索结果"
                break
            if conversational and self.counts["model"] >= self.limit("model_per_run", float("inf")):
                stop = "已达本次模型调用上限"
                if self.recovery_cancel:
                    raise BudgetError(stop)
                break
            if not self.recovery_cancel:
                self.counts["rounds"] = number
            batches = []
            calls = {}
            parallel = (conversational and not retry_routes
                        and self.limits["openalex_per_run"] == self.limits["openalex_per_day"] == "auto")
            for route, field in routes.items():
                if route not in active or (not retry_routes and pool and total >= pool):
                    continue
                size = sizes[route]
                page = pages.get(route, 1)
                current_filters = filters.copy()
                if since and route == "keyword":
                    current_filters.append(f"from_publication_date:{since}")
                params = {field: plan[route], "filter": ",".join(current_filters), "per_page": size, "page": page}
                label = "关键词" if route == "keyword" else "语义"
                self.log(f"第 {number} 轮 · {label}检索第 {page} 页 · 已纳入 {included} 篇")
                future = (self.workers.submit(self.openalex_read, providers.works, params)
                          if parallel else None)
                calls[route] = (params, label, future)

            # Overlap both OpenAlex reads with the independent literature search. Merge in
            # fixed route order so network timing never decides who gets the last pool slot.
            extra = active.difference(routes)
            lit = []
            if extra and parallel:
                lit = self.extra_batches(extra, active, pages, pool, target, years, number)
            for route, (params, label, future) in calls.items():
                if self.recovery_cancel and self.recovery_cancel.is_set():
                    return
                size, page = sizes[route], params["page"]
                try:
                    results = (future.result() if future else
                            self.openalex_read(providers.works, params))
                except BudgetError as exc:
                    if not conversational:
                        self.store_round(batches, since, years, pool, pages, cursor_key)
                        raise
                    self.route_failed(route, label, exc)
                    stop = str(exc)
                    active.difference_update(routes)
                    break
                except ApiError as exc:
                    if not conversational:
                        self.store_round(batches, since, years, pool, pages, cursor_key)
                        raise
                    self.route_failed(route, label, exc)
                    active.discard(route)
                    if not parallel and ("HTTP 401" in str(exc) or "HTTP 403" in str(exc)):
                        stop = "请检查 OpenAlex 密钥与权限"
                        active.difference_update(routes)
                        break
                    continue

                self.failed_routes.discard(route)
                ids = tuple(p["id"] for p in results)
                if ids and previous_pages.get(route) == ids:
                    self.warnings.append(f"{label}检索连续两页相同，已停止该路翻页")
                    active.discard(route)
                    continue
                previous_pages[route] = ids
                pages[route] = page + 1
                source = {"route": route, "query": plan[route]}
                batches.append((results[:size], source))
                if len(results) < size or size * page >= windows[route]:
                    active.discard(route)

            if extra:
                if self.recovery_cancel and self.recovery_cancel.is_set():
                    return
                if not parallel:
                    lit = self.extra_batches(extra, active, pages, pool, target, years, number)
                if lit:
                    batches.insert(1, lit[0])
                    batches.extend(lit[1:])
                if stop and active.intersection(extra):
                    self.warnings.append(stop)
                    stop = ""
            if self.recovery_cancel and self.recovery_cancel.is_set():
                return
            self.store_round(batches, since, years, pool, pages, cursor_key)
            if conversational:
                self.screen()
            total, included, _ = self.totals()
            if stop:
                break
            if not active:
                stop = "没有更多可用的检索结果"
                break

        before = len(self.warnings)
        if pool and total < pool:
            self.warnings.append(f"候选不足 {pool} 篇，实际获得 {total} 篇")
        if target and included < target:
            self.warnings.append(f"目标 {target} 篇，符合条件 {included} 篇")
        if (pool and total < pool) or (not pool and included < target):
            self.warnings.append("本次仅重试失败页" if retry_routes else stop or "已达最大检索轮次")
        elif stop and not target and not pool and stop != "没有更多可用的检索结果":
            self.warnings.append(stop)
        self.target_warnings = self.warnings[before:]
        if not self.warnings and not (self.recovery_cancel and self.recovery_cancel.is_set()):
            self.put(self.window_key, today())

    def extra_batches(self, extra, active, pages, pool, target, years, number):
        self.log(f"第 {number} 轮 · 联合检索 " + "、".join(sources.NAMES[s] for s in sorted(extra)))
        size = min(self.chem["page_size"], pool or target or self.chem["page_size"])
        try:
            return self.literature_batches(active, pages, size, years)
        except (ApiError, BudgetError) as exc:
            self.failed_routes.update(extra)
            self.warnings.append(f"ChemCrow 检索未完成（{exc}）")
            active.difference_update(extra)
            return []

    def decide(self, wid, decision, reason="", quote="", manual=False, score=None):
        if decision not in ("include", "exclude", "review"):
            raise ValueError("无效筛选操作")
        with self.db:
            result = self.db.execute("""UPDATE records SET stage=?,reason=?,evidence=?,manual=?,version=?
                                     WHERE id=? AND stage IN ('pending','review')""",
                                     (decision, reason, quote, int(manual), self.version, wid))
            if not result.rowcount:
                raise ValueError("记录已处理或不存在")
            if decision == "include" and type(score) in (int, float) and 0 <= score <= 100:
                self.db.execute("UPDATE records SET paper=json_set(paper,'$.score',?) WHERE id=?", (score, wid))
            if decision == "exclude":
                self.db.execute("""UPDATE records SET paper=NULL,sources=NULL,reason=NULL,evidence=NULL,pdf=NULL
                                   WHERE id=?""", (wid,))
        self.counts[decision] += 1
        if decision == "include":
            self.new_includes.append(wid)

    def screen(self):
        batch_size = self.search["batch_size"]
        width = 2 if self.limits["model_per_run"] == self.limits.get("model_per_day","auto") == "auto" else 1
        while not (self.recovery_cancel and self.recovery_cancel.is_set()):
            rows = self.db.execute("SELECT paper FROM records WHERE stage='pending' ORDER BY rowid LIMIT ?",
                                   (batch_size * width,)).fetchall()
            if not rows:
                return
            batch = []
            for row in rows:
                paper = json.loads(row[0])
                if not paper["abstract"].strip():
                    self.decide(paper["id"], "review", "缺少摘要，请人工判断")
                else:
                    batch.append({k: paper.get(k) for k in ("id", "title", "year", "journal", "abstract")})
            if not batch:
                continue
            self.log(f"去重后 {self.totals()[0]} 篇，正在精筛 {len(batch)} 篇摘要")
            groups = [batch[i:i+batch_size] for i in range(0, len(batch), batch_size)]
            tasks = [(group,self.workers.submit(self.model_result, providers.SCREEN,
                       {"criteria":self.research,"papers":group})) for group in groups]
            failure = None
            for group, future in tasks:
                try:
                    items = future.result()["results"]
                except (ApiError, BudgetError) as exc:
                    # Save the successful batch even if its sibling is rate limited.
                    failure = exc
                    continue
                if self.recovery_cancel and self.recovery_cancel.is_set():
                    return
                for paper in group:
                    matches = [i for i in items if isinstance(i, dict) and i.get("id") == paper["id"]]
                    item = matches[0] if len(matches) == 1 else None
                    self.decide(paper["id"], *verify_decision(item, paper["abstract"]), score=(item or {}).get("score"))
            if failure:
                raise failure

    def check_content(self, ids):
        mapped = {r["id"]: r["openalex_id"] for r in self.records() if r.get("openalex_id")}
        by_openalex = {mapped.get(i, i): i for i in ids if i.startswith("W") or i in mapped}
        ids = list(by_openalex)
        for offset in range(0, len(ids), 100):
            group = ids[offset:offset + 100]
            results = self.openalex_read(providers.works,
                                         {"filter": "ids.openalex:" + "|".join(group), "per_page": len(group)})
            with self.db:
                for paper in results:
                    if paper["id"] not in group:
                        continue
                    row = self.db.execute("SELECT paper,pdf FROM records WHERE id=? AND stage='include'",
                                          (by_openalex[paper["id"]],)).fetchone()
                    if not row:
                        continue
                    old = json.loads(row["paper"])
                    status = row["pdf"]
                    if paper["available"]:
                        old["available"] = True
                        if status == "missing":
                            status = "ready"
                    self.db.execute("UPDATE records SET paper=?,pdf=? WHERE id=?",
                                    (dumps(old), status, by_openalex[paper["id"]]))

    def refresh(self):
        rows = self.db.execute("""SELECT id FROM records WHERE stage='include' AND
                                pdf='missing'
                                ORDER BY id<=?,id LIMIT 100""", (self.get("refresh_cursor") or "",)).fetchall()
        if rows:
            self.check_content([row[0] for row in rows])
            self.put("refresh_cursor", rows[-1][0])
            self.log(f"已补查 {len(rows)} 篇全文状态")

    def pdf_candidates(self):
        # Both exact and topic searches use only the final, visible results.
        return [p for p in self.results() if p["pdf"] == "lookup"] if self.multi_source else []

    def prepare_scholar_links(self, papers, cancel):
        """Only supplement unresolved papers. Never cache network failures as misses."""
        changed = set()
        if not sources.s2_key():
            return changed
        day = today()
        pending = {}
        legacy = []
        for paper in papers:
            ref = fulltext.scholar_ref(paper)
            if not ref or paper.get("doi") in self.scholar_checked or paper.get("s2_checked_day") == day:
                continue
            # Legacy search records used an empty s2_pdf to indicate a completed lookup.
            if "s2_pdf" in paper and not paper.get("s2_checked_day"):
                paper["s2_checked_day"] = day
                legacy.append((day, paper["id"]))
                continue
            pending.setdefault(ref, []).append(paper)
        if legacy:
            with self.db:
                self.db.executemany("""UPDATE records SET paper=json_set(paper,'$.s2_checked_day',?)
                                        WHERE id=? AND stage='include'""", legacy)
        for group in doi_lookup.groups(pending):
            if cancel and cancel.is_set():
                break
            try:
                links = self.network.read("Semantic Scholar", lambda **opts: fulltext.semantic_links(group, **opts))
            except (ApiError, BudgetError) as exc:
                self.warnings.append(f"Semantic Scholar 全文链接补查未完成（{exc}），继续检查其他来源")
                break
            with self.db:
                for ref, info in links.items():
                    for paper in pending[ref]:
                        update = dict(info, s2_checked_day=day)
                        retention.stamp_links(update, day)
                        if paper.get("pmcid"):
                            update.pop("pmcid", None)
                        if update.get("s2_pdf") or update.get("pmcid"):
                            changed.add(paper["id"])
                        paper.update(update)
                        self.db.execute("UPDATE records SET paper=json_patch(paper,?) WHERE id=? AND stage='include'",
                                        (dumps(update), paper["id"]))
        return changed

    def check_pdfs(self, cancel=None):
        papers = self.pdf_candidates()
        if not papers:
            return
        self.log(f"正在检查 {len(papers)} 篇文献的免费 PDF 来源")
        self.counts.update(pdf_checked=len(papers), pdf_free=0, pdf_openalex=0, pdf_oa_requests=0)
        resolvers = {p["id"]: fulltext.Availability(self.limits["pdf_mb"]) for p in papers}

        def probe(p, supplement):
            if cancel and cancel.is_set():
                return None
            try:
                resolver = resolvers[p["id"]]
                return resolver.known(p) if supplement else resolver.check(p)
            except (ApiError, OSError, TypeError, KeyError, ValueError, AttributeError, IndexError):
                return None

        def mark(wid, info):
            retention.stamp_links(info, today())
            with self.db:
                self.db.execute("""UPDATE records SET paper=json_patch(paper,?),pdf='ready',error=''
                                   WHERE id=? AND stage='include' AND pdf IN ('missing','failed')""", (dumps(info), wid))

        # Only the main thread updates SQLite or consumes OpenAlex budget.
        unresolved = {p["id"]: p for p in papers}
        with ThreadPoolExecutor(max_workers=min(4, len(papers))) as pool:
            for supplement in (False, True):
                batch = unresolved.values()
                if supplement:
                    changed = self.prepare_scholar_links(batch, cancel)
                    batch = [p for p in batch if p["id"] in changed]
                futures = {pool.submit(probe, p, supplement): p for p in batch}
                for future in as_completed(futures):
                    if cancel and cancel.is_set():
                        return
                    p, hint = futures[future], future.result()
                    if hint:
                        mark(p["id"], hint)
                        del unresolved[p["id"]]
                        self.counts["pdf_free"] += 1
        pending = {p["doi"]: p["id"] for p in unresolved.values()
                   if p.get("doi") and not p.get("openalex_id") and not p["id"].startswith("W")}
        if not pending:
            return
        self.log(f"免费渠道未确认，正在通过 OpenAlex 补查 {len(pending)} 篇 PDF 状态")
        before = self.counts["openalex"]
        for group in doi_lookup.groups([p["doi"] for p in papers if p.get("doi") in pending]):
            if cancel and cancel.is_set():
                return
            try:
                rows = doi_lookup.lookup(self, "openalex_doi", group)
            except (ApiError, BudgetError) as exc:
                self.warnings.append(f"OpenAlex 全文状态补查未完成（{exc}），已保留检索结果")
                break
            for row in rows:
                if row.get("available"):
                    mark(pending[row["doi"]], dict(available=True, openalex_id=row["id"], pdf_hint="OpenAlex"))
                    self.counts["pdf_openalex"] += 1
        self.counts["pdf_oa_requests"] = self.counts["openalex"] - before

    def file_path(self, wid):
        row = self.db.execute("SELECT doi FROM records WHERE id=?", (wid,)).fetchone()
        if row:
            stored = self.catalog.find(sources.doi(row[0]) or "id:" + wid, verify=True)
            if stored:
                return self.catalog.path(stored)
        return self.pdf_dir / (wid + ".pdf")

    def openalex_file(self, paper, target):
        wid = paper.get("openalex_id") or paper["id"]
        if not re.fullmatch(r"W\d+", wid):
            doi = sources.doi(paper.get("doi"))
            if not doi or any(ch in doi for ch in ",|!"):
                raise ApiError("没有可用于 OpenAlex 查找的 DOI")
            rows = self.openalex_read(providers.works, {"filter": "doi:https://doi.org/" + doi, "per_page": 1})
            match = next((r for r in rows if r["doi"] == doi), None)
            if not match or not match["available"]:
                raise ApiError("OpenAlex 未提供 PDF")
            wid = match["id"]
            # Download workers do not share the foreground SQLite connection.
            with closing(sqlite3.connect(self.folder / "library.sqlite", timeout=10)) as db, db:
                db.execute("""UPDATE records SET paper=json_set(paper,'$.openalex_id',?,
                                 '$.available',json(?)) WHERE id=?""",
                                (wid, dumps(match["available"]), paper["id"]))
        self.openalex_read(providers.download, wid, target, self.limits["pdf_mb"])
        return "OpenAlex"

    def _free_file(self, paper, target):
        resolver = fulltext.Resolver(self.log, self.limits["pdf_mb"], self.paused_providers)
        resolver.target = target
        return resolver, resolver.free(paper)

    def fetch_file(self, paper, target, resolver=None):
        if not self.multi_source:
            return self.openalex_file(paper, target)
        if resolver is None:
            resolver, origin = self._free_file(paper, target)
            if origin:
                return origin
            self.prepare_scholar_links([paper], None)
        return resolver.download(paper, lambda: self.openalex_file(paper, target))

    def remember_visible(self):
        # A download submitted before re-ranking must still resolve after a new top N.
        previous = set(self.counts.get("before_recovery", []))
        previous.update(p["id"] for p in self.results())
        self.counts["before_recovery"] = sorted(previous)

    def downloadable_results(self, *, include_previous=True):
        return {p["id"]: p for p in self.results(include_previous=include_previous)
                if p["pdf"] in ("ready", "saved", "failed")}

    def download(self, selected=None):
        records = self.downloadable_results(include_previous=selected is not None)
        if selected is None:
            cursor = self.get("download_cursor") or ""
            papers = list(records.values())
            papers.sort(key=lambda p: (p["pdf"] == "failed", p["id"] <= cursor, p["id"]))
            selected = [p["id"] for p in papers if not self.file_path(p["id"]).exists()]
            selected = selected[:self.limit("pdf_per_run", len(selected))]
        else:
            selected = self.check_selection(selected)
        if not selected:
            return

        with tempfile.TemporaryDirectory(dir=self.catalog.base) as staging:
            self._download_files(records, selected, Path(staging))

    def _download_files(self, records, selected, staging):
        paths = {wid: staging / (wid + ".pdf") for wid in selected}
        # Honour selection order for explicit budgets. Otherwise overlap at most three files.
        parallel = self.limits["openalex_per_run"] == self.limits["openalex_per_day"] == "auto"
        run = self.workers.map if parallel and len(selected) > 1 else map
        attempts = {}

        def try_free(wid):
            self.log(f"下载 {wid} · PDF")
            try:
                return self._free_file(records[wid], paths[wid])
            except (ApiError, BudgetError, OSError) as exc:
                return None, str(exc)

        if self.multi_source and len(selected) > 1:
            todo = selected
            attempts = dict(zip(todo, run(try_free, todo)))
            missing = [records[wid] for wid, (resolver, origin) in attempts.items() if resolver and not origin]
            self.prepare_scholar_links(missing, None)

        def fetch(wid):
            target = paths[wid]
            try:
                if wid in attempts:
                    resolver, origin = attempts[wid]
                    if resolver is None:
                        return None, origin
                    if not origin:
                        origin = self.fetch_file(records[wid], target, resolver)
                else:
                    self.log(f"下载 {wid} · PDF")
                    origin = self.fetch_file(records[wid], target)
                return origin, ""
            except (ApiError, BudgetError, OSError) as exc:
                self.log(str(exc))
                return None, str(exc)

        files = run(fetch, selected)
        for index, (wid, (origin, error)) in enumerate(zip(selected, files), 1):
            if not error:
                try:
                    paper = json.loads(self.db.execute("SELECT paper FROM records WHERE id=?", (wid,)).fetchone()[0])
                    self.catalog.store(paper, paths[wid], origin)
                except (ValueError, OSError, sqlite3.Error) as exc:
                    error = "文献入库失败 · " + type(exc).__name__
                    origin = None
            self.counts["downloads"] += 1
            self.counts["failed"] += int(bool(error))
            status = "failed" if error else "saved"
            with self.db:
                self.db.execute("UPDATE records SET pdf=?,error=?,paper=json_set(paper,'$.pdf_source',?) WHERE id=?",
                                (status, error, origin, wid))
            self.put("download_cursor", wid)
            if not error:
                self.counts["saved"] += 1
            self.log(f"PDF 处理进度 {index} / {len(selected)}，失败 {self.counts['failed']} 篇")

    def check_selection(self, selected):
        if not isinstance(selected, list) or not selected or not all(isinstance(i, str) for i in selected):
            raise ValueError("请勾选可下载的文献")
        selected = list(dict.fromkeys(selected))
        eligible = self.downloadable_results()
        if not set(selected) <= eligible.keys():
            raise ValueError("所选文献不在当前可下载结果中")
        needed = [wid for wid in selected if not self.file_path(wid).is_file()]
        oa = sum(not eligible[wid].get("alternative_pdf") for wid in needed)
        if len(needed) > self.limit("pdf_per_run", len(needed)) or oa > self.remaining_downloads(oa):
            raise ValueError("超出本批下载数量或 OpenAlex 调用预算，请调整勾选")
        return needed

    def remaining_downloads(self, requested):
        return max(0, min(requested, self.limit("pdf_per_run", requested),
                          self.limit("openalex_per_run", float("inf")),
                          self.limit("openalex_per_day", float("inf")) - self.used()))

    def results(self, *, include_previous=False):
        papers = self.records(included_only=True)
        targets = self.get("targets") or {}
        if targets.get("mode") == "doi":
            by_doi = {p["doi"]: p for p in papers}
            papers = [by_doi[d] for d in targets["dois"] if d in by_doi]
        else:
            papers.sort(key=lambda p: (-p.get("score", -1), -len({s.get("route") for s in p["sources"]}),
                                       -(p.get("year") or 0), p["id"]))
            count = (targets or self.get(self.plan_key) or {}).get("count")
            previous = set((self.get("summary") or {}).get("before_recovery", [])) if include_previous else set()
            papers = [p for i, p in enumerate(papers) if not count or i < count or p["id"] in previous]
        for p in papers:
            # Also format historical titles without rewriting the stored records.
            if not p.get("title_parts") and ("<" in p["title"] or "&" in p["title"]):
                p.update(title_fields(p["title"]))
            # Older records may still contain download metadata for the retired format.
            p.pop("xml", None)
            p.pop("xml_error", None)
            p["preprint"] = bool(fulltext.preprint(p))
            p["alternative_pdf"] = self.multi_source and fulltext.discoverable(p)
            # Older clients could attempt downloads while a source was still unknown.
            if p["pdf"] == "failed" and not (p["available"] or p.get("pmc_pdf") or p.get("pdf_hint")):
                p["pdf"] = "missing"
            if not self.multi_source and not p["available"] and p["pdf"] != "saved":
                p["pdf"] = "missing"
            if p["alternative_pdf"] and p["pdf"] == "missing":
                p["pdf"] = "lookup"
            stored = self.catalog.find(reference(p), verify=True)
            if stored:
                p.update(pdf="saved", pdf_source=stored["origin"], error="", in_library=True)
            elif p["pdf"] == "saved" and not (self.pdf_dir / (p["id"] + ".pdf")).is_file():
                p["pdf"] = "ready"
        return papers

    def run(self, action, selected=None, *, defer_pdf=False, defer_topics=False):
        status = "已完成"
        interrupted = False
        retry_routes = self.check_retry(selected) if action == "retry" else None
        if action in ("ask", "resume", "retry"):
            self.failed_routes = set(self.retryable())
            self.counts["prior_candidates"] = self.totals()[0]
        try:
            targets = self.get("targets") or {}
            if action == "ask":
                targets = doi_lookup.parse(self.research["question"]) or targets
            if action in ("ask", "resume", "retry") and targets.get("mode") == "doi":
                self.retrieve_dois(targets, retry_routes)
            elif action in ("ask", "retry") or (action == "resume" and any(targets.values())):
                self.network.defer_retries = defer_topics
                try:
                    self.retrieve(False, conversational=True, retry_routes=retry_routes)
                finally:
                    self.network.defer_retries = False
            elif action in ("run", "update", "resume"):
                if action != "resume":
                    self.retrieve(action == "update")
                self.screen()
            if action == "refresh" or (action == "update" and self.limits["pdf_per_run"]):
                self.refresh()
            if action == "plan":
                self.plan()
            if action == "download":
                self.download(selected)
            if not defer_pdf and action in ("ask", "resume", "retry", "run", "update"):
                self.check_pdfs()
            if self.warnings:
                status = "。".join(self.warnings)
            if self.counts["failed"]:
                status = f"有 {self.counts['failed']} 篇下载失败，可重试"
        except Exception as exc:
            interrupted = True
            status = str(exc) if isinstance(exc, (ValueError, ApiError, BudgetError, OSError)) else type(exc).__name__
            raise
        finally:
            if action in ("ask", "resume", "retry"):
                if self.deferred and not interrupted:
                    self.remember_visible()
                self.put("summary", dict(status=status, interrupted=interrupted, budget=self.budget,
                                         failed_routes=sorted(self.failed_routes), new_includes=self.new_includes,
                                         **self.counts))
            with self.db:
                detail = dumps(dict(status=status, **self.counts))
                self.db.execute("INSERT INTO history VALUES(?,?,?)",
                                (datetime.now().isoformat(timespec="seconds"), action, detail))
            self.log(f"{status} · OpenAlex {self.counts['openalex']} 次，模型 {self.counts['model']} 次，"
                     f"纳入 {self.counts['include']}，待复核 {self.counts['review']}，"
                     f"排除 {self.counts['exclude']}，保存 PDF {self.counts['saved']}")

    def records(self, *, included_only=False):
        condition = "stage='include'" if included_only else "stage<>'exclude'"
        rows = self.db.execute(f"SELECT * FROM records WHERE {condition} ORDER BY rowid DESC")
        return [dict(json.loads(row["paper"]), stage=row["stage"], sources=json.loads(row["sources"]),
                     reason=row["reason"], evidence=row["evidence"], pdf=row["pdf"], error=row["error"],
                     manual=bool(row["manual"])) for row in rows]
