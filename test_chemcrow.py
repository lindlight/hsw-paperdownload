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
import providers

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
    def test_title_markup_and_escaped_tags(self):
        for title in ("Mn<sup>2+</sup>", "Mn&lt;sup&gt;2+&lt;/sup&gt;",
                      "Mn&amp;lt;sup&amp;gt;2+&amp;lt;/sup&amp;gt;"):
            record = cc.normalize(row(1, title=title))
            self.assertEqual(record["title"], "Mn²⁺")
            self.assertEqual(record["title_parts"], [("Mn", []), ("2+", ["sup"])])

    def test_title_formatting_is_text_only_outside_supported_styles(self):
        from chemcrow_tools.titles import title_fields
        text = ('<jats:italic>in situ</jats:italic> ZnSO<sub data-test="ignored">4</sub> '
                '&amp; 0<x<1, p &gt; 0.5<script>hidden</script><img src="untrusted">')
        fields = title_fields(text)
        self.assertEqual(fields["title"], "in situ ZnSO₄ & 0<x<1, p > 0.5")
        self.assertIn(("in situ", ["i"]), fields["title_parts"])
        self.assertIn(("4", ["sub"]), fields["title_parts"])
        self.assertNotIn("untrusted", str(fields))
        self.assertEqual(title_fields("1 < 2 & 3 > 2"), {"title":"1 < 2 & 3 > 2"})
        self.assertEqual(title_fields("<b>x</b><y and z>0")["title"], "x<y and z>0")

    def test_legacy_titles_formatted_without_rewriting_database(self):
        self.lib.ingest(paper(1), {"route":"keyword"})
        self.lib.decide("W1", "include")
        raw = "H<sub>2</sub>O"
        with self.lib.db:
            self.lib.db.execute("UPDATE records SET paper=json_set(paper,'$.title',?)", (raw,))
        self.assertEqual(self.lib.results()[0]["title"], "H₂O")
        self.assertEqual(self.lib.records()[0]["title"], raw)

    @patch.dict(os.environ, LIBRARY_DIRECT_FALLBACK="1", HTTPS_PROXY="http://proxy.test:7897")
    def test_tls_eof_retries_direct_without_disabling_verification(self):
        with patch.object(providers, "_direct_until", {}), patch("providers.time.sleep"), \
             patch("providers.key", return_value="offline"), patch("requests.request", side_effect=[
                 requests.exceptions.SSLError("UNEXPECTED_EOF_WHILE_READING: EOF occurred"),
                 response(body={"results":[]}), response(body={"resultList":{"result":[]}})]) as http:
            self.lib.openalex_read(providers.works, {"search":"battery"})
            doi_lookup.europe(["10.1234/a"])
            first, second, other = http.call_args_list
            self.assertNotIn("proxies", first.kwargs)
            self.assertEqual(second.kwargs["proxies"]["https"], "")
            self.assertNotIn("proxies", other.kwargs)
            self.assertTrue(all(c.kwargs.get("verify", True) for c in http.call_args_list))
            self.assertEqual(self.lib.used(), 2)

    @patch.dict(os.environ, LIBRARY_DIRECT_FALLBACK="1", HTTPS_PROXY="http://proxy.test:7897")
    def test_tls_cert_failure_is_final_and_never_changes_routes(self):
        with patch.object(providers, "_direct_until", {}) as paths, patch("providers.time.sleep") as sleep, \
             patch("requests.request",side_effect=requests.exceptions.SSLError("CERTIFICATE_VERIFY_FAILED https://x/?api_key=secret")) as http:
            with self.assertRaisesRegex(ApiError, "证书") as caught:
                self.lib.network.read("Europe PMC", lambda **opts:doi_lookup.europe(["10.1234/a"], **opts))
            self.assertNotIn("secret", str(caught.exception))
            self.assertEqual(paths, {})
            http.assert_called_once()
            sleep.assert_not_called()

    def test_doi_middle_batch_interrupted_later_batches_still_processed(self):
        ids = [f"10.1000/test{i}" for i in range(52)]
        self.lib.research["question"] = "\n".join(ids)
        self.lib.chem["enabled"] = False
        def works(params):
            group = params["filter"].removeprefix("doi:").replace("https://doi.org/", "").split("|")
            if group == ids[20:40]:
                raise providers.TransportError("TLS interruption")
            return [paper(ids.index(doi)+1, doi) for doi in group]
        with patch("providers.works", side_effect=works), patch("providers.time.sleep"):
            self.lib.run("ask")
        self.assertEqual([p["doi"] for p in self.lib.results()], ids[:20]+ids[40:])
        self.assertEqual(list(self.lib.counts["doi_errors"]["openalex_doi"]), ids[20:40])
        self.assertEqual(self.lib.used(), 5)

    @patch.dict(os.environ, SEMANTIC_SCHOLAR_API_KEY="offline")
    def test_background_reuses_exact_checks_and_batches_remaining_links(self):
        papers = [dict(paper(i, f"10.1000/test{i}"), available=False) for i in range(52)]
        self.lib.scholar_checked.update(p["doi"] for p in papers[:26])
        with patch.object(fulltext, "semantic_links", return_value={}) as fetch, \
             patch.object(fulltext, "epmc_lookup", return_value={}):
            self.lib.prepare_scholar_links(papers, None)
            self.assertEqual([len(c.args[0]) for c in fetch.call_args_list], [20,6])
            for p in papers:
                fulltext.Availability(1).check(p)
            self.assertEqual(fetch.call_count, 2)

    @patch.dict(os.environ, SEMANTIC_SCHOLAR_API_KEY="offline")
    def test_legacy_empty_link_expires_and_only_refreshes_once(self):
        self.lib.ingest(dict(paper(1,"10.1234/legacy"),s2_pdf=""), {"route":"local"})
        self.lib.decide("W1","include")
        with patch.object(fulltext,"semantic_links",return_value={"DOI:10.1234/legacy":{}}) as lookup:
            with patch("library.today",return_value="2026-01-01"):
                self.lib.prepare_scholar_links(self.lib.results(), None)
                self.lib.prepare_scholar_links(self.lib.results(), None)
                lookup.assert_not_called()
            with patch("library.today",return_value="2026-01-02"):
                self.lib.prepare_scholar_links(self.lib.results(), None)
                self.lib.prepare_scholar_links(self.lib.results(), None)
                lookup.assert_called_once_with(["DOI:10.1234/legacy"])

    def test_queued_lookup_rechecks_cooldown_and_recovers(self):
        host = "api.semanticscholar.org"
        waiting, resume = threading.Event(), threading.Event()
        advance = self.pacer.sleep

        def wait(seconds):
            waiting.set()
            self.assertTrue(resume.wait(4))
            advance(seconds)

        self.pacer.sleep = wait
        self.pacer.wait(host)
        with ThreadPoolExecutor(1) as pool:
            queued = pool.submit(self.pacer.wait, host)
            try:
                self.assertTrue(waiting.wait(3))
                self.pacer.received(host, 429, 9)
                self.pacer.wait("www.ebi.ac.uk")
                self.assertEqual(self.now, 0)
            finally:
                resume.set()
            queued.result(timeout=4)
        self.assertAlmostEqual(self.now, 9)
        for gap in (2.30, 2.30, 1.15):
            before = self.now
            self.pacer.received(host, 200, 0)
            self.pacer.wait(host)
            self.assertAlmostEqual(self.now - before, gap)

    @patch.dict(os.environ, SEMANTIC_SCHOLAR_API_KEY="offline")
    def test_doi_and_pdf_share_scholar_cooldown(self):
        with patch("requests.request", side_effect=[response(429, **{"Retry-After":"10"}),
                                                     response(body=[None])]) as http:
            with self.assertRaises(providers.RateLimited):
                doi_lookup.scholar(["10.1234/abc"])
            fulltext.semantic_links(["DOI:10.1234/abc"])
            self.assertEqual(http.call_count, 2)
            self.assertEqual(self.now, 10)

    def test_openalex_download_and_search_share_limit(self):
        with patch("requests.request", return_value=response(body={})) as http:
            for kind in ("search.semantic", "search", "search.semantic"):
                providers.request("OpenAlex", "GET", "https://api.openalex.org/works", params={kind: "x"})
            self.assertAlmostEqual(self.now, 1.1)
            providers.request("OpenAlex PDF", "GET", "https://content.openalex.org/file.pdf")
            self.assertAlmostEqual(self.now, 1.35)
            http.return_value = response(429, **{"Retry-After":"300"})
            with self.assertRaises(providers.RateLimited):
                providers.request("OpenAlex", "GET", "https://api.openalex.org/works")
            with self.assertRaisesRegex(ApiError, "300"):
                providers.request("OpenAlex PDF", "GET", "https://content.openalex.org/file.pdf")
            with self.assertRaisesRegex(ApiError, "300"):
                self.lib.openalex_read(providers.works, {"search": "test"})
            self.assertEqual(self.lib.used(), 0)
            self.assertEqual(http.call_count, 5)

    def test_model_retries_only_explicit_rate_rejection(self):
        reply = response(body={"choices":[{"message":{"content":'{"search":"energy storage"}'}}]})
        with patch("providers.key",return_value="offline"), patch("providers.time.sleep", side_effect=self.pacer.sleep), \
             patch("requests.request",side_effect=[response(429, **{"Retry-After":"6"}), reply, requests.ReadTimeout()]) as http:
            self.assertEqual(self.lib.literature_query({}), "energy storage")
            self.assertEqual(self.now, 6)
            self.assertEqual(self.lib.counts["model"], 2)
            with self.assertRaises(providers.TransportError):
                self.lib.model_result(providers.PLAN, {})
            self.assertEqual(http.call_count, 3)

    def test_only_confirmed_files_selectable_during_web_probe(self):
        import app
        from functools import partial

        self.lib.research["question"] = "10.1000/test,10.1000/ready"
        p = dict(paper(1, "10.1000/test"), id="L1", available=False)
        ready = dict(paper(2, "10.1000/ready"), id="PMC2", available=False, pmc_pdf=True, pmcid="PMC2")
        started, resume = threading.Event(), threading.Event()

        def probe(item):
            started.set()
            resume.wait(6)
            return {"pdf_hint": "test"}

        with patch.object(app, "DATA", self.root), patch.object(app, "Library", partial(Library, root=self.root)), \
             patch.object(app, "job", {"id":"demo", "action":"ask"}), patch.object(app, "guard", threading.Lock()), \
             patch.object(doi_lookup, "europe", return_value=[p,ready]), patch.object(fulltext.Availability, "check", side_effect=probe):
            app.guard.acquire()
            worker = threading.Thread(target=app.background, args=("ask", self.cfg, None))
            worker.start()
            try:
                self.assertTrue(started.wait(4), app.job)
                self.assertFalse(app.guard.locked())
                self.assertIn("demo", app.checks)
                self.assertEqual(self.lib.results()[0]["pdf"], "lookup")
                with self.assertRaises(ValueError):
                    self.lib.check_selection(["L1", "PMC2"])
                with patch.object(self.lib, "fetch_file", side_effect=lambda p, path: path.write_bytes(b"test") and "Cached"):
                    self.lib.run("download", ["PMC2"])
            finally:
                resume.set()
                worker.join(7)
            self.assertFalse(worker.is_alive())
            self.assertNotIn("demo", app.checks)
            self.assertEqual([item["pdf"] for item in self.lib.results()], ["ready", "saved"])
            self.assertEqual(self.lib.check_selection(["L1", "PMC2"]), ["L1"])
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

    @patch.dict(os.environ, SEMANTIC_SCHOLAR_API_KEY="")
    def test_parallel_download_keeps_each_doi_and_failure(self):
        self.lib.limits.update(openalex_per_run="auto", openalex_per_day="auto")
        for n in range(1, 4):
            p = dict(paper(n, f"10.1234/test{n}"), id=f"L{n}", available=False, pmcid=f"PMC{n}", pmc_pdf=True)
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

        with patch.object(fulltext.Resolver, "pmc", return_value=None), \
             patch.object(fulltext.Resolver, "discover", return_value=None), \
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
        self.now = 0
        def advance(seconds):
            self.now += seconds
        self.pacer = providers.RequestPacer(lambda: self.now, advance)
        self.enterContext(patch("providers.pacer", self.pacer))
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
             patch("requests.request",side_effect=respond) as req, \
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

    @patch.dict(os.environ, SEMANTIC_SCHOLAR_API_KEY="offline")
    def test_all_sources_free_or_batch_openalex_only_for_unconfirmed(self):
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
                p.pop("s2_pdf")
            self.lib.ingest(p,{"route":"semantic_scholar" if n != 5 else "europepmc"})
            self.lib.decide(p["id"],"include",score=95-n)
        self.lib.put("targets",{"count":5})
        def header(url, target, max_mb, *, probe):
            self.assertIsNone(target)
            self.assertTrue(probe)
            if url.endswith("paywall"):
                raise ApiError("not a PDF")
        with patch.object(cc.LitSearch,"archive_pdf",return_value=("pdf",{})) as listing, \
             patch.object(fulltext,"semantic_links",return_value={}) as links, \
             patch.object(fulltext,"epmc_lookup",return_value={}), \
             patch.object(fulltext,"pubmed_links",return_value=["https://example.org/free.pdf"]), \
             patch.object(public_pdf,"fetch",side_effect=header), \
             patch("providers.works",return_value=[paper(3,"10.1234/test3"),dict(paper(4,"10.1234/test4"),available=False)]) as oa, \
             patch("providers.download") as download:
            self.lib.check_pdfs()
            links.assert_called_once_with(["DOI:10.1234/test5"])
            listing.assert_called_once_with("PMC1",probe=True)
            download.assert_not_called()
            oa.assert_called_once()
            self.assertEqual(oa.call_args.args[0]["filter"],
                "doi:https://doi.org/10.1234/test3|https://doi.org/10.1234/test4|https://doi.org/10.1234/test5")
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

    @patch.dict(os.environ, SEMANTIC_SCHOLAR_API_KEY="offline")
    def test_scholar_pdf_checks_only_final_results_and_preserves_them_on_error(self):
        self.lib.put("targets",{"count":1})
        for n in (1,2):
            p=dict(paper(n, f"10.1234/{n}"),id=f"L{n}",s2_id="a"*40,available=False)
            self.lib.ingest(p,{"route":"semantic_scholar"})
            self.lib.decide(p["id"],"include",score=99-n)
        with patch.object(fulltext.Availability,"check",side_effect=ApiError("timeout")) as probe, \
             patch.object(fulltext,"semantic_links",side_effect=ApiError("timeout")), \
             patch("providers.works",side_effect=ApiError("timeout")):
            self.lib.check_pdfs()
            probe.assert_called_once()
            self.assertEqual(probe.call_args.args[0]["id"],"L1")
        self.assertEqual(self.lib.results()[0]["pdf"],"lookup")
        self.assertEqual(self.lib.totals(),(2,2,0))
        self.assertIn("补查未完成",self.lib.warnings[0])

    def test_challenge_after_redirect_only_cools_final_pdf_host(self):
        redirect = MagicMock(status=302, headers={"Location":"https://publisher.example/secret?token=private"})
        denied = MagicMock(status=403, headers={"cf-mitigated":"challenge"})
        good = MagicMock(status=200, headers={})
        good.read.return_value = b"%PDF-1.5"
        with patch.object(public_pdf.socket, "getaddrinfo", return_value=[(0,0,0,0,("1.1.1.1",443))]) as dns, \
             patch.object(public_pdf, "pdf_pool") as pool, patch("providers.time.sleep") as sleep:
            get = pool.return_value.__enter__.return_value.urlopen
            get.side_effect = [redirect, denied, good, good]
            self.assertIsNone(fulltext.Availability(5).pdf("Europe PMC", "https://index.example/link"))
            with self.assertRaises(providers.BrowserChallenge) as exc:
                providers.retry_read(lambda: public_pdf.fetch("https://PUBLISHER.example./other", self.root/"x", 5))
            self.assertIn("publisher.example", str(exc.exception))
            self.assertNotIn("private", str(exc.exception))
            self.assertEqual(dns.call_count, 2)
            public_pdf.fetch("https://index.example/other", None, 5, probe=True)
            self.now = 299
            with self.assertRaises(providers.BrowserChallenge):
                public_pdf.fetch("https://publisher.example/other", None, 5, probe=True)
            self.assertEqual(self.now, 299)
            self.assertEqual(get.call_count, 3)
            self.now = 300
            public_pdf.fetch("https://publisher.example/other", None, 5, probe=True)
            self.assertEqual(get.call_count, 4)
            sleep.assert_not_called()

    def test_challenge_falls_back_silently_and_honors_retry_after(self):
        logs = []
        self.lib.log = logs.append
        p = dict(paper(1), epmc_links=["https://blocked.example/a", "https://blocked.example/b"],
                 oa_pdf_url="https://open.example/c")
        target = self.root/"result.pdf"
        with patch.object(public_pdf.socket, "getaddrinfo", return_value=[(0,0,0,0,("1.1.1.1",443))]), \
             patch.object(public_pdf, "pdf_pool") as pool, \
             patch("providers.save_content", side_effect=lambda response,path,mb: path.write_bytes(b"verified")):
            get = pool.return_value.__enter__.return_value.urlopen
            get.side_effect = [MagicMock(status=403, headers={"cf-mitigated":"challenge","Retry-After":"480"}),
                               MagicMock(status=200, headers={})]
            self.assertEqual(self.lib.fetch_file(p, target), "OpenAlex · 开放链接")
            self.assertEqual(target.read_bytes(), b"verified")
            self.assertEqual([c.args[1] for c in get.call_args_list], ["/a","/c"])
            self.assertIn("当前来源受限，正在尝试其他来源", str(logs))
            self.assertNotIn("403", str(logs))
            self.assertNotIn("浏览器验证", str(logs))
            self.now = 301
            with self.assertRaises(providers.BrowserChallenge):
                self.pacer.check_pdf("blocked.example")
            self.pacer.wait("blocked.example")
            self.assertEqual(self.now, 301)
            self.now = 480
            self.pacer.check_pdf("blocked.example")

    def test_plain_403_does_not_skip_other_papers_on_the_same_host(self):
        good = MagicMock(status=200, headers={})
        good.read.return_value = b"%PDF-1.5"
        urls = ["https://example.org/forbidden", "https://example.org/open"]
        with patch.object(public_pdf.socket, "getaddrinfo", return_value=[(0,0,0,0,("1.1.1.1",443))]), \
             patch.object(public_pdf, "pdf_pool") as pool:
            get = pool.return_value.__enter__.return_value.urlopen
            get.side_effect = [MagicMock(status=403, headers={}), good]
            hint = fulltext.Availability(5).check({"epmc_links":urls})
            self.assertEqual(hint["pdf_hint_url"], urls[1])
            self.assertEqual(get.call_count, 2)

    @patch.dict(os.environ, SEMANTIC_SCHOLAR_API_KEY="")
    def test_concurrent_challenge_skips_queued_requests_and_keeps_final_errors(self):
        self.lib.limits.update(openalex_per_run="auto", openalex_per_day="auto")
        logs = []
        self.lib.log = logs.append
        for i in (1, 2):
            self.lib.ingest(dict(paper(i), epmc_links=[f"https://blocked.example/{i}"]), {"route":"keyword"})
            self.lib.decide(f"W{i}", "include")
        barrier = threading.Barrier(2)

        def resolve(*args, **kwargs):
            barrier.wait(timeout=5)
            return [(0,0,0,0,("1.1.1.1",443))]

        def fallback(wid, target, mb):
            if wid == "W2":
                raise ApiError("OpenAlex 无可用文件")
            target.write_bytes(b"saved")

        with patch.object(public_pdf.socket, "getaddrinfo", side_effect=resolve), \
             patch.object(public_pdf, "pdf_pool") as pool, patch.object(fulltext, "epmc_lookup", return_value={}), \
             patch("providers.download", side_effect=fallback) as download:
            get = pool.return_value.__enter__.return_value.urlopen
            get.return_value = MagicMock(status=403, headers={"cf-mitigated":"challenge"})
            self.lib.run("download", ["W1","W2"])
            get.assert_called_once()
            self.assertEqual(download.call_count, 2)
        files = self.lib.downloadable_results()
        self.assertEqual(files["W1"]["pdf"], "saved")
        self.assertFalse(files["W1"]["error"])
        self.assertEqual(files["W2"]["pdf"], "failed")
        self.assertIn("浏览器验证", files["W2"]["error"])
        self.assertIn("OpenAlex 无可用文件", files["W2"]["error"])
        self.assertNotIn("浏览器验证", str(logs))
        self.assertNotIn("OpenAlex 无可用文件", str(logs))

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
    def test_doi_catalog_then_free_sources_no_openalex(self):
        old_name = "检索 · cached"
        cfg = dict(self.cfg, research=dict(self.cfg["research"], name=old_name))
        with Library(cfg, self.root, log=lambda _:None) as old:
            old.ingest(paper(1,"10.1234/local"), {"route":"semantic"})
            old.decide("W1","include",score=98)
            with patch("providers.download",side_effect=lambda wid,path,mb:path.write_bytes(b"cached")), \
                 patch.object(fulltext,"semantic_links",return_value={"DOI:10.1234/local":{}}), \
                 patch.object(fulltext.Resolver,"discover",return_value=None):
                old.run("download",["W1"])
        self.lib.chem["sources"].append("semantic_scholar")
        self.lib.research["question"] = "10.1234/free,https://doi.org/10.1234/LOCAL"
        with patch.object(doi_lookup,"europe",return_value=[cc.normalize(row(2,doi="10.1234/free",hasPDF="N"))]) as europe, \
             patch.object(doi_lookup,"scholar",return_value=[]) as scholar, patch("providers.works") as oa:
            self.lib.run("ask", defer_pdf=True)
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
            again.run("ask", defer_pdf=True)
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
        with patch("providers.works",return_value=[]), \
             patch("providers.time.sleep") as wait, patch("requests.request",side_effect=[
                 response(429),response(body=[dict(paperId="a"*40,title="Wrong",externalIds={"DOI":"10.1234/x"})])
             ]) as req:
            self.lib.run("ask")
            self.assertEqual(req.call_count,2)
            wait.assert_called_once_with(4)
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

    @patch.dict(os.environ, SEMANTIC_SCHOLAR_API_KEY="")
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
        with self.assertRaises(ValueError):
            self.lib.check_selection([selected])
        with patch.object(self.lib, "fetch_file") as download:
            self.lib.download()
            download.assert_not_called()
        from batch_export import Batch
        with self.assertRaises(ValueError):
            Batch(self.lib, [selected])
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
             patch("providers.works", side_effect=[[paper(1)], ApiError("HTTP 429")]) as oa, \
             patch.object(fulltext.Availability, "check", return_value={"pdf_hint":"PMC"}) as probe:
            self.lib.run("ask")
        probe.assert_called_once()
        self.assertEqual(probe.call_args.args[0]["id"], "L3")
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
        with patch("requests.request", return_value=s2) as req:
            rows, nxt = sources.page("semantic_scholar", "battery", 1, 0, (2020,2025), None)
            self.assertEqual((rows[0]["doi"],nxt), ("10.1234/test",4))
            self.assertIn("2020", str(req.call_args.kwargs["params"]))
            self.assertEqual(req.call_args.kwargs["headers"]["x-api-key"], "offline")

    @patch.dict(os.environ, SEMANTIC_SCHOLAR_API_KEY="offline")
    def test_selected_doi_pdf_mapping(self):
        r = cc.normalize(row(8, pmcid="", hasPDF="N"))
        with self.lib.db:
            self.lib.ingest(r, {"route":"chemcrow"})
        self.lib.decide(r["id"], "include")
        with patch.object(fulltext.Resolver, "discover", return_value=None), \
             patch.object(fulltext, "semantic_links", return_value={"DOI:"+r["doi"]: {}}) as lookup, \
             patch("providers.works", return_value=[paper(8)]), patch("providers.download") as dl:
            self.lib.check_pdfs()
            self.lib.run("download",[r["id"]])
            lookup.assert_called_once()
            self.assertEqual(dl.call_args.args[0],"W8")
        self.assertEqual(self.lib.results()[0]["openalex_id"], "W8")
        self.assertEqual(self.lib.used(),2)

    def test_topic_only_openalex_checks_free_sources_without_repeat_openalex(self):
        self.lib.chem["enabled"] = False
        self.lib.put(self.lib.plan_key, dict(PLAN, count=2))
        items = [dict(paper(n, f"10.1234/{n}"), available=False) for n in (1, 2)]
        def epmc(doi, **opts):
            return {"pmcid": "PMC99"} if doi.endswith("/1") else {}

        with patch("providers.works", side_effect=[[items[0]], [items[1]]]) as oa, \
             patch("providers.chat", side_effect=screen), patch.object(fulltext, "epmc_lookup", side_effect=epmc) as lookup, \
             patch.object(cc.LitSearch, "archive_pdf", return_value=("pdf", {})), \
             patch.object(doi_lookup, "scholar", return_value=[]), patch.object(fulltext, "semantic_links", return_value={}):
            self.lib.run("ask")
        self.assertEqual(oa.call_count, 2)
        self.assertEqual(lookup.call_count, 2)
        self.assertEqual(self.lib.counts["pdf_checked"], 2)
        self.assertEqual(self.lib.counts["pdf_oa_requests"], 0)
        self.assertEqual(self.lib.results()[0]["pdf_hint"], "PMC")
        self.assertEqual(self.lib.check_selection(["W1"]), ["W1"])
        with self.assertRaises(ValueError):
            self.lib.download(["W1", "W2"])

    def test_exact_local_and_openalex_only_check_free_links(self):
        self.lib.research["question"] = "10.1234/1,10.1234/2"
        self.lib.ingest(dict(paper(1, "10.1234/1"), available=False), {"route":"local"})
        self.lib.decide("W1", "include")
        with patch.object(doi_lookup, "europe", return_value=[]), patch.object(doi_lookup,"scholar",return_value=[]), \
             patch("providers.works", return_value=[dict(paper(2,"10.1234/2"),available=False)]) as oa, \
             patch.object(fulltext.Availability, "check", return_value={"pdf_hint":"PubMed"}) as probe:
            self.lib.run("ask")
        self.assertEqual(self.lib.counts["doi_cache_hits"], 1)
        self.assertEqual(probe.call_count, 2)
        oa.assert_called_once()
        self.assertEqual(self.lib.check_selection(["W1", "W2"]), ["W1", "W2"])

    @patch.dict(os.environ, SEMANTIC_SCHOLAR_API_KEY="")
    def test_known_links_work_without_api_key_and_before_other_lookups(self):
        url = "https://example.org/full.pdf"
        epmc = cc.normalize(row(5, fullTextUrlList={"fullTextUrl":[
            dict(availabilityCode="OA", documentStyle="pdf", url=url),
            dict(availabilityCode="SUB", documentStyle="pdf", url="https://example.org/paid")]}))
        oa = providers.normalize(dict(id="W8", primary_location=dict(is_oa=True, pdf_url=url)))
        self.assertEqual(epmc["epmc_links"], [url])
        with patch.object(fulltext.Resolver, "discover") as discover, patch.object(public_pdf,"fetch") as get:
            for p in (dict(paper(1), s2_pdf=url, pmcid="PMC1"), epmc, oa):
                self.assertEqual(fulltext.Availability(1).check(p)["pdf_hint_url"], url)
                self.lib.fetch_file(p, self.root/"test.pdf")
            self.assertEqual([c.args[0] for c in get.call_args_list], [url]*6)
            discover.assert_not_called()

    @patch.dict(os.environ, SEMANTIC_SCHOLAR_API_KEY="offline")
    def test_batch_download_only_supplements_missing_and_persists_results(self):
        self.lib.put("targets", {"count":4})
        for i in (1,2,3,4):
            p = paper(i, f"10.1234/{i}")
            if i == 1:
                p["s2_pdf"] = "https://example.org/1"
            if i == 4:
                p["pmcid"] = "PMC4"
            self.lib.ingest(p, {"route":"keyword"})
            self.lib.decide(p["id"], "include")
        data = [{"externalIds":{"DOI":"10.1234/2"}, "openAccessPdf":{"url":"https://example.org/2"}}, None]
        with patch("requests.request",return_value=response(body=data)) as http, \
             patch.object(fulltext,"epmc_lookup",return_value={}) as lookup, \
             patch.object(public_pdf,"fetch",side_effect=lambda url,path,mb:path.write_bytes(url.encode())), \
             patch.object(cc.LitSearch,"download",side_effect=lambda pmc,path,mb,**kw:path.write_bytes(b"pmc")), \
             patch("providers.download",side_effect=lambda wid,path,mb:path.write_bytes(b"oa")) as oa:
            self.lib.download(["W1","W2","W3","W4"])
            self.assertEqual(self.lib.counts["downloads"], 4)
            self.assertEqual(self.lib.counts["saved"], 4)
            self.assertEqual(lookup.call_count, 2)
            self.assertEqual(oa.call_args.args[0], "W3")
            self.assertEqual(self.lib.file_path("W2").read_bytes(), b"https://example.org/2")
            with Library(self.cfg, self.root, log=lambda _:None) as again:
                results = {p["id"]:p for p in again.results()}
                self.assertEqual(results["W2"]["s2_pdf"], "https://example.org/2")
                self.assertIn("s2_checked_day", results["W3"])
                again.prepare_scholar_links([results["W2"],results["W3"]], None)
                again.download(["W1","W2","W3","W4"])
                self.assertEqual(again.counts["downloads"], 0)
            http.assert_called_once()
            self.assertEqual(http.call_args.args, ("POST", sources.S2 + "/batch"))
            self.assertEqual(http.call_args.kwargs["json"]["ids"], ["DOI:10.1234/2","DOI:10.1234/3"])
            self.assertFalse(http.call_args.kwargs["allow_redirects"])
            oa.assert_called_once()

    @patch.dict(os.environ, SEMANTIC_SCHOLAR_API_KEY="offline")
    def test_probe_reuses_verified_link_at_download_and_rejects_wrong_doi(self):
        p = dict(paper(1, "10.1234/test"), available=False)
        self.lib.ingest(p, {"route":"keyword"})
        self.lib.decide("W1", "include")
        url = "https://example.org/new"
        wrong = dict(externalIds={"DOI":"10.1234/other"}, openAccessPdf={"url":url})
        right = dict(externalIds={"DOI":"10.1234/TEST"}, openAccessPdf={"url":url})
        with patch.object(fulltext,"epmc_lookup",return_value={}) as epmc, \
             patch("requests.request",side_effect=[response(403),response(body=[wrong]),response(body=[right])]) as http, \
             patch.object(public_pdf,"fetch") as get:
            for _ in range(2):
                self.lib.check_pdfs()
                self.assertNotIn("s2_checked_day", self.lib.results()[0])
                self.assertEqual(self.lib.results()[0]["pdf"], "lookup")
                get.assert_not_called()
            self.lib.check_pdfs()
            self.assertEqual(self.lib.results()[0]["pdf"], "ready")
            with Library(self.cfg, self.root, log=lambda _:None) as again:
                again.download(["W1"])
            self.assertEqual([c.args[0] for c in get.call_args_list], [url, url])
            self.assertEqual(http.call_count, 3)
            self.assertEqual(epmc.call_count, 3)

    @patch.dict(os.environ, SEMANTIC_SCHOLAR_API_KEY="offline")
    def test_failed_duplicate_link_tried_once_then_next_source(self):
        url = "https://example.org/old"
        p = dict(paper(1), pdf_hint_url=url, pdf_hint="Europe PMC", s2_pdf=url,
                 epmc_links=[url, "https://example.org/new"])
        with patch.object(public_pdf, "fetch", side_effect=[ApiError("expired"),None]) as get:
            self.assertEqual(self.lib.fetch_file(p, self.root/"1.pdf"), "Europe PMC")
            self.assertEqual([c.args[0] for c in get.call_args_list], [url,"https://example.org/new"])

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
        s2 = {"DOI:10.1234/abc":{"s2_pdf":"https://example.org/from-s2"}}
        with patch.object(fulltext,"epmc_lookup",return_value={}), patch("requests.request",return_value=linkout), \
             patch.object(fulltext,"semantic_links",return_value=s2), \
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
                 patch.object(fulltext,"semantic_links",side_effect=lambda _:events.append("s2") or {}), \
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

    @patch.dict(os.environ, SEARCH_HTTPS_PROXY="http://proxy.test:3128", SEMANTIC_SCHOLAR_API_KEY="offline",
                LIBRARY_DIRECT_FALLBACK="0")
    def test_search_switches_on_transport_only_and_preserves_request(self):
        net = sources.SearchNetwork()
        result = response(body={"data": []})
        with patch("providers.time.sleep") as wait, \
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
        with patch("providers.time.sleep") as wait, \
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
        ref = "a"*40
        with patch("requests.request", return_value=response(body=[{"paperId":ref,"externalIds":{"ArXiv":"2301.12345"}}])), \
             patch.object(public_pdf, "fetch") as download:
            self.assertEqual(fulltext.semantic_links([ref]), {ref:{}})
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

    def web_search(self, scope=""):
        """Run the actual web actions synchronously against the temporary history."""
        import app
        from copy import deepcopy
        from functools import partial

        self.enterContext(patch.object(app, "DATA", self.root))
        self.enterContext(patch.object(app, "Library", partial(Library, root=self.root)))
        self.enterContext(patch.object(app, "config", side_effect=lambda: deepcopy(self.cfg)))
        self.enterContext(patch.object(app, "job", {}))
        self.enterContext(patch.object(app, "checks", {}))
        self.enterContext(patch.object(app, "guard", threading.Lock()))

        def submit(**data):
            with patch("app.threading.Thread") as worker:
                qid = app.change(data, scope)
            app.background(*worker.call_args.kwargs["args"])
            return app.state(qid, scope)

        return submit

    def test_delete_history_prevents_doi_reuse_and_stale_tab_deletion(self):
        import app
        submit = self.web_search()
        doi = "10.1000/deleted"
        with patch.object(doi_lookup, "europe", side_effect=[[], []]), \
             patch("providers.works", side_effect=[[paper(1, doi)], [paper(2, doi)]]) as oa:
            first = submit(action="ask", question=doi)
            app.change({"action":"delete", "id":first["id"]})
            second = submit(action="ask", question=doi)
            self.assertNotEqual(first["id"], second["id"])
            self.assertEqual(second["summary"]["doi_cache_hits"], 0)
            self.assertEqual(second["papers"][0]["id"], "W2")
            self.assertEqual(oa.call_count, 2)
            with self.assertRaises(ValueError):
                app.change({"action":"delete", "id":first["id"]})
            self.assertEqual(list(app.recent_queries()), [second["id"]])

    def test_each_web_search_restarts_all_routes_after_failure_or_success(self):
        import app
        scope = "a" * 32
        submit = self.web_search(scope)
        def chat(model, prompt, data):
            return dict(PLAN, count=1) if prompt == providers.PLAN else screen(model, prompt, data)

        with patch("providers.chat", side_effect=chat) as llm, \
             patch("providers.works", side_effect=[[paper(1)], ApiError("offline"), [paper(8)], [], [paper(9)], []]) as oa, \
             patch("chemcrow_tools.scholar2result_llm", return_value="electroplating") as terms, \
             patch("chemcrow_tools.paper_search", return_value=([], "next")) as europe:
            first = submit(action="ask", question="电镀")
            self.assertEqual(first["retryable"], ["semantic"])
            second = submit(action="ask", question="电镀", id=first["id"])
            self.assertNotEqual(first["id"], second["id"])
            self.assertEqual(second["id"][:-24], scope)
            self.assertEqual(second["summary"]["prior_candidates"], 0)
            self.assertEqual([p["id"] for p in second["papers"]], ["W8"])
            self.assertEqual(second["retryable"], [])
            self.assertEqual(app.state(first["id"], scope)["papers"][0]["id"], "W1")
            self.assertEqual(list(app.recent_queries(scope)), [second["id"], first["id"]])
            self.assertFalse(app.recent_queries("b" * 32))
            third = submit(action="ask", question="电镀")
            self.assertEqual(len({first["id"], second["id"], third["id"]}), 3)
            self.assertEqual(third["summary"]["prior_candidates"], 0)
            self.assertEqual(third["papers"][0]["id"], "W9")
            self.assertEqual(app.state(second["id"], scope)["papers"][0]["id"], "W8")
        self.assertEqual([c.args[0]["page"] for c in oa.call_args_list], [1] * 6)
        self.assertEqual([c.args[2] for c in europe.call_args_list], ["*"] * 3)
        self.assertEqual(terms.call_count, 3)
        self.assertEqual([c.args[1] for c in llm.call_args_list], [providers.PLAN, providers.SCREEN] * 3)

    def test_web_doi_search_never_reads_historical_hits(self):
        submit = self.web_search()
        doi = "10.1000/partial"
        with patch.object(doi_lookup, "europe", side_effect=[ApiError("offline"), [], []]) as europe, \
             patch("providers.works", side_effect=[[paper(1, doi)], [paper(2, doi)], [paper(3, doi)]]):
            first = submit(action="ask", question=doi)
            self.assertEqual(first["summary"]["failed_routes"], ["europepmc"])
            self.assertEqual(first["papers"][0]["id"], "W1")
            second = submit(action="ask", question=doi)
            self.assertNotEqual(first["id"], second["id"])
            self.assertEqual(second["summary"]["doi_cache_hits"], 0)
            self.assertEqual(second["papers"][0]["id"], "W2")
            third = submit(action="ask", question=doi + ",10.1000/extra")
            self.assertEqual(third["summary"]["doi_cache_hits"], 0)
            self.assertEqual(third["papers"][0]["id"], "W3")
            self.assertEqual(europe.call_args.args[0], [doi, "10.1000/extra"])

    def test_retry_repairs_existing_history_without_replaying_successes(self):
        self.cfg["chemcrow"]["enabled"] = False
        submit = self.web_search()
        with patch("providers.works", side_effect=[[paper(1)], ApiError("offline"), []]) as oa, \
             patch("providers.chat", side_effect=[dict(PLAN, count=1), screen(None, None, {"papers":[paper(1)]})]):
            first = submit(action="ask", question="电镀")
            repaired = submit(action="retry", id=first["id"], routes=["semantic"])
            self.assertEqual(first["id"], repaired["id"])
            self.assertEqual(repaired["retryable"], [])
            self.assertEqual(repaired["papers"][0]["id"], "W1")
            self.assertEqual(oa.call_count, 3)
            self.assertIn("search.semantic", oa.call_args.args[0])

    def test_identical_doi_after_success_has_new_history_and_new_metadata(self):
        submit = self.web_search()
        doi = "10.1000/same"
        with patch.object(doi_lookup, "europe", side_effect=[[paper(1, doi)], [paper(2, doi)]]) as europe:
            first = submit(action="ask", question=doi)
            second = submit(action="ask", question=doi, id=first["id"])
        self.assertNotEqual(first["id"], second["id"])
        self.assertEqual(second["papers"][0]["id"], "W2")
        self.assertEqual(europe.call_count, 2)
        self.assertEqual(second["summary"]["doi_cache_hits"], 0)

    def test_web_recovery_releases_foreground_and_merges_only_failed_page(self):
        import app
        from functools import partial

        self.cfg["chemcrow"]["enabled"] = False
        self.lib.put(self.lib.plan_key, dict(PLAN, count=2))
        started, resume = threading.Event(), threading.Event()
        calls = []

        def lookup(params):
            calls.append(params)
            if "search" in params:
                return [paper(1)]
            if len(calls) == 2:
                raise providers.network_error("OpenAlex", requests.ConnectionError("connection reset api_key=secret"))
            started.set()
            resume.wait(5)
            return [paper(1), paper(2)]

        self.enterContext(patch.object(app, "DATA", self.root))
        self.enterContext(patch.object(app, "Library", partial(Library, root=self.root)))
        self.enterContext(patch.object(app, "config", return_value=self.cfg))
        self.enterContext(patch.object(app, "job", {"id":"original", "action":"ask"}))
        self.enterContext(patch.object(app, "guard", threading.Lock()))
        self.enterContext(patch("library.TOPIC_BACKOFF", (0, 0, 0)))
        self.enterContext(patch("providers.works", side_effect=lookup))
        self.enterContext(patch("providers.chat", side_effect=screen))
        app.guard.acquire()
        worker = threading.Thread(target=app.background, args=("ask", self.cfg, None))
        worker.start()
        try:
            self.assertTrue(started.wait(4), app.job)
            visible = app.state("original")
            self.assertFalse(visible["busy"])
            self.assertEqual(visible["recovery"]["routes"], ["semantic"])
            self.assertEqual(visible["papers"][0]["id"], "W1")
            self.assertIn("连接被对端中断", visible["summary"]["status"])
            self.assertNotIn("secret", str(visible))
        finally:
            resume.set()
            worker.join(6)
        self.assertFalse(worker.is_alive())
        final = app.state("original")
        self.assertIsNone(final["recovery"])
        self.assertEqual(final["retryable"], [])
        self.assertEqual(final["summary"]["status"], "已完成")
        self.assertEqual(final["summary"]["recovered_routes"], ["semantic"])
        self.assertEqual(final["summary"]["new"], 2)
        self.assertEqual(final["summary"]["openalex"], 3)
        self.assertEqual(final["summary"]["model"], 2)
        self.assertEqual(len(final["papers"]), 2)
        self.assertEqual(len(calls), 3)
        self.assertEqual(calls[1], calls[2])

    def test_topic_recovery_backoff_stops_and_keeps_manual_retry(self):
        self.cfg["chemcrow"]["enabled"] = False
        self.lib.put(self.lib.plan_key, dict(PLAN, count=1))
        cancel = threading.Event()
        with patch.object(cancel, "wait", return_value=False) as wait, \
             patch("providers.works", side_effect=[[paper(1)]] + [providers.TransportError("断连")] * 4) as oa, \
             patch("providers.chat", side_effect=screen) as llm:
            self.lib.run("ask", defer_topics=True, defer_pdf=True)
            self.assertEqual(oa.call_count, 2)
            self.lib.recover_topics(cancel, MagicMock())
        self.assertEqual(wait.call_args_list, [call(3), call(8), call(15)])
        self.assertEqual(oa.call_count, 5)
        llm.assert_called_once()
        self.assertEqual(self.lib.retryable(), ["semantic"])
        self.assertEqual(self.lib.totals(), (1, 1, 0))
        self.assertIn("已补查 3 次", self.lib.get("summary")["status"])

    def test_topic_recovery_excludes_permanent_errors_and_respects_budget(self):
        self.cfg["chemcrow"]["enabled"] = False
        self.cfg["limits"]["openalex_per_run"] = 3
        cancel = threading.Event()
        with patch.object(cancel, "wait", return_value=False) as wait, \
             patch("providers.works", side_effect=[ApiError("HTTP 400"), providers.RateLimited("429", 12),
                                                   providers.TransportError("断连")]) as oa:
            self.lib.run("ask", defer_topics=True, defer_pdf=True)
            self.assertEqual(self.lib.deferred, {"semantic": 12})
            self.lib.recover_topics(cancel, MagicMock())
        wait.assert_called_once_with(12)
        self.assertEqual(oa.call_count, 3)
        self.assertIn("search.semantic", oa.call_args.args[0])
        self.assertIn("HTTP 400", self.lib.get("summary")["status"])
        self.assertIn("预算已用完", self.lib.get("summary")["status"])

    def test_topic_recovery_drops_cancelled_response(self):
        self.cfg["chemcrow"]["enabled"] = False
        cancel = threading.Event()

        def superseded(params):
            cancel.set()
            self.lib.put("summary", {"status":"新任务"})
            return [paper(2)]

        with patch("providers.works", side_effect=[[paper(1)], providers.TransportError("断连")]), \
             patch("providers.chat", side_effect=screen):
            self.lib.run("ask", defer_topics=True, defer_pdf=True)
        with patch.object(cancel, "wait", return_value=False), patch("providers.works", side_effect=superseded):
            self.lib.recover_topics(cancel, MagicMock())
        self.assertEqual(self.lib.get("summary"), {"status":"新任务"})
        self.assertEqual(self.lib.totals(), (1, 1, 0))

    def test_download_after_recovery_reranks_top_paper(self):
        import app
        from functools import partial
        self.cfg["chemcrow"]["enabled"] = False
        self.lib.put(self.lib.plan_key, dict(PLAN, count=1))
        cancel = threading.Event()
        with patch.object(cancel, "wait", return_value=False), patch("providers.chat", side_effect=screen), \
             patch("providers.works", side_effect=[[paper(2)], providers.TransportError("断连"), [paper(1)]]):
            self.lib.run("ask", defer_topics=True, defer_pdf=True)
            self.assertEqual(self.lib.check_selection(["W2"]), ["W2"])
            self.lib.recover_topics(cancel, MagicMock())
        self.assertEqual([p["id"] for p in self.lib.results()], ["W1"])
        with patch.object(app, "DATA", self.root), patch.object(app, "Library", partial(Library, root=self.root)), \
             patch.object(app, "job", {"id":"original", "action":"download"}), patch.object(app, "guard", threading.Lock()), \
             patch.object(Library, "fetch_file", side_effect=lambda p, path: path.write_bytes(b"test") and "Cached"):
            app.guard.acquire()
            app.background("download", self.cfg, ["W2"])
            self.assertEqual(app.job["downloads"][0]["pdf"], "saved")
            self.assertEqual(list(app.Batch(self.lib, ["W2"]).pdfs), ["10.1_2.pdf"])
        with self.assertRaises(ValueError):
            self.lib.check_selection(["W3"])

    def test_topic_recovery_reuses_literature_query_and_proxy_fallback(self):
        self.lib.network.proxy = "http://localhost:7897"
        self.lib.put(self.lib.plan_key, dict(PLAN, count=1))
        cancel = threading.Event()
        reply = response(body={"resultList":{"result":[row(7)]}})
        with patch.object(cancel, "wait", return_value=False), patch("providers.works", return_value=[]) as oa, \
             patch("chemcrow_tools.scholar2result_llm", return_value="battery") as plan, \
             patch("providers.chat", side_effect=screen), \
             patch("requests.request", side_effect=[requests.ConnectionError(), reply]) as request:
            self.lib.run("ask", defer_topics=True, defer_pdf=True)
            self.assertEqual(self.lib.deferred, {"europepmc": 0})
            self.lib.recover_topics(cancel, MagicMock())
        plan.assert_called_once()
        self.assertEqual(oa.call_count, 2)
        first, second = request.call_args_list
        self.assertEqual(first.kwargs["params"], second.kwargs["params"])
        self.assertEqual(second.kwargs["proxies"], {"https":"http://localhost:7897"})
        self.assertEqual(self.lib.get("summary")["source_hits"], {"europepmc":1})
        self.assertEqual(self.lib.retryable(), [])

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
