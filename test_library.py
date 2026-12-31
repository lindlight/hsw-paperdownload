"""Offline regression tests. Only use a temporary SQLite database."""
import csv
import io
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pymupdf

import providers
from library import Library, requested_counts
from settings import config

PLAN = dict(terms=["test"], keyword="A AND B", semantic="test research question")
ABSTRACT = "Evidence from the study."


def paper(n, doi=None, abstract=ABSTRACT):
    return dict(id=f"W{n}", title="Test", doi=doi or f"10.1/{n}", abstract=abstract,
                available=True, date="2025-06-01")


def completion(content, finish="stop"):
    response = MagicMock()
    response.json.return_value = {
        "choices": [{"finish_reason": finish, "message": {"content": content}}]
    }
    return response


class Workflow(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.cfg = config()
        self.cfg["chemcrow"]["enabled"] = False  # These fixtures isolate the two OpenAlex routes.
        self.cfg["fulltext"]["multi_source"] = False
        self.cfg["search"].update(keyword_limit=10, semantic_limit=10, year_from=2000, year_to=0, batch_size=5)
        self.cfg["limits"].update(pdf_per_run=0, model_per_run=5, openalex_per_run=6, openalex_per_day=10)
        self.lib = self.enterContext(Library(self.cfg, self.root, log=lambda msg: None))
        self.enterContext(patch("requests.request", side_effect=AssertionError("Unexpected network call")))
        self.enterContext(patch("providers.key", return_value="offline"))

    def test_daily_model_limit_is_shared_across_libraries(self):
        self.lib.limits["model_per_day"] = 1
        self.lib.reserve("model")
        self.cfg["research"]["name"] = "different"
        with Library(self.cfg, self.root) as other:
            with self.assertRaises(providers.BudgetError):
                other.reserve("model")
            self.assertEqual(other.counts["model"], 0)
            self.assertEqual(other.used(), 0)

    def test_structured_response_shapes(self):
        self.cfg["model"]["structured_output"] = True
        self.cfg["research"]["name"] = "检索 · private-id"
        responses = [completion(json.dumps(PLAN)), completion('{"results":[{"id":"W1","decision":"review"}]}')]
        with patch("providers.request", side_effect=responses) as request:
            self.lib.plan()
            self.lib.model_result(providers.SCREEN, {"criteria": self.lib.research, "papers": [paper(1)]})
        first, second = [call.kwargs["json"] for call in request.call_args_list]
        self.assertIn("keyword", first["response_format"]["json_schema"]["schema"]["required"])
        self.assertEqual(second["response_format"]["json_schema"]["schema"]["required"], ["results"])
        self.assertNotIn("private-id", str(request.call_args_list))

    def test_qwen_strict_plan_and_unambiguous_json_wrappers(self):
        model = dict(self.cfg["model"], model="qwen4-max", base_url="https://dashscope.aliyuncs.com/compatible-mode/v1")
        model.pop("structured_output", None)
        for raw in (json.dumps(PLAN), {"plan":PLAN}, [{k:v} for k,v in PLAN.items()],
                    [{"type":"text","text":json.dumps(PLAN)}]):
            content = raw if isinstance(raw, list) and "text" in raw[0] else json.dumps(raw)
            with patch("providers.request", return_value=completion(content)) as send:
                self.assertEqual(providers.chat(model, providers.PLAN, {}), PLAN)
                self.assertEqual(send.call_args.kwargs["json"]["response_format"]["type"], "json_schema")
                send.assert_called_once()
        with patch("providers.request", return_value=completion(json.dumps([PLAN, PLAN]))):
            with self.assertRaises(providers.ModelOutputError):
                providers.chat(model, providers.PLAN, {})

    def test_public_history_is_scoped(self):
        import app
        self.enterContext(patch.object(app, "DATA", self.root))
        self.enterContext(patch.object(app, "Library", lambda cfg: Library(cfg, self.root)))
        thread = self.enterContext(patch.object(app.threading, "Thread"))
        thread.return_value.start.side_effect = app.guard.release
        self.enterContext(patch.object(app, "job", {}))
        a, b = "a" * 32, "b" * 32
        data = dict(action="ask", question="example")
        first = app.change(data, a)
        self.assertIn(first, app.recent_queries(a))
        self.assertFalse(app.recent_queries(b))
        self.assertFalse(app.recent_queries())
        self.assertFalse(app.state("", b)["history"])
        with self.assertRaises(ValueError):
            app.state(first, b)
        with self.assertRaises(ValueError):
            app.state("original", a)
        with self.assertRaises(ValueError):
            app.change(dict(action="resume", id=first), b)

    def test_truncated_bibliography_then_valid_plan(self):
        self.cfg["research"]["question"] = "给我找十篇关于提高OER活性的文献"
        responses = [completion('{"papers":[{"authors":["Lena", "S', "length"),
                     completion("```json\n" + json.dumps([PLAN]) + "\n```")]
        with patch("providers.request", side_effect=responses) as request:
            self.assertEqual(self.lib.plan()["count"], 10)
            self.assertEqual(self.lib.plan()["count"], 10)
        self.assertEqual(request.call_count, 2)
        self.assertEqual(self.lib.counts["model"], 2)
        self.assertEqual(self.lib.used(), 0)
        first, second = [call.kwargs["json"]["messages"] for call in request.call_args_list]
        self.assertIn(providers.PLAN, first[0]["content"])
        self.assertIn("只生成一个 OpenAlex", first[1]["content"])
        self.assertNotEqual(first, second)

    def test_wrong_shape_and_invalid_json_do_not_start_retrieval(self):
        with patch("providers.request", side_effect=[completion('{"papers":[]}'), completion("{")]), \
             patch("providers.works") as works, self.assertRaisesRegex(providers.ApiError, "生成检索式失败"):
            self.lib.run("ask")
        works.assert_not_called()
        self.assertTrue(self.lib.get("summary")["interrupted"])
        self.assertIsNone(self.lib.get(self.lib.plan_key))
        self.assertEqual(self.lib.counts["model"], 2)

    def test_format_retry_obeys_budget_and_skips_http_errors(self):
        self.cfg["limits"]["model_per_run"] = 1
        with patch("providers.request", return_value=completion("{}", "length")) as request:
            with self.assertRaisesRegex(providers.ApiError, "被截断.*上限"):
                self.lib.plan()
            request.assert_called_once()
        self.cfg["limits"]["model_per_run"] = 5
        with patch("providers.request", side_effect=providers.ApiError("HTTP 429")) as request:
            with self.assertRaisesRegex(providers.ApiError, "429"):
                self.lib.plan()
            request.assert_called_once()

    def test_failed_screen_keeps_batch_for_resume(self):
        with self.lib.db:
            self.lib.ingest(paper(1), {})
        with patch("providers.request", return_value=completion('[{"title":"fake"}]')), \
             self.assertRaisesRegex(providers.ApiError, "摘要精筛失败"):
            self.lib.screen()
        self.assertEqual(self.lib.totals(), (1, 0, 1))
        item = dict(id="W1", decision="include", reason="匹配", evidence=ABSTRACT, score=89)
        with patch("providers.request", return_value=completion(json.dumps([item]))):
            self.lib.screen()
        self.assertEqual(self.lib.totals(), (1, 1, 0))

    def test_two_routes_and_evidence(self):
        decisions = {"results": [
            dict(id="W1", decision="include", evidence=ABSTRACT, reason="符合"),
            dict(id="W2", decision="exclude", evidence="unsupported", reason="缺证据"),
            dict(id="W4", decision="exclude", evidence=ABSTRACT, reason="无关")
        ]}
        results = [[paper(1), paper(2), paper(3, abstract="")], [paper(9, doi="10.1/1"), paper(4)]]
        with patch("providers.chat", side_effect=[PLAN, decisions]), patch("providers.works", side_effect=results):
            self.lib.run("run")
        rows = {p["id"]: p for p in self.lib.records()}
        self.assertEqual(set(rows), {"W1", "W2", "W3"})
        self.assertEqual(len(rows["W1"]["sources"]), 2)
        self.assertEqual(rows["W1"]["stage"], "include")
        self.assertEqual(rows["W2"]["stage"], "review")
        self.assertEqual(rows["W3"]["stage"], "review")
        self.lib.decide("W2", "include", manual=True)
        self.lib.decide("W3", "exclude", manual=True)
        with self.lib.db:
            self.lib.ingest(paper(4), {})
            self.lib.ingest(paper(3), {})
        self.assertEqual(len(self.lib.records()), 2)
        self.assertEqual(self.lib.plan(), PLAN)

    def test_persistent_limit_and_resume(self):
        self.cfg["limits"].update(openalex_per_day=1)
        with patch("providers.chat", return_value=PLAN), patch("providers.works", return_value=[paper(1)]):
            with self.assertRaises(providers.BudgetError):
                self.lib.run("run")
        self.assertIsNone(self.lib.get(self.lib.window_key))
        with Library(self.cfg, self.root, log=lambda msg: None) as other:
            with self.assertRaises(providers.BudgetError):
                other.reserve("openalex")
            with patch("providers.chat", return_value={"results": []}):
                other.run("resume")
            self.assertEqual(other.records()[0]["stage"], "review")
            self.assertEqual(other.used(), 1)

    def test_ask_with_one_route_down_and_explicit_download(self):
        self.cfg["limits"]["pdf_per_run"] = 2
        plan = dict(PLAN, year_from=2020, year_to=2025)
        items = [dict(paper(i), year=2023) for i in range(1, 4)]
        responses = {"results": [dict(id=p["id"], decision="include", reason="匹配", evidence=ABSTRACT)
                                 for p in items]}
        with patch("providers.chat", side_effect=[plan, responses]), patch("providers.works", side_effect=[
            items, providers.ApiError("HTTP 503")
        ]) as works, patch("providers.download") as download:
            self.lib.run("ask")
            self.assertIn("publication_year:2020-2025", works.call_args_list[0].args[0]["filter"])
            self.assertIn("503", self.lib.warnings[0])
            self.assertEqual(len(self.lib.results()), 3)
            download.assert_not_called()
            for invalid in ([], ["W99"], ["W1", "W2", "W3"]):
                with self.assertRaises(ValueError):
                    self.lib.download(invalid)
            self.lib.run("download", ["W3", "W1", "W3"])
            self.assertEqual([call.args[0] for call in download.call_args_list], ["W3", "W1"])

    def test_download_integrity_and_retry(self):
        self.cfg["limits"]["pdf_per_run"] = 1
        with self.lib.db:
            self.lib.ingest(paper(7), {})
        self.lib.decide("W7", "include", manual=True)
        with pymupdf.open() as pdf:
            pdf.new_page()
            valid = pdf.tobytes()
        with patch("providers.key", return_value="test"), patch("providers.request") as request:
            request.return_value.iter_content.return_value = [b"<html>no pdf</html>"]
            self.lib.run("download")
            self.assertEqual(self.lib.records()[0]["pdf"], "failed")
            self.assertFalse(list(self.lib.pdf_dir.iterdir()))
            request.return_value.iter_content.return_value = [valid]
            self.lib.run("download")
            self.lib.run("download")
            self.assertEqual(request.call_count, 2)
            self.assertEqual(self.lib.records()[0]["pdf"], "saved")

    def test_semantic_length_for_new_and_cached_plans(self):
        with patch("providers.chat", return_value=dict(PLAN, semantic="research " * 200)) as chat:
            self.assertLess(len(self.lib.plan()["semantic"]), 1500)
            for size in (1499, 1500, 1700):
                self.lib.put(self.lib.plan_key, dict(PLAN, semantic="x" * size))
                with patch("providers.works", return_value=[]) as works:
                    self.lib.retrieve(False, conversational=True)
                self.assertEqual(works.call_args.args[0]["search.semantic"], "x" * 1499)
                self.assertEqual(len(self.lib.get(self.lib.plan_key)["semantic"]), 1499)
            chat.assert_called_once()

    def test_missing_pdf_and_update(self):
        with self.lib.db:
            self.lib.ingest(dict(paper(1), available=False), {})
        self.lib.decide("W1", "include", manual=True)
        self.lib.put(self.lib.plan_key, PLAN)
        self.lib.put(self.lib.window_key, "2025-10-01")
        with patch("providers.works", side_effect=[[paper(1)], [paper(2)], [paper(3)]]) as works:
            self.lib.run("refresh")
            self.assertEqual(self.lib.records()[0]["pdf"], "ready")
            self.lib.run("update")
            self.assertIn("from_publication_date:", works.call_args_list[1].args[0]["filter"])
            self.assertIn("search.semantic", works.call_args_list[2].args[0])
            self.assertEqual(len(self.lib.records()), 1)

    def test_abstract_order_and_normalization(self):
        result = providers.normalize(dict(id="https://openalex.org/W12", doi="https://doi.org/10.11/X",
                                          abstract_inverted_index={"Y": [1], "X": [0, 2]}))
        self.assertEqual(result["abstract"], "X Y X")
        self.assertEqual(result["doi"], "10.11/x")

    def test_intent(self):
        self.assertEqual(requested_counts("你帮我找某个主题的50篇文献最后挑选十篇出来", {}), (10, 50))
        self.assertEqual(requested_counts("给我十篇某主题的文献", {}), (10, 0))
        self.assertEqual(requested_counts("近五年光催化研究，先找五十篇再选１０篇", {}), (10, 50))
        self.assertEqual(requested_counts("2021至2025年钠电池研究", {}), (0, 0))

    @staticmethod
    def scored(model, prompt, data):
        if prompt == providers.PLAN:
            return dict(PLAN)
        return {"results": [dict(id=p["id"], decision="include", score=40 + int(p["id"][1:]),
                                 reason="依据", evidence=ABSTRACT) for p in data["papers"]]}

    def test_fifty_then_ten(self):
        self.cfg["research"]["question"] = "先找50篇光催化文献最后挑选十篇出来"
        self.cfg["limits"].update(model_per_run=16, openalex_per_run=10)
        self.cfg["search"]["semantic_limit"] = 0
        pages = [[paper(i) for i in range(start, start+10)] for start in range(1, 51, 10)]
        with patch("providers.works", side_effect=pages) as works, patch("providers.chat", side_effect=self.scored):
            self.lib.run("ask")
        self.assertEqual([call.args[0]["page"] for call in works.call_args_list], [1,2,3,4,5])
        self.assertEqual(self.lib.totals(), (50, 50, 0))
        self.assertEqual([p["id"] for p in self.lib.results()], [f"W{i}" for i in range(50, 40, -1)])

    def test_direct_target_dedup_and_stop(self):
        self.cfg["research"]["question"] = "给我十篇电池研究论文"
        self.cfg["search"].update(keyword_limit=6, semantic_limit=6)
        pages = [[paper(i) for i in range(1, 7)], [paper(8,doi="10.1/2"),paper(7)],
                 [paper(i) for i in range(9,15)]]
        with patch("providers.works", side_effect=pages) as works, patch("providers.chat", side_effect=self.scored):
            self.lib.run("ask")
        self.assertEqual(works.call_count, 3)
        self.assertEqual(self.lib.totals(), (13,13,0))
        self.assertEqual(len(self.lib.results()), 10)
        self.assertEqual(self.lib.counts["rounds"], 2)

    def test_default_count_uses_multiple_pages_and_preserves_cached_intent(self):
        self.enable_auto()
        self.cfg["search"].update(default_count=10, keyword_limit=6, semantic_limit=0)
        self.lib.put(self.lib.plan_key, dict(PLAN, count=0))
        pages = [[paper(i) for i in range(start, start+6)] for start in (1,7)]
        with patch("providers.works", side_effect=pages), patch("providers.chat", side_effect=self.scored):
            self.lib.run("ask")
            self.assertEqual(self.lib.counts["rounds"], 2)
            self.assertEqual(len(self.lib.results()), 10)
            self.assertEqual(self.lib.get(self.lib.plan_key)["count"], 0)
            self.cfg["search"]["default_count"] = 3
            with Library(self.cfg, self.root, log=lambda msg: None) as other:
                other.run("ask")
                self.assertEqual(len(other.results()), 3)
                self.assertEqual(other.counts["openalex"], 0)

    def test_round_limit_and_resubmit(self):
        self.lib.put(self.lib.plan_key, dict(PLAN, count=10))
        self.cfg["search"].update(keyword_limit=5, semantic_limit=0)
        self.cfg["limits"]["max_rounds"] = 1
        with patch("providers.works", side_effect=[[paper(i) for i in range(5)], [paper(i) for i in range(5,10)]]) as works, \
             patch("providers.chat", side_effect=self.scored):
            self.lib.run("ask")
            self.assertIn("已达最大检索轮次", self.lib.warnings)
            with Library(self.cfg, self.root, log=lambda msg: None) as other:
                other.run("ask")
                self.assertEqual(len(other.results()),10)
                self.assertEqual(works.call_args.args[0]["page"],2)

    def enable_auto(self):
        self.cfg["limits"].update(max_rounds="auto", openalex_per_run="auto", openalex_per_day="auto",
                                  model_per_run="auto", pdf_per_run="auto")

    def test_auto_large_pool_passes_old_fixed_caps(self):
        self.enable_auto()
        self.cfg["search"]["semantic_limit"] = 0
        self.lib.put(self.lib.plan_key, dict(PLAN, count=10, candidate_count=120))
        pages = [[paper(i) for i in range(start, start+10)] for start in range(1,121,10)]
        with patch("providers.works", side_effect=pages), patch("providers.chat", side_effect=self.scored):
            self.lib.run("ask")
        self.assertEqual(self.lib.totals(), (120,120,0))
        self.assertEqual(self.lib.counts["rounds"], 12)
        self.assertEqual(self.lib.counts["model"], 24)
        self.assertEqual(self.lib.counts["openalex"], 12)

    def test_low_yield_search_continues_past_five_times_target(self):
        self.enable_auto()
        self.cfg["search"]["semantic_limit"] = 0
        self.lib.put(self.lib.plan_key, dict(PLAN, count=2))
        pages = [[paper(i, abstract=""), paper(i + 1, abstract="")] for i in range(0,10,2)]
        pages.append([paper(10), paper(11)])
        with patch("providers.works", side_effect=pages), patch("providers.chat", side_effect=self.scored):
            self.lib.run("ask")
        self.assertEqual(self.lib.counts["rounds"], 6)
        self.assertEqual(len(self.lib.results()), 2)

    def test_auto_small_task_stops_and_reuses_cache(self):
        self.enable_auto()
        self.lib.put(self.lib.plan_key, dict(PLAN, count=2))
        with patch("providers.works", side_effect=[[paper(1), paper(2)], [paper(2),paper(3)]]) as works, \
             patch("providers.chat", side_effect=self.scored) as model:
            self.lib.run("ask")
            self.assertEqual(works.call_args.args[0]["per_page"],2)
            self.assertEqual(self.lib.counts["rounds"],1)
            with Library(self.cfg, self.root, log=lambda msg: None) as other:
                other.run("ask")
                self.assertEqual(len(other.results()),2)
            model.assert_called_once()
            self.assertEqual(works.call_count, 2)

    def test_auto_download_only_requests_missing_files(self):
        self.enable_auto()
        ids = [f"W{i}" for i in range(9)]
        for i, wid in enumerate(ids):
            with self.lib.db:
                self.lib.ingest(paper(i), {})
            self.lib.decide(wid, "include")
        self.lib.file_path(ids[0]).touch()
        with patch("providers.download") as request:
            self.lib.run("download",ids)
            self.assertEqual(request.call_count,8)
            self.assertEqual(self.lib.counts["openalex"],8)
            self.assertEqual(self.lib.remaining_downloads(800), 800)

    def test_legacy_metadata_does_not_trigger_refresh(self):
        with self.lib.db:
            self.lib.ingest(dict(paper(1), xml="missing", xml_error="old"), {})
        self.lib.decide("W1", "include")
        with patch("providers.works") as lookup:
            self.lib.refresh()
            lookup.assert_not_called()
        item = self.lib.results()[0]
        self.assertEqual(item["pdf"], "ready")
        self.assertNotIn("xml", item)
        self.assertNotIn("xml_error", item)

    def test_search_csv_topic_exports_all_in_rank_order_without_pdf_selection(self):
        import app
        handler = MagicMock()
        handler.path = "/search.csv?id=demo"
        handler.scope.return_value = "session"
        handler.wfile = io.BytesIO()
        papers = [
            dict(paper(2), title='=Test, "title"', abstract="摘要一\n摘要二", score=95,
                 reason="相关", evidence=ABSTRACT, pdf="lookup", s2_pdf="private-url",
                 sources=[{"route":"semantic"},{"route":"semantic_scholar"}]),
            dict(paper(1), pdf="saved", pdf_source="PMC", score=80, pmc_pdf=True)]
        snapshot = dict(question="光催化", papers=papers, targets={"count":2}, checking_pdf=True,
                        summary=dict(rounds=1, openalex=2, model=3), candidates=15, included=10, busy=False)
        with patch("app.state", return_value=snapshot) as state:
            app.Handler.do_GET(handler)
            state.assert_called_once_with("demo", "session")
        data = handler.wfile.getvalue()
        handler.headers_for.assert_called_once_with(200, "text/csv; charset=utf-8", len(data), "search-results.csv")
        self.assertTrue(data.startswith(b"\xef\xbb\xbf"))
        self.assertNotIn(b"private-url", data)
        rows = list(csv.DictReader(io.StringIO(data.decode("utf-8-sig"))))
        self.assertEqual([r["文献 ID"] for r in rows], ["W2", "W1"])
        self.assertEqual(rows[0]["标题"], "'" + papers[0]["title"])
        self.assertEqual(rows[0]["摘要"], papers[0]["abstract"])
        self.assertEqual(rows[0]["检索来源"], "OpenAlex 语义 + Semantic Scholar")
        self.assertEqual(rows[0]["检索内容"], "光催化")
        self.assertEqual(rows[0]["去重候选数"], "15")
        self.assertEqual(rows[0]["PDF 状态"], "检查中")
        self.assertEqual(rows[1]["实际下载来源"], "PMC")
        self.assertTrue(all(None not in r and None not in r.values() for r in rows))

    def test_search_csv_keeps_doi_gaps_errors_and_invalid_entries(self):
        from batch_export import search_csv
        dois = ["10.1234/a", "10.1234/b", "10.1234/c"]
        snapshot = dict(question="\n".join(dois), targets=dict(mode="doi",dois=dois,invalid=["10.1234/"],count=3),
                        papers=[dict(paper(1,dois[1]),pdf="ready",reason="完全匹配")], checking_pdf=False,
                        candidates=1, included=1, summary={"doi_errors":{"semantic_scholar":{dois[2]:"超时"}}})
        rows = list(csv.DictReader(io.StringIO(search_csv(snapshot).decode("utf-8-sig"))))
        self.assertEqual([r["DOI"] for r in rows], dois + ["10.1234/"])
        self.assertEqual([r["检索结果"] for r in rows], ["未命中","精确命中","查询未完成","DOI 格式无效"])
        self.assertEqual(rows[1]["匹配依据"], "完全匹配")
        self.assertEqual(rows[1]["相关性评分"], "")
        self.assertEqual(rows[2]["失败原因"], "Semantic Scholar · 超时")
        self.assertEqual(rows[3]["DOI 链接"], "")

    def test_search_csv_requires_visible_query(self):
        import app
        for path in ("/search.csv", "/search.csv?id=other"):
            handler = MagicMock()
            handler.path = path
            handler.scope.return_value = "session"
            with patch("app.recent_queries",return_value={}), patch("app.Library") as library:
                app.Handler.do_GET(handler)
            self.assertEqual(handler.respond.call_args.args[1],400)
            library.assert_not_called()
            handler.wfile.write.assert_not_called()

    def test_retired_download_requests(self):
        import app
        with patch("app.recent_queries", return_value={}), patch("app.Library") as library:
            with self.assertRaisesRegex(ValueError, "仅支持下载 PDF"):
                app.change(dict(id="original", action="download", selected=["W1"], format="xml"))
            handler = MagicMock()
            handler.scope.return_value = ""
            handler.path = "/papers.zip?format=xml&paper=W1"
            app.Handler.do_GET(handler)
            handler.respond.assert_called_once_with({"error": "仅支持下载 PDF"}, 400)
            handler.archive.assert_not_called()
            handler.path = "/xml/W1.tei.xml"
            app.Handler.do_GET(handler)
            handler.send_error.assert_called_once_with(404)
            library.assert_not_called()

    def test_single_pdf_uses_original_doi_and_actual_source(self):
        import app
        with self.lib.db:
            self.lib.ingest(paper(1, doi="10.9999/example:one"), {"route": "semantic"})
        self.lib.decide("W1", "include")
        self.lib.limits["pdf_per_run"] = 1
        def retrieve(p, path):
            path.write_bytes(b"downloaded")
            return "ChemCrow · PMC"
        with patch.object(self.lib, "fetch_file", side_effect=retrieve) as fetch:
            self.lib.run("download", ["W1"])
            self.lib.run("download", ["W1"])
            fetch.assert_called_once()
        with patch("app.recent_queries", return_value={"a":"test"}), patch("app.Library") as library:
            library.return_value.__enter__.return_value = self.lib
            item = app.state("a")["papers"][0]
        self.assertEqual(item["pdf_filename"], "10.9999_example_one.pdf")
        self.assertEqual(item["pdf_source"], "ChemCrow · PMC")
        self.assertEqual(item["sources"][0]["route"], "semantic")

    def test_browser_zip_count_includes_cached_papers_and_excludes_failures(self):
        import app
        papers = [dict(paper(i), pdf="saved") for i in range(1, 9)]
        files = MagicMock()
        files.file_path.return_value = self.root / "cached.pdf"
        files.file_path.return_value.write_bytes(b"%PDF-cached")
        for saved in (8, 5, 0):
            files.downloadable_results.return_value = {
                p["id"]: dict(p, pdf="saved" if i < saved else "failed") for i, p in enumerate(papers)}
            handler = MagicMock()
            handler.wfile = io.BytesIO()
            with patch("app.Library") as library:
                library.return_value.__enter__.return_value = files
                app.Handler.archive(handler, self.cfg, [p["id"] for p in papers])
            self.assertEqual(handler.headers_for.call_args.kwargs["pdf_count"], saved)
            with zipfile.ZipFile(handler.wfile) as archive:
                self.assertEqual(sum(name.endswith(".pdf") for name in archive.namelist()), saved)
                self.assertEqual(sum(name.endswith(".csv") for name in archive.namelist()), 1)

    def test_zip_one_folder_named_pdf_and_manifest(self):
        import app
        with self.lib.db:
            self.lib.ingest(dict(paper(1), xml="saved"), {})
        self.lib.decide("W1", "include")
        self.lib.limits["pdf_per_run"] = 1
        with patch("providers.download", side_effect=lambda wid, path, mb: path.write_bytes(b"local pdf")):
            self.lib.run("download", ["W1"])
        handler = MagicMock()
        handler.wfile = io.BytesIO()
        with patch("app.Library") as library:
            library.return_value.__enter__.return_value = self.lib
            app.Handler.archive(handler, self.cfg, ["W1", "W1"])
        with zipfile.ZipFile(handler.wfile) as archive:
            folder = archive.namelist()[0].split("/")[0]
            self.assertRegex(folder, r"^Literature_\d{8}_\d{6}$")
            self.assertEqual(archive.namelist(), [folder + "/10.1_1.pdf", folder + "/文献清单.csv"])
            self.assertEqual(archive.read(folder + "/10.1_1.pdf"), b"local pdf")
            manifest = archive.read(folder + "/文献清单.csv")
            self.assertTrue(manifest.startswith(b"\xef\xbb\xbf"))
            rows = list(csv.DictReader(io.StringIO(manifest.decode("utf-8-sig"))))
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["DOI"], "10.1/1")
            self.assertEqual(rows[0]["PDF 文件名"], "10.1_1.pdf")
            self.assertEqual(rows[0]["实际下载来源"], "OpenAlex")
        self.assertFalse((self.root / "exports").exists())
        self.assertEqual(self.lib.file_path("W1").read_bytes(), b"local pdf")

    def test_manifest_handles_collisions_missing_doi_and_failures(self):
        from batch_export import Batch
        saved = dict(pdf="saved", pdf_source="ChemCrow · PMC", title='中文, "标题"\n说明',
                     authors=["A", "B"], sources=[{"route": "semantic"}, {"route": "keyword"}])
        records = [dict(saved, id="W1", doi="10.1000/A:B"), dict(saved, id="W2", doi="10.1000/a/b"),
                   dict(saved, id="PMC33", doi=""), dict(saved, id="W4", doi="10.1000/" + "文"*120),
                   dict(saved, id="W5", doi="10.1000/test", pdf="failed", error="连接超时", title="=1+1")]
        with patch.object(self.lib, "results", return_value=records):
            batch = Batch(self.lib, [p["id"] for p in records])
            with self.assertRaises(ValueError):
                Batch(self.lib, ["W99"])
            failed = Batch(self.lib, ["W5"])
        rows = list(csv.DictReader(io.StringIO(batch.csv.decode("utf-8-sig"))))
        self.assertEqual(len(rows), 5)
        self.assertEqual(list(batch.pdfs)[:3], ["10.1000_A_B.pdf", "10.1000_a_b_2.pdf", "PMC33.pdf"])
        self.assertEqual([r["PDF 文件名"] for r in rows], [*batch.pdfs, ""])
        self.assertLessEqual(len(rows[3]["PDF 文件名"].encode()), 144)
        self.assertEqual(rows[3]["DOI"], records[3]["doi"])
        self.assertEqual(rows[0]["标题"], saved["title"])
        self.assertEqual(rows[0]["检索来源"], "OpenAlex 语义 + OpenAlex 关键词")
        self.assertEqual(rows[0]["实际下载来源"], "ChemCrow · PMC")
        self.assertEqual(rows[-1]["实际下载来源"], "")
        self.assertEqual(rows[-1]["失败原因"], "连接超时")
        self.assertEqual(rows[-1]["标题"], "'=1+1")
        self.assertEqual(failed.pdfs, {})
        self.assertIn("连接超时", failed.csv.decode("utf-8-sig"))
