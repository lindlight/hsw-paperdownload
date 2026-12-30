"""Integration checks for joint retrieval. No network or persistent writes."""
import os
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import MagicMock, call, patch

import pymupdf
import requests

import chemcrow_tools as cc
from chemcrow_tools import sources, public_pdf, fulltext, doi_lookup
from library import Library
from providers import ApiError
from settings import config
from test_library import PLAN, ABSTRACT, completion, paper


def row(n, **kw):
    return dict(dict(pmcid=f"PMC{n}", title=f"Chemistry {n}", pubYear="2024", hasPDF="Y",
                     abstractText="<p>" + ABSTRACT + "</p>", doi=f"10.1/{n}",
                     isOpenAccess="Y", authorString="Lee A, Wang B"), **kw)


def response(status=200, body=None, **headers):
    result = MagicMock(status_code=status, headers=headers)
    result.__enter__.return_value = result
    result.json.return_value = body
    return result


def screen(model, prompt, data):
    return {"results": [dict(id=p["id"], decision="include", evidence=ABSTRACT, reason="符合", score=90)
                        for p in data["papers"]]}


class Joint(unittest.TestCase):
    def test_download_while_web_pdf_probe_is_pending(self):
        import app
        from functools import partial

        self.lib.research["question"] = "10.1000/test"
        p = dict(paper(1, "10.1000/test"), id="L1", available=False, s2_id="a"*40)
        started, resume = threading.Event(), threading.Event()

        def probe(item):
            started.set()
            resume.wait(6)
            return {"pdf_hint": "test"}

        with patch.object(app, "DATA", self.root), patch.object(app, "Library", partial(Library, root=self.root)), \
             patch.object(app, "job", {"id":"demo", "action":"ask"}), patch.object(app, "guard", threading.Lock()), \
             patch.object(doi_lookup, "europe", return_value=[p]), patch.object(fulltext.Availability, "check", side_effect=probe):
            app.guard.acquire()
            worker = threading.Thread(target=app.background, args=("ask", self.cfg, None))
            worker.start()
            try:
                self.assertTrue(started.wait(4), app.job)
                self.assertFalse(app.guard.locked())
                self.assertIn("demo", app.checks)
                self.assertEqual(self.lib.results()[0]["pdf"], "lookup")
                with patch.object(self.lib, "fetch_file", side_effect=lambda p, path: path.write_bytes(b"test") and "Cached"):
                    self.lib.run("download", ["L1"])
            finally:
                resume.set()
                worker.join(7)
            self.assertFalse(worker.is_alive())
            self.assertNotIn("demo", app.checks)
            self.assertEqual(self.lib.results()[0]["pdf"], "saved")
            self.assertIn("pdf_checked", self.lib.get("summary"))

    def test_parallel_screen_keeps_successful_batch(self):
        self.lib.limits.update(model_per_run="auto", model_per_day="auto")
        self.lib.search["batch_size"] = 1
        with self.lib.db:
            for n in (1, 2):
                self.lib.ingest(paper(n), {})
        barrier = threading.Barrier(2, timeout=4)

        def call(model, prompt, data):
            barrier.wait()
            if data["papers"][0]["id"] == "W1":
                raise ApiError("temporary error")
            return screen(model, prompt, data)

        with patch("providers.chat", side_effect=call), self.assertRaises(ApiError):
            self.lib.screen()
        self.assertEqual(self.lib.totals(), (2, 1, 1))
        with patch("providers.chat", side_effect=screen) as model:
            self.lib.screen()
        model.assert_called_once()

    def test_parallel_download_keeps_each_doi_and_failure(self):
        self.lib.limits.update(openalex_per_run="auto", openalex_per_day="auto")
        for n in range(1, 4):
            p = dict(paper(n, f"10.1234/test{n}"), id=f"L{n}", available=False)
            self.lib.ingest(p, {})
            self.lib.decide(p["id"], "include")
        barrier = threading.Barrier(3, timeout=4)

        def works(params):
            barrier.wait()
            n = int(params["filter"][-1])
            return [paper(n, f"10.1234/test{n}")]

        def download(wid, path, mb):
            if wid == "W2":
                raise ApiError("failed")
            path.write_bytes(wid.encode())

        with patch.object(fulltext.Resolver, "discover", return_value=None), \
             patch("providers.works", side_effect=works), patch("providers.download", side_effect=download):
            self.lib.run("download", ["L3", "L2", "L1"])
        self.assertEqual(self.lib.counts["openalex"], 6)
        self.assertEqual(self.lib.used(), 6)
        for p in self.lib.results():
            self.assertEqual(p["openalex_id"], "W" + p["id"][1:])
            if p["id"] == "L2":
                self.assertEqual(p["pdf"], "failed")
            else:
                self.assertEqual(p["pdf"], "saved")
                self.assertEqual(self.lib.file_path(p["id"]).read_bytes(), p["openalex_id"].encode())

    def setUp(self):
        self.enterContext(patch("requests.request", side_effect=AssertionError("network")))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cfg = config()
        self.cfg["chemcrow"].update(enabled=True, sources=["europepmc"], page_size=2, max_pages=2)
        self.cfg["search"].update(keyword_limit=2, semantic_limit=2, batch_size=5)
        self.cfg["limits"].update(model_per_day=10, model_per_run=8, openalex_per_run=6,
                                  openalex_per_day=10, pdf_per_run=4, max_rounds=3)
        self.lib = self.enterContext(Library(self.cfg, self.root, log=lambda _: None))
        self.lib.put(self.lib.plan_key, dict(PLAN, count=3))

    def test_parse_doi_text_links_lists_and_topic(self):
        parse = doi_lookup.parse
        self.assertEqual(parse("帮我查找 DOI 为 10.1039/D6SC04912E 的论文")["dois"], ["10.1039/d6sc04912e"])
        targets = parse("doi:10.1000/ABC;10.1000/A(1),https://doi.org/10.1000%2Fabc?x=2\n"
                        "（https://dx.doi.org/10.1000/a(1)）。10.1000/a/b、10.1000/xyz的论文")
        self.assertEqual(targets["dois"], ["10.1000/abc", "10.1000/a(1)", "10.1000/a/b", "10.1000/xyz"])
        self.assertEqual(targets["duplicates"], 2)
        self.assertEqual(parse("10.1000/ok，10.1234/")["invalid"], ["10.1234/"])
        self.assertIsNone(parse("找10篇近五年的钠离子电池文献"))
        self.assertIsNone(parse("找与 10.1000/abc 相似的文献"))

    @patch.dict(os.environ, SEMANTIC_SCHOLAR_API_KEY="offline")
    def test_exact_lookup_all_sources_no_model_and_preserve_order(self):
        self.lib.chem["sources"].append("semantic_scholar")
        self.lib.research["question"] = "10.1234/s2,10.1234/oa,10.1234/pmc,10.1234/miss,10.1234/OA"
        oa = response(body={"results":[{"id":"https://openalex.org/W5","title":"Old",
                       "publication_year":1999,"doi":"https://doi.org/10.1234/OA","has_content":{"pdf":True}},
                       {"id":"W9","doi":"10.1234/not-requested"}]})
        pmc = response(body={"resultList":{"result":[row(6, doi="10.1234/pmc", abstractText=None, pubYear=None)]}})
        s2 = response(body=[dict(paperId="a"*40, title="No abstract",externalIds={"DOI":"10.1234/s2"},
                                 openAccessPdf={"url":"https://example.org/s2.pdf"}),
                            None,dict(paperId="b"*40, title="Old",externalIds={"DOI":"10.1234/pmc"}),None])
        both_started = threading.Barrier(2, timeout=4)

        def respond(method, url, **kwargs):
            if url.startswith("https://api.openalex.org/"):
                return oa
            both_started.wait()
            return s2 if method.upper() == "POST" else pmc

        with patch("providers.key", return_value="offline"), patch("providers.chat") as chat, \
             patch.object(sources,"pause"), patch("requests.request",side_effect=respond) as req, \
             patch.object(public_pdf,"fetch") as probe:
            self.lib.run("ask")
            probe.assert_called_once_with("https://example.org/s2.pdf",None,self.lib.limits["pdf_mb"],probe=True)
            pmc_req, scholar_req = sorted(req.call_args_list[:2], key=lambda c: c.args[0])
            self.assertIn("openAccessPdf", scholar_req.kwargs["params"]["fields"])
            chat.assert_not_called()
            self.assertEqual(req.call_count,3)
            self.assertNotIn("HAS_ABSTRACT", pmc_req.kwargs["params"]["query"])
            self.assertEqual(scholar_req.kwargs["json"]["ids"],
                             ["DOI:10.1234/s2","DOI:10.1234/oa","DOI:10.1234/pmc","DOI:10.1234/miss"])
            self.assertEqual(req.call_args.kwargs["params"]["filter"],
                             "doi:https://doi.org/10.1234/oa|https://doi.org/10.1234/miss")
        items = self.lib.results()
        self.assertEqual(items[0]["pdf"],"ready")
        self.assertIn("Semantic Scholar",items[0]["pdf_hint"])
        self.assertFalse(self.lib.file_path(items[0]["id"]).exists())
        self.assertEqual([p["doi"] for p in items], ["10.1234/s2","10.1234/oa","10.1234/pmc"])
        self.assertEqual(self.lib.totals(), (3,3,0))
        self.assertEqual(self.lib.get("targets")["count"], 4)
        self.assertTrue(all(not p["abstract"] and "score" not in p for p in items))
        self.assertEqual(len(items[2]["sources"]), 2)
        self.assertEqual((items[1]["id"],items[2]["pmcid"],items[2]["s2_id"]), ("W5","PMC6","b"*40))
        self.assertEqual((self.lib.counts["doi_free_hits"],self.lib.counts["doi_fallback"]), (2,2))
        with patch.object(cc.LitSearch,"download",side_effect=lambda pmcid,path,mb,**kw:path.write_bytes(b"pdf")):
            self.lib.run("download", ["PMC6"])
        self.assertEqual(self.lib.results()[2]["pdf_source"], "ChemCrow · PMC")
        self.assertEqual(self.lib.counts["openalex"],1)

    def test_scholar_pdf_free_or_batch_openalex_only_for_unconfirmed(self):
        for n in range(1,6):
            p = dict(paper(n, f"10.1234/test{n}"),id=f"L{n}",available=False,
                     s2_id=str(n)*40, s2_pdf="")
            if n == 1:
                p["pmcid"]="PMC1"
            if n == 2:
                p["pmid"]="42"
            if n == 3:
                p["s2_pdf"]="https://example.org/paywall"
            if n == 5:
                p.pop("s2_id")
            self.lib.ingest(p,{"route":"semantic_scholar" if n != 5 else "europepmc"})
            self.lib.decide(p["id"],"include",score=95-n)
        self.lib.put("targets",{"count":5})
        def header(url, target, max_mb, *, probe):
            self.assertIsNone(target)
            self.assertTrue(probe)
            if url.endswith("paywall"):
                raise ApiError("not a PDF")
        with patch.object(cc.LitSearch,"archive_pdf",return_value=("pdf",{})) as listing, \
             patch.object(fulltext,"epmc_lookup",return_value={}), \
             patch.object(fulltext,"pubmed_links",return_value=["https://example.org/free.pdf"]), \
             patch.object(public_pdf,"fetch",side_effect=header), \
             patch("providers.works",return_value=[paper(3,"10.1234/test3"),dict(paper(4,"10.1234/test4"),available=False)]) as oa, \
             patch("providers.download") as download:
            self.lib.check_scholar_pdfs()
            listing.assert_called_once_with("PMC1",probe=True)
            download.assert_not_called()
            oa.assert_called_once()
            self.assertEqual(oa.call_args.args[0]["filter"],
                "doi:https://doi.org/10.1234/test3|https://doi.org/10.1234/test4")
        rows=self.lib.results()
        self.assertEqual([p["pdf"] for p in rows],["ready","ready","ready","lookup","lookup"])
        self.assertEqual([p.get("pdf_hint") for p in rows[:3]],["PMC","PubMed · 开放全文","OpenAlex"])
        self.assertEqual(rows[2]["openalex_id"], "W3")
        self.assertEqual(rows[2]["sources"],[{"route":"semantic_scholar"}])
        self.assertEqual((self.lib.counts["pdf_free"],self.lib.counts["pdf_oa_requests"]),(2,1))
        self.assertFalse(list(self.lib.pdf_dir.iterdir()))
        with patch.object(public_pdf,"fetch",side_effect=lambda url,path,mb:path.write_bytes(b"pdf")) as dl, \
             patch.object(fulltext.Resolver,"discover") as discover:
            self.lib.run("download",["L2"])
            self.assertEqual(dl.call_args.args[0],"https://example.org/free.pdf")
            discover.assert_not_called()
        self.assertEqual(self.lib.results()[1]["pdf_source"],"PubMed · 开放全文")

    def test_scholar_pdf_checks_only_final_results_and_preserves_them_on_error(self):
        self.lib.put("targets",{"count":1})
        for n in (1,2):
            p=dict(paper(n, f"10.1234/{n}"),id=f"L{n}",s2_id="a"*40,available=False)
            self.lib.ingest(p,{"route":"semantic_scholar"})
            self.lib.decide(p["id"],"include",score=99-n)
        with patch.object(fulltext.Availability,"check",side_effect=ApiError("timeout")) as probe, \
             patch("providers.works",side_effect=ApiError("timeout")):
            self.lib.check_scholar_pdfs()
            probe.assert_called_once()
            self.assertEqual(probe.call_args.args[0]["id"],"L1")
        self.assertEqual(self.lib.results()[0]["pdf"],"lookup")
        self.assertEqual(self.lib.totals(),(2,2,0))
        self.assertIn("补查未完成",self.lib.warnings[0])

    def test_probe_validates_file_header_without_saving_body(self):
        raw = MagicMock(status=200,headers={"Content-Type":"application/pdf"})
        with patch.object(public_pdf,"destination",return_value=("example.org","1.1.1.1","/test")), \
             patch.object(public_pdf,"pdf_pool") as pool, patch("providers.save_content") as save:
            pool.return_value.__enter__.return_value.urlopen.return_value=raw
            raw.read.return_value=b"<html>no access</html>"
            with self.assertRaises(ApiError):
                public_pdf.fetch("https://example.org/test",None,5,probe=True)
            raw.read.return_value=b"%PDF-1.5"
            public_pdf.fetch("https://example.org/test",None,5,probe=True)
            raw.read.assert_called_with(1024,decode_content=False)
            save.assert_not_called()

    def test_exact_large_list_budget_retry_only_unresolved(self):
        ids = [f"10.1000/test{i}" for i in range(21)]
        self.lib.research["question"] = "\n".join(ids)
        self.lib.limits["openalex_per_run"] = 1
        with patch("providers.works",return_value=[paper(i,d) for i,d in enumerate(ids[:-1],1)]) as oa, \
             patch.object(doi_lookup,"europe",return_value=[]):
            self.lib.run("ask")
            oa.assert_called_once()
        self.assertEqual([p["doi"] for p in self.lib.results()],ids[:-1])
        self.assertEqual(self.lib.retryable(),["openalex_doi"])
        with Library(self.cfg,self.root,log=lambda _:None) as again, \
             patch("providers.works",return_value=[paper(21,ids[-1])]) as oa, \
             patch.object(doi_lookup,"europe") as other:
            again.run("retry",["openalex_doi"])
            other.assert_not_called()
            self.assertEqual(oa.call_args.args[0]["filter"],"doi:https://doi.org/"+ids[-1])
            self.assertFalse(again.retryable())
            self.assertEqual([p["doi"] for p in again.results()],ids)
            self.assertEqual(again.counts["doi_cache_hits"],20)
            self.assertEqual(again.counts["model"],0)

    @patch.dict(os.environ, SEMANTIC_SCHOLAR_API_KEY="offline")
    def test_doi_cache_across_history_then_free_sources_no_openalex(self):
        old_name = "检索 · cached"
        cfg = dict(self.cfg, research=dict(self.cfg["research"], name=old_name))
        with Library(cfg, self.root, log=lambda _:None) as old:
            old.ingest(paper(1,"10.1234/local"), {"route":"semantic"})
            old.decide("W1","include",score=98)
            with patch("providers.download",side_effect=lambda wid,path,mb:path.write_bytes(b"cached")), \
                 patch.object(fulltext.Resolver,"discover",return_value=None):
                old.run("download",["W1"])
        self.cfg["doi_cache_names"] = [old_name]
        self.lib.chem["sources"].append("semantic_scholar")
        self.lib.research["question"] = "10.1234/free,https://doi.org/10.1234/LOCAL"
        with patch.object(doi_lookup,"europe",return_value=[cc.normalize(row(2,doi="10.1234/free",hasPDF="N"))]) as europe, \
             patch.object(doi_lookup,"scholar",return_value=[]) as scholar, patch("providers.works") as oa:
            self.lib.run("ask")
            europe.assert_called_once_with(["10.1234/free"])
            scholar.assert_called_once_with(["10.1234/free"])
            oa.assert_not_called()
        free, local = self.lib.results()
        self.assertEqual(free["pdf"], "lookup")
        self.assertEqual(local["pdf"], "saved")
        self.assertNotIn("score",local)
        self.assertEqual(self.lib.file_path("W1").read_bytes(),b"cached")
        self.assertEqual(self.lib.counts["doi_cache_hits"],1)
        self.assertEqual(self.lib.counts["doi_fallback"],0)
        with Library(self.cfg,self.root,log=lambda _:None) as again, patch.object(doi_lookup,"lookup") as online:
            again.run("ask")
            online.assert_not_called()
            self.assertEqual(again.counts["doi_cache_hits"],2)

    def test_doi_retry_does_not_send_new_free_hit_to_failed_openalex(self):
        self.lib.research["question"]="10.1234/retry"
        with patch.object(doi_lookup,"lookup",side_effect=ApiError("timeout")):
            self.lib.run("ask")
        with Library(self.cfg,self.root,log=lambda _:None) as again, \
             patch.object(doi_lookup,"europe",return_value=[cc.normalize(row(2,doi="10.1234/retry"))]), \
             patch("providers.works") as oa:
            again.run("retry",["europepmc","openalex_doi"])
            oa.assert_not_called()
            self.assertEqual(again.retryable(),[])
            self.assertEqual(again.results()[0]["id"],"PMC2")

    @patch.dict(os.environ, SEMANTIC_SCHOLAR_API_KEY="offline")
    def test_doi_retry_read_only_post_and_no_wrong_hit(self):
        self.lib.research["question"]="10.1234/abc"
        self.lib.chem["sources"]=["semantic_scholar"]
        with patch("providers.works",return_value=[]), patch.object(sources,"pause"), \
             patch("providers.time.sleep") as wait, patch("requests.request",side_effect=[
                 response(429),response(body=[dict(paperId="a"*40,title="Wrong",externalIds={"DOI":"10.1234/x"})])
             ]) as req:
            self.lib.run("ask")
            self.assertEqual(req.call_count,2)
            wait.assert_called_once_with(2)
        self.assertEqual(self.lib.results(),[])
        self.assertEqual(self.lib.totals(),(0,0,0))
        self.assertEqual(self.lib.retryable(),[])

    def test_pmc_retry_keeps_query_and_cursor(self):
        logs = []
        page = response(body={"resultList": {"result": [row(5)]}, "nextCursorMark": "next"})
        with patch("chemcrow_tools.scholar2result_llm", return_value="battery") as model, \
             patch("requests.request", side_effect=[requests.ReadTimeout("secret"), requests.ConnectTimeout(), page]) as req, \
             patch("providers.time.sleep") as wait:
            _, papers, cursor = cc.LitSearch(self.cfg["model"], log=logs.append).run(
                "电池", search=None, size=1, cursor="start", years=None)
        model.assert_called_once()
        self.assertEqual((len(papers), cursor), (1, "next"))
        self.assertEqual(req.call_count, 3)
        for attempt in req.call_args_list:
            self.assertEqual(attempt.kwargs["params"]["cursorMark"], "start")
            self.assertEqual(attempt.kwargs["timeout"], (30, 120))
        self.assertEqual(wait.call_args_list, [call(2), call(4)])
        self.assertEqual(len(logs), 2)
        self.assertNotIn("secret", str(logs))

    def test_archive_and_interrupted_pdf_retry_independently(self):
        def interrupted():
            yield b"%PDF-half"
            raise requests.exceptions.ChunkedEncodingError()

        listing, broken, good = response(), response(), response()
        listing.content = b"<List><Contents><Key>PMC5.2/PMC5.2.pdf</Key></Contents></List>"
        broken.iter_content.return_value = interrupted()
        with pymupdf.open() as doc:
            doc.new_page()
            data = doc.tobytes()
        good.iter_content.return_value = [data]
        target = self.root / "5.pdf"
        with patch("requests.request", side_effect=[response(503, **{"Retry-After": "15"}), listing, broken, good]) as req, \
             patch("providers.time.sleep") as wait:
            cc.LitSearch.download("PMC5", target, 1)
        self.assertEqual(wait.call_args_list, [call(15), call(2)])
        self.assertEqual([r.kwargs.get("stream", False) for r in req.call_args_list], [False, False, True, True])
        self.assertTrue(all(r.kwargs["timeout"] == (30, 120) for r in req.call_args_list))
        self.assertEqual(target.read_bytes(), data)
        self.assertFalse(list(self.root.glob("*.part")))

    @patch.dict(os.environ, SEMANTIC_SCHOLAR_API_KEY="")
    def test_pmc_exhaustion_falls_back_once(self):
        item = dict(paper(1), pmcid="PMC1", pmc_pdf=True)
        with patch("requests.request", side_effect=requests.ReadTimeout()) as req, \
             patch("providers.download") as oa, patch("providers.time.sleep") as wait:
            source = self.lib.fetch_file(item, self.root / "1.pdf")
        self.assertEqual((source, req.call_count, wait.call_count, self.lib.used()), ("OpenAlex", 3, 2, 1))
        oa.assert_called_once()

    def test_openalex_retry_charges_each_attempt_and_stops_at_budget(self):
        self.cfg["limits"]["openalex_per_run"] = 3
        limited = response(429, {"error": "rate_limit"}, **{"Retry-After": "7"})
        with patch("providers.key", return_value="offline"), patch("providers.time.sleep") as wait, \
             patch("requests.request", side_effect=[limited, response(body={"results": []}), requests.Timeout()]) as req:
            self.assertEqual(self.lib.openalex_read(cc.providers.works, {"search": "a"}), [])
            with self.assertRaisesRegex(ApiError, "预算"):
                self.lib.openalex_read(cc.providers.works, {"search": "b"})
        self.assertEqual((req.call_count, self.lib.used(), self.lib.counts["openalex"]), (3, 3, 3))
        wait.assert_called_once_with(7)

    def test_no_retry_on_permanent_errors_or_long_wait(self):
        for error in (response(401), response(403), response(404), requests.exceptions.SSLError(),
                      response(429, {"reason": "daily_budget"}), response(429, {"error": "not_enough_credits"}),
                      response(503, **{"Retry-After": "3600"})):
            with self.subTest(error=error), patch("providers.key", return_value="offline"), \
                 patch("requests.request", side_effect=[error]) as req, patch("providers.time.sleep") as wait:
                with self.assertRaises(ApiError):
                    cc.providers.retry_read(lambda: cc.providers.works({"search": "a"}))
                req.assert_called_once()
                wait.assert_not_called()

    def test_openalex_pdf_download_retries(self):
        good = response()
        with pymupdf.open() as doc:
            doc.new_page()
            data = doc.tobytes()
        good.iter_content.return_value = [data]
        target = self.root / "1.pdf"
        with patch("providers.key", return_value="offline"), patch("providers.time.sleep") as wait, \
             patch("requests.request", side_effect=[requests.ConnectionError(), good]) as request:
            self.lib.fetch_file(dict(paper(1), doi=""), target)
        self.assertTrue(request.call_args.args[1].endswith("/W1.pdf"))
        self.assertEqual(target.read_bytes(), data)
        self.assertEqual(self.lib.used(), 2)
        wait.assert_called_once_with(2)

    def test_shared_model_and_independent_search(self):
        model = dict(self.cfg["model"], model="configured-model", structured_output=True)
        response = MagicMock()
        response.json.return_value = {"resultList": {"result": [row(10), row(11)]}, "nextCursorMark": "next"}
        with patch("providers.request", side_effect=[completion('{"search":"sodium cathode"}'),response]) as req, \
             patch("providers.key", return_value="test-token") as key:
            search, papers, cursor = cc.LitSearch(model).run(
                "钠电正极", search=None, size=2, cursor="*", years=(2020,2025))
        key.assert_called_once_with(model["key_env"])
        first, second = req.call_args_list
        self.assertEqual(first.kwargs["json"]["model"], model["model"])
        self.assertTrue(first.args[2].startswith(model["base_url"]))
        self.assertIn("sodium cathode", second.kwargs["params"]["query"])
        self.assertIn("2020 TO 2025", second.kwargs["params"]["query"])
        self.assertNotIn("test-token", str(second))
        self.assertEqual((cursor, papers[0]["abstract"]), ("next", ABSTRACT))

    @patch("chemcrow_tools.scholar2result_llm", return_value="battery")
    @patch.dict(os.environ, SEMANTIC_SCHOLAR_API_KEY="")
    def test_doi_merge_and_source_fallback(self, query):
        with patch("providers.works", side_effect=[[paper(1)], [paper(2)]]), \
             patch("providers.chat", side_effect=screen), patch.object(cc.LitSearch, "download") as get, \
             patch.object(cc.LitSearch, "run", return_value=("q",[cc.normalize(row(3)),cc.normalize(row(1))],"")):
            self.lib.run("ask")
            get.assert_not_called()
            self.assertEqual(self.lib.totals(), (3,3,0))
            first = self.lib.results()[0]
            self.assertEqual(first["id"], "W1")
            self.assertEqual(first["pmcid"], "PMC1")
            self.assertEqual(len(first["sources"]), 2)
            self.assertEqual(self.lib.counts["model"], 2)
            get.side_effect = ApiError("PMC unavailable")
            with patch("providers.download") as oa:
                self.lib.run("download", ["W1"])
                oa.assert_called_once()
                self.assertEqual(oa.call_args.args[0], "W1")

    def test_chem_only_budget_cursor_cache_and_zip_eligibility(self):
        self.cfg["limits"]["openalex_per_run"] = 0
        with patch("providers.chat", side_effect=screen), patch("chemcrow_tools.scholar2result_llm",return_value="q") as q, \
             patch("chemcrow_tools.paper_search",side_effect=[([cc.normalize(row(2))],"next"),
                   ([cc.normalize(row(3)), cc.normalize(row(4))],"")]) as search:
            self.lib.run("ask")
            self.assertEqual(search.call_args.args[2],"next")
            self.assertEqual(len(self.lib.results()),3)
            with Library(self.cfg, self.root, log=lambda _:None) as again:
                again.run("ask")
            q.assert_called_once()
        with patch.object(cc.LitSearch, "download") as dl:
            dl.side_effect = lambda pmcid, path, mb, **kwargs: path.write_bytes(b"local")
            self.lib.run("download", ["PMC2","PMC2"])
            self.lib.run("download", ["PMC2"])
            dl.assert_called_once()
        self.assertEqual(self.lib.counts["openalex"], 0)

    def test_reverse_merge_pdf_fallback(self):
        with self.lib.db:
            self.lib.ingest(cc.normalize(row(1)), {"route":"chemcrow"})
            self.lib.ingest(paper(1), {"route":"semantic"})
        self.lib.decide("PMC1","include")
        with patch.object(fulltext.Resolver, "pmc", return_value=None), \
             patch.object(fulltext.Resolver, "discover", return_value=None), patch("providers.download") as oa:
            self.lib.run("download", ["PMC1"])
            self.assertEqual(oa.call_args.args[0],"W1")

    def test_supplement_old_query_once(self):
        self.lib.put(self.lib.plan_key, dict(PLAN, count=1, terms=["sodium battery"]))
        with self.lib.db:
            self.lib.ingest(paper(1), {"route":"keyword"})
        self.lib.decide("W1", "include")
        with patch("providers.works") as oa, patch("providers.chat",side_effect=screen), \
             patch("chemcrow_tools.scholar2result_llm",side_effect=cc.providers.ModelOutputError("shape")), \
             patch("chemcrow_tools.paper_search",return_value=([cc.normalize(row(2))],"")) as search:
            self.lib.run("ask")
            self.assertEqual(self.lib.totals(), (2,2,0))
            self.assertEqual(search.call_args.args[0],"sodium battery")
            with Library(self.cfg, self.root, log=lambda _:None) as again:
                again.run("ask")
            oa.assert_not_called()
            search.assert_called_once()

    @patch("chemcrow_tools.scholar2result_llm", return_value="battery")
    def test_explicit_pool_includes_both_sources_and_preserves_dual_hit(self, query):
        self.lib.put(self.lib.plan_key,dict(PLAN,count=1,candidate_count=2))
        with patch("providers.works",side_effect=[[paper(1),paper(2)],[paper(3),paper(4)]]), \
             patch("providers.chat",side_effect=screen), \
             patch.object(cc.LitSearch,"run",return_value=("q",[cc.normalize(row(4)),cc.normalize(row(9))],"")):
            self.lib.run("ask")
        self.assertEqual(self.lib.totals(),(2,2,0))
        self.assertEqual(self.lib.results()[0]["openalex_id"],"W4")
        self.assertEqual(self.lib.results()[0]["id"],"PMC4")

    def test_reuse_query_result_when_no_model_budget_for_extra_query(self):
        self.cfg["limits"]["model_per_run"]=1
        with patch("providers.works",side_effect=[[paper(1)],[]]),patch("providers.chat",side_effect=screen), \
             patch.object(cc.LitSearch,"run") as lit:
            self.lib.run("ask")
        lit.assert_not_called()
        self.assertEqual(self.lib.counts["model"],1)
        self.assertEqual(self.lib.results()[0]["id"],"W1")

    @patch("chemcrow_tools.scholar2result_llm", return_value="battery")
    def test_chem_failure_preserves_openalex(self, query):
        with patch("providers.works",side_effect=[[paper(1)],[]]), patch("providers.chat",side_effect=screen), \
             patch.object(cc.LitSearch,"run",side_effect=ApiError("offline")):
            self.lib.run("ask")
        self.assertEqual(self.lib.results()[0]["id"],"W1")
        self.assertIn("ChemCrow",self.lib.warnings[0])

    def test_guard_and_pdf_archive(self):
        for item in [row(3, pmcid="../3"), row(2, abstractText=""),
                     row(4,pubTypeList={"pubType":["Retracted Publication"]})]:
            self.assertIsNone(cc.normalize(item))
        with self.assertRaises(ApiError):
            cc.LitSearch.download("../etc",self.root/"x",1)
        listing = MagicMock()
        listing.__enter__.return_value = listing
        listing.content = b'<ListBucketResult xmlns="urn:s3"><Contents><Key>PMC5.2/PMC5.2.pdf</Key></Contents></ListBucketResult>'
        file = MagicMock()
        target = self.root/"p.pdf"
        with patch("providers.request",side_effect=[listing,file,listing,file]) as req:
            file.iter_content.return_value=[b"<html>access denied</html>"]
            with self.assertRaises(ApiError):
                cc.LitSearch.download("PMC5",target,2)
            self.assertFalse(target.exists())
            with pymupdf.open() as doc:
                doc.new_page()
                file.iter_content.return_value=[doc.tobytes()]
            cc.LitSearch.download("PMC5",target,2)
            self.assertTrue(target.exists())
            self.assertTrue(req.call_args.args[2].endswith("/PMC5.2/PMC5.2.pdf"))

    def test_closed_med_and_preprints_enter_without_full_text(self):
        items = [row(1, pmcid="", source="MED", id="123", isOpenAccess="N", hasPDF="N"),
                 row(2, pmcid="", source="PPR", id="PPR23", hasPDF="N")]
        page = response(body={"resultList":{"result":items}})
        with patch("requests.request", return_value=page) as req:
            rows, _ = cc.paper_search("cathode", 2, "*", None)
        q = req.call_args.kwargs["params"]["query"]
        self.assertNotIn("OPEN_ACCESS", q)
        self.assertNotIn("HAS_PDF", q)
        self.assertEqual(rows[0]["pmid"], "123")
        self.assertTrue(rows[1]["preprint"])
        with patch("providers.chat", side_effect=screen), patch.object(fulltext.Resolver, "download") as fetch:
            self.lib.store_round([(rows, {"route":"chemcrow"})], None, None, 0, {}, None)
            self.lib.screen()
            fetch.assert_not_called()
        self.assertEqual(len(self.lib.results()), 2)
        self.assertTrue(all(r["pdf"] == "lookup" for r in self.lib.results()))
        selected = rows[0]["id"]
        self.assertEqual(self.lib.check_selection([selected]), [selected])
        self.assertEqual(self.lib.used(), 0)

    @patch.dict(os.environ, SEMANTIC_SCHOLAR_API_KEY="  ")
    def test_no_key_skips_s2_search_lookup_and_wait(self):
        self.cfg["chemcrow"]["sources"].append("semantic_scholar")
        p = dict(paper(5), available=False, s2_id="a"*40)
        with patch("chemcrow_tools.scholar2result_llm", return_value="battery"), \
             patch("chemcrow_tools.paper_search", return_value=([], "")), \
             patch.object(sources, "page", return_value=([], None)) as page, \
             patch("providers.works", return_value=[]) as oa, \
             patch.object(fulltext, "epmc_lookup", return_value={}), \
             patch.object(fulltext, "semantic_links") as lookup, patch("providers.time.sleep") as wait:
            self.lib.run("ask")
            self.assertEqual(oa.call_count, 2)
            page.assert_not_called()
            self.assertEqual(self.lib.counts["source_hits"], {"europepmc":0})
            self.assertFalse(fulltext.discoverable({"s2_id":p["s2_id"]}))
            with self.assertRaisesRegex(ApiError, "未找到公开 PDF"):
                self.lib.fetch_file(p, self.root/"x.pdf")
            lookup.assert_not_called()
            with self.assertRaisesRegex(ApiError, "暂停"):
                sources.s2_get("/search", {})
            wait.assert_not_called()

    @patch.dict(os.environ, SEMANTIC_SCHOLAR_API_KEY="offline")
    def test_independent_paging_and_multisource_merge(self):
        self.cfg["chemcrow"]["sources"].append("semantic_scholar")
        seen = []
        def get(s, q, size, offset, years, log, *, network):
            seen.append((s, q, offset))
            if not offset:
                return [dict(paper(1), id="L12", available=False, s2_id="a"*40)], 2
            return [dict(paper(3), id="L3", available=False)], None
        with patch("chemcrow_tools.scholar2result_llm", return_value="battery") as model, \
             patch("chemcrow_tools.paper_search", return_value=([cc.normalize(row(2)),cc.normalize(row(1))],"")), \
             patch.object(sources, "page", side_effect=get), patch("providers.chat", side_effect=screen), \
             patch("providers.works", side_effect=[[paper(1)], ApiError("HTTP 429")]) as oa:
            self.lib.run("ask")
        model.assert_called_once()
        self.assertEqual(oa.call_count, 2)
        self.assertIn(("semantic_scholar", "battery", 2), seen)
        self.assertEqual(len(seen), 2)
        self.assertIn("429", self.lib.warnings[0])
        self.assertEqual(self.lib.totals(), (3,3,0))
        p = self.lib.results()[0]
        self.assertEqual((p["id"], p["s2_id"]), ("W1", "a"*40))
        self.assertEqual(len(p["sources"]), 3)

    @patch.dict(os.environ, SEMANTIC_SCHOLAR_API_KEY="offline")
    def test_source_normalization_and_year_filters(self):
        s2 = response(body={"data":[dict(paperId="a"*40, title="title", year=2023, abstract=ABSTRACT,
                     externalIds={"DOI":"10.1234/TEST", "PubMed":"322"})], "next":4})
        with patch("requests.request", return_value=s2) as req, patch.object(sources, "pause"):
            rows, nxt = sources.page("semantic_scholar", "battery", 1, 0, (2020,2025), None)
            self.assertEqual((rows[0]["doi"],nxt), ("10.1234/test",4))
            self.assertIn("2020", str(req.call_args.kwargs["params"]))
            self.assertEqual(req.call_args.kwargs["headers"]["x-api-key"], "offline")

    def test_selected_doi_pdf_mapping(self):
        r = cc.normalize(row(8, pmcid="", hasPDF="N"))
        with self.lib.db:
            self.lib.ingest(r, {"route":"chemcrow"})
        self.lib.decide(r["id"], "include")
        with patch.object(fulltext.Resolver, "discover", return_value=None), \
             patch("providers.works", return_value=[paper(8)]), patch("providers.download") as dl:
            self.lib.run("download",[r["id"]])
            self.assertEqual(dl.call_args.args[0],"W8")
        self.assertEqual(self.lib.results()[0]["openalex_id"], "W8")
        self.assertEqual(self.lib.used(),2)

    def test_native_preprint_downloads(self):
        for doi, journal, match in [("10.1101/2020.01.01.123","bioRxiv","biorxiv.org/content/"),
                                    ("10.1101/2020.02.02.122","medRxiv","medrxiv.org/content/")]:
            p = dict(paper(5,doi), available=True, journal=journal)
            data = {"collection":[{"doi":doi,"server":journal,"version":"2"}]}
            with patch.object(fulltext, "json_get",return_value=data), patch.object(public_pdf,"fetch") as dl:
                label = self.lib.fetch_file(p,self.root/"x.pdf")
                self.assertIn(journal,label)
                self.assertIn(match,dl.call_args.args[0])
        self.assertEqual(self.lib.used(),0)

    @patch.dict(os.environ, SEMANTIC_SCHOLAR_API_KEY="offline")
    def test_discovery_links_and_fallback(self):
        p = dict(paper(1,"10.1234/abc"), pmid="25", available=True)
        linkout = response()
        linkout.content = (b"<root><ObjUrl><Url>https://example.org/free</Url><Attribute>free resource</Attribute>"
                           b"<Category>Full Text Sources</Category></ObjUrl></root>")
        s2 = {"openAccessPdf":{"url":"https://example.org/from-s2"}}
        with patch.object(fulltext,"epmc_lookup",return_value={}), patch("requests.request",return_value=linkout), \
             patch.object(sources,"s2_get",return_value=s2), \
             patch.object(public_pdf,"fetch",side_effect=[ApiError("locked"),None]) as dl:
            self.assertIn("Semantic Scholar",self.lib.fetch_file(p,self.root/"x.pdf"))
            self.assertEqual([c.args[0] for c in dl.call_args_list],
                             ["https://example.org/free","https://example.org/from-s2"])
            self.assertEqual(self.lib.used(), 0)

    def test_open_copy_after_pmc_failure_with_no_openalex_budget(self):
        self.cfg["limits"]["openalex_per_run"] = 0
        p = dict(paper(1,"10.1234/abc"), pmcid="PMC1", pmc_pdf=True)
        with self.lib.db:
            self.lib.ingest(p, {"route":"keyword"})
        self.lib.decide("W1","include")
        link = dict(availabilityCode="OA", documentStyle="pdf", url="https://example.org/open.pdf")
        row = dict(pmcid="PMC1", fullTextUrlList={"fullTextUrl":[link]})
        with patch.object(cc.LitSearch,"download",side_effect=ApiError("missing")) as pmc, \
             patch.object(fulltext,"epmc_lookup",return_value=row), \
             patch.object(public_pdf,"fetch",side_effect=lambda url,path,mb: path.write_bytes(b"cached")) as dl, \
             patch.object(fulltext,"semantic_links") as s2, patch("providers.download") as oa:
            self.lib.download(["W1"])
            self.lib.download(["W1"])
            pmc.assert_called_once()
            dl.assert_called_once()
            s2.assert_not_called()
            oa.assert_not_called()
            self.assertEqual(self.lib.used(),0)
            self.assertEqual(self.lib.results()[0]["pdf_source"],"Europe PMC")

    @patch.dict(os.environ, SEMANTIC_SCHOLAR_API_KEY="offline")
    def test_openalex_last_for_known_file_and_doi_lookup(self):
        for known in (True, False):
            events = []
            p = dict(paper(1,"10.1234/abc"), id="W1" if known else "L1", available=known, pmid="23")
            with patch.object(fulltext,"epmc_lookup",side_effect=lambda _:events.append("epmc")), \
                 patch.object(fulltext,"pubmed_links",side_effect=lambda _:events.append("pubmed")), \
                 patch.object(fulltext,"semantic_links",side_effect=lambda _:events.append("s2")), \
                 patch("providers.works",side_effect=lambda _:events.append("doi") or [paper(1,p["doi"])]), \
                 patch("providers.download",side_effect=lambda *args:events.append("pdf")):
                origin = self.lib.fetch_file(p, self.root/"1.pdf")
            self.assertEqual(origin, "OpenAlex")
            self.assertEqual(events, ["epmc","pubmed","s2"] + (["pdf"] if known else ["doi","pdf"]))
        self.assertEqual(self.lib.used(),3)

    def test_removed_hosts_not_contacted_via_external_links(self):
        with patch.object(public_pdf.socket, "getaddrinfo") as dns:
            for host in ("chemrxiv.org", "www.chemrxiv.org", "api.unpaywall.org", "Unpaywall.org.",
                         "arxiv.org", "export.arxiv.org"):
                with self.subTest(host=host), self.assertRaisesRegex(ApiError, "停用"):
                    public_pdf.destination("https://" + host + "/paper.pdf")
            dns.assert_not_called()

    @patch.dict(os.environ, SEARCH_HTTPS_PROXY="http://proxy.test:3128", SEMANTIC_SCHOLAR_API_KEY="offline")
    def test_search_switches_on_transport_only_and_preserves_request(self):
        net = sources.SearchNetwork()
        result = response(body={"data": []})
        with patch.object(sources, "pause"), patch("providers.time.sleep") as wait, \
             patch("requests.request", side_effect=[requests.ReadTimeout(),requests.ConnectionError(),result]) as req:
            sources.page("semantic_scholar", "battery", 3, 9, None, None, network=net)
            self.assertEqual(wait.call_args_list, [call(2),call(4)])
            self.assertEqual([c.kwargs.get("proxies") for c in req.call_args_list],
                             [None, {"https":"http://proxy.test:3128"}, None])
            for c in req.call_args_list:
                self.assertEqual(c.kwargs["params"]["offset"],9)
                self.assertEqual(c.kwargs["timeout"],(30,30))
            self.assertTrue(net.serial.is_set())
        net = sources.SearchNetwork()
        with patch.object(sources, "pause"), patch("providers.time.sleep") as wait, \
             patch("requests.request", side_effect=[response(429, **{"Retry-After":"8"}),result]) as req:
            sources.page("semantic_scholar", "battery", 3, 9, None, None, network=net)
            self.assertFalse(net.serial.is_set())
            self.assertTrue(all("proxies" not in c.kwargs for c in req.call_args_list))
            wait.assert_called_once_with(8)

    @patch.dict(os.environ, SEARCH_HTTPS_PROXY="http://proxy.test:3128")
    def test_parallel_search_serializes_failed_attempts(self):
        net = sources.SearchNetwork()
        first = threading.Barrier(3, timeout=5)
        running = threading.Lock()
        sleep = time.sleep
        def fetch(**opts):
            if not opts:
                first.wait()
                raise cc.providers.TransportError("timeout")
            self.assertTrue(running.acquire(blocking=False))
            try:
                sleep(0.02)
                return 1
            finally:
                running.release()
        with patch("providers.time.sleep"), ThreadPoolExecutor(3) as pool:
            self.assertEqual(list(pool.map(lambda s: net.read(s, fetch), ["a","b","c"])),[1,1,1])

    def test_retired_route_cannot_retry_and_history_preserved(self):
        from app import visible_summary
        from settings import LITERATURE_SOURCES
        self.assertEqual(set(LITERATURE_SOURCES), {"europepmc", "semantic_scholar"})
        self.lib.put(self.lib.plan_key, PLAN)
        old = dict(status="ChemCrow · arXiv 检索未完成（arXiv HTTP 429，已重试 2 次）",
                   failed_routes=["arxiv"], source_hits={"arxiv": 3, "europepmc": 10})
        self.lib.put("summary", old)
        self.assertEqual(visible_summary(self.lib.get("summary")),
                         dict(status="已完成", failed_routes=[], source_hits={"europepmc": 10}))
        self.assertEqual(visible_summary(dict(status=old["status"] + "。语义检索未完成")),
                         dict(status="语义检索未完成"))
        self.assertEqual(self.lib.retryable(), [])
        with self.assertRaises(ValueError):
            self.lib.run("retry", ["arxiv"])
        self.assertEqual(self.lib.get("summary"), old)

    @patch.dict(os.environ, SEMANTIC_SCHOLAR_API_KEY="offline")
    def test_scholar_external_id_does_not_trigger_retired_download(self):
        with patch.object(fulltext, "semantic_links", return_value={"externalIds": {"ArXiv": "2301.12345"}}), \
             patch.object(public_pdf, "fetch") as download:
            resolver = fulltext.Resolver(lambda _: None, 1, set())
            self.assertIsNone(resolver.discover({"s2_id": "a"*40}))
            download.assert_not_called()

    @patch.dict(os.environ, SEMANTIC_SCHOLAR_API_KEY="offline")
    def test_retry_only_failed_source_even_with_cached_target(self):
        self.cfg["chemcrow"]["sources"].append("semantic_scholar")
        self.lib.put(self.lib.plan_key, dict(PLAN,count=1))
        with patch("chemcrow_tools.scholar2result_llm", return_value="battery"), \
             patch("providers.works",side_effect=[[paper(1)],[]]), patch("providers.chat",side_effect=screen), \
             patch("chemcrow_tools.paper_search", side_effect=ApiError("timeout")), \
             patch.object(sources,"page",side_effect=ApiError("timeout")):
            self.lib.run("ask")
        self.assertEqual(set(self.lib.retryable()),{"semantic_scholar","europepmc"})
        with Library(self.cfg, self.root, log=lambda _:None) as lib, \
             patch("providers.works",side_effect=AssertionError("unexpected OpenAlex")), \
             patch("chemcrow_tools.scholar2result_llm",side_effect=AssertionError("unexpected planning")), \
             patch("providers.chat",side_effect=screen) as llm, \
             patch.object(sources, "page",return_value=([paper(1),paper(2)], 2)) as page:
            lib.run("retry",["semantic_scholar"])
            self.assertEqual(page.call_count,1)
            self.assertEqual(page.call_args.args[:4],("semantic_scholar","battery",1,0))
            self.assertEqual(lib.retryable(),["europepmc"])
            self.assertEqual(lib.get("summary")["new_includes"],["W2"])
            self.assertEqual(lib.get("summary")["prior_candidates"],1)
            self.assertEqual(lib.get("summary")["new"],1)
            llm.assert_called_once()
            with self.assertRaises(ValueError):
                lib.run("retry",["semantic_scholar"])

    def test_retry_failed_cursor_without_replaying_first_page(self):
        with patch("chemcrow_tools.scholar2result_llm",return_value="battery"), \
             patch("providers.works",return_value=[]),patch("providers.chat",side_effect=screen), \
             patch("chemcrow_tools.paper_search",side_effect=[([cc.normalize(row(7))],"next"),ApiError("timeout")]):
            self.lib.run("ask")
        self.assertEqual(self.lib.retryable(),["europepmc"])
        self.lib.put("summary",{"status":"ChemCrow · Europe PMC 检索未完成（ReadTimeout）"})
        with Library(self.cfg,self.root,log=lambda _:None) as lib, \
             patch("chemcrow_tools.paper_search",return_value=([],"")) as page:
            lib.run("retry",["europepmc"])
            self.assertEqual(page.call_args.args[2],"next")
            self.assertEqual(lib.retryable(),[])
            self.assertEqual(lib.counts["openalex"],0)
            self.assertEqual(lib.counts["model"],0)

    def test_openalex_retry_respects_pool_and_does_not_repeat_success(self):
        self.cfg["chemcrow"]["enabled"]=False
        self.lib.put(self.lib.plan_key, dict(PLAN,count=1,candidate_count=1))
        with patch("providers.works",side_effect=[[paper(2)],ApiError("HTTP 503")]), \
             patch("providers.chat",side_effect=screen):
            self.lib.run("ask")
        with Library(self.cfg,self.root,log=lambda _:None) as lib, \
             patch("providers.works",return_value=[paper(3),paper(2)]) as oa:
            lib.run("retry",["semantic"])
            oa.assert_called_once()
            self.assertIn("search.semantic", oa.call_args.args[0])
            self.assertEqual(lib.totals(),(1,1,0))
            self.assertEqual(len(lib.results()[0]["sources"]),2)
            self.assertEqual(lib.retryable(),[])

    @patch.dict(os.environ, PDF_HTTPS_PROXY="http://host.docker.internal:7897")
    def test_pdf_proxy_pins_address_and_keeps_tls_hostname(self):
        with public_pdf.pdf_pool("example.org", "1.1.1.1") as pool:
            self.assertEqual((pool.proxy.host, pool.proxy.port), ("host.docker.internal", 7897))
            self.assertEqual((pool.host, pool.port), ("1.1.1.1", 443))
            self.assertEqual(pool.conn_kw["server_hostname"], "example.org")
            self.assertEqual(pool.assert_hostname, "example.org")
            self.assertEqual(pool.cert_reqs, "CERT_REQUIRED")

    @patch.dict(os.environ, PDF_HTTPS_PROXY="")
    def test_external_redirect_blocks_private_addresses(self):
        raw = MagicMock(status=302, headers={"Location":"https://127.0.0.1/secret"})
        with patch.object(public_pdf.socket,"getaddrinfo",side_effect=[[(0,0,0,0,("1.1.1.1",443))],
                                                                       [(0,0,0,0,("127.0.0.1",443))]]), \
             patch.object(public_pdf.urllib3,"HTTPSConnectionPool") as pool:
            pool.return_value.__enter__.return_value.urlopen.return_value = raw
            with self.assertRaises(ApiError):
                public_pdf.fetch("https://example.org/data",self.root/"test.pdf",5)
            self.assertEqual(pool.call_count,1)
            self.assertEqual(pool.call_args.args[0],"1.1.1.1")
