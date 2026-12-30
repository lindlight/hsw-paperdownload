import argparse
import json
import mimetypes
import os
import re
import secrets
import shutil
import sqlite3
import sys
import tempfile
import threading
import webbrowser
import zipfile
from contextlib import closing, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

from batch_export import Batch, pdf_name, search_csv
from chemcrow_tools import doi_lookup
from chemcrow_tools.catalog import Catalog, history_files, import_files, manifest_files
from library import Library, dumps
from providers import ApiError, BudgetError
from settings import DATA, ROOT, config, digest

ACTIONS = ("plan", "run", "update", "resume", "download", "refresh")
ERRORS = (ValueError, ApiError, BudgetError, OSError)
guard = threading.Lock()
job = {}
checks = {}
check_slot = threading.Semaphore(1)
checks_lock = threading.Lock()


@contextmanager
def exclusive():
    DATA.mkdir(exist_ok=True)
    with (DATA / "job.lock").open("a+b") as lock_file:
        try:
            if os.name == "nt":
                import msvcrt
                lock_file.seek(0)
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise ValueError("已有任务正在运行，稍后再试") from None
        yield


def execute(action, cfg, log):
    with exclusive(), Library(cfg, log=log) as lib:
        lib.run(action)


def recent_queries(scope=""):
    DATA.mkdir(exist_ok=True)
    with closing(sqlite3.connect(DATA / "usage.sqlite", timeout=10)) as db:
        db.execute("CREATE TABLE IF NOT EXISTS queries(id TEXT PRIMARY KEY, question TEXT NOT NULL)")
        return dict(db.execute("SELECT id,question FROM queries WHERE id GLOB ? ORDER BY rowid DESC",
                               (scope + "*" if scope else "?" * 24,)))


def query_config(qid, question):
    cfg = config()
    cfg["owner"] = qid[:-24] if len(qid) == 56 else ""
    if qid != "original":
        cfg["research"] = dict(name="检索 · " + qid, question=question, include="", exclude="", terms="", seeds="")
    return cfg


def visible_summary(summary):
    """Hide retired network warnings in the UI without modifying the stored run."""
    if not summary:
        return {}
    messages = summary.get("status", "").split("。")
    status = "。".join(m for m in messages if not m.startswith("ChemCrow · arXiv 检索未完成"))
    visible = dict(summary, status=status or "已完成")
    if "failed_routes" in summary:
        visible["failed_routes"] = [s for s in summary["failed_routes"] if s != "arxiv"]
    if "source_hits" in summary:
        visible["source_hits"] = {s: n for s, n in summary["source_hits"].items() if s != "arxiv"}
    return visible


def state(qid, scope=""):
    busy = guard.locked()
    checking = qid in checks
    recent = recent_queries(scope)
    if qid and qid not in recent and (scope or qid != "original"):
        raise ValueError("检索记录不存在")
    cfg = query_config(qid or "original", recent.get(qid))
    with Library(cfg) as lib:
        papers = lib.results() if qid else []
        for paper in papers:
            paper.pop("s2_pdf", None)
            paper.pop("s2_checked_day", None)
            paper.pop("epmc_links", None)
            paper.pop("oa_pdf_url", None)
            paper.pop("pdf_hint_url", None)
            if paper["pdf"] == "saved":
                paper["pdf_filename"] = pdf_name(paper, set())
        total, included, pending = lib.totals() if qid else (0, 0, 0)
        history = [dict(id=k, question=v) for k, v in list(recent.items())[:30]]
        if not scope:
            history.append(dict(id="original", question=config()["research"]["question"]))
        return dict(id=qid, question=cfg["research"]["question"] if qid else "", papers=papers,
                    default_count=cfg["search"]["default_count"],
                    batch_limit=lib.limit("pdf_per_run", len(papers)),
                    history=history, pending=pending, limit=lib.remaining_downloads(len(papers)),
                    targets=lib.get("targets") or {}, summary=visible_summary(lib.get("summary")),
                    retryable=lib.retryable() if qid else [],
                    candidates=total, included=included, checking_pdf=checking,
                    busy=busy or guard.locked(), job=job.copy() if qid and job.get("id") == qid else {})


def finish_checks(lib, qid, token, original):
    """Continue in the request worker, outside the foreground lock."""
    try:
        with check_slot:
            if token.is_set():
                return
            lib.log = lambda _: None
            lib.network.log = lib.log
            lib.check_pdfs(cancel=token)
            if token.is_set():
                return
            summary = dict(original, **lib.counts)
            if lib.warnings:
                summary["status"] = "。".join(lib.warnings)
            with lib.db:
                # Never replace a later search's summary.
                lib.db.execute("UPDATE state SET value=? WHERE name='summary' AND value=?",
                               (dumps(summary), dumps(original)))
    finally:
        with checks_lock:
            if checks.get(qid) is token:
                del checks[qid]


def background(action, cfg, selected):
    def progress(message):
        job["message"] = message

    foreground = True
    qid = job["id"]
    try:
        with Library(cfg, log=progress) as lib:
            with exclusive():
                lib.run(action, selected, defer_pdf=True)
                job["message"] = "。".join(lib.warnings)
                if action == "download":
                    job["message"] = "。".join([f"新下载 {lib.counts['saved']} 篇，失败 {lib.counts['failed']} 篇", *lib.warnings])
            if action in ("ask", "resume", "retry") and lib.pdf_candidates():
                original = lib.get("summary")
                token = threading.Event()
                with checks_lock:
                    checks[qid] = token
                foreground = False
                guard.release()
                finish_checks(lib, qid, token, original)
    except ERRORS as exc:
        if foreground:
            job["message"] = str(exc)
    except Exception as exc:
        if foreground:
            job["message"] = "任务中止，错误类型 " + type(exc).__name__
    finally:
        if foreground:
            guard.release()


def change(data, scope=""):
    if not guard.acquire(blocking=False):
        raise ValueError("请等待当前任务结束")
    started = False
    try:
        recent = recent_queries(scope)
        action = data.get("action")
        qid = data.get("id")
        selected = data.get("selected")
        if action == "ask":
            question = data["question"].strip()
            if not 1 <= len(question) <= 4000:
                raise ValueError("请输入 1 至 4000 字的文献需求")
            identity = [scope, question] if scope else question
            # Keep old topic runs for the same text separate from identifier results.
            if doi_lookup.parse(question):
                identity = ["doi", scope, question]
            qid = scope + digest(identity)[:24]
            with closing(sqlite3.connect(DATA / "usage.sqlite", timeout=10)) as db, db:
                db.execute("INSERT OR REPLACE INTO queries VALUES(?,?)", (qid, question))
        elif action in ("download", "resume", "retry") and (qid in recent or (not scope and qid == "original")):
            question = recent.get(qid)
        else:
            raise ValueError("请先选择检索结果")
        cfg = query_config(qid, question)
        if action in ("ask", "retry", "resume") and doi_lookup.parse(question or ""):
            # Only history visible to this session can supply cached metadata.
            cfg["doi_cache_names"] = ["检索 · " + key for key in recent if key != qid]
            if not scope:
                cfg["doi_cache_names"].append(config()["research"]["name"])
        if action == "download":
            if data.get("format", "pdf") != "pdf":
                raise ValueError("仅支持下载 PDF")
            with Library(cfg) as lib:
                lib.check_selection(selected)
        if action == "retry":
            selected = data.get("routes")
            with Library(cfg) as lib:
                lib.check_retry(selected)
        if action != "download":
            with checks_lock:
                if qid in checks:
                    checks[qid].set()
        job.clear()
        job.update(id=qid, action=action, message="正在准备…")
        threading.Thread(target=background, args=(action, cfg, selected)).start()
        started = True
        return qid
    finally:
        if not started:
            guard.release()


class Handler(BaseHTTPRequestHandler):
    timeout = 30
    new_session = None

    def log_message(self, *args):
        pass

    def allowed_host(self):
        if self.server.public_host:
            return self.headers.get("Host") == self.server.public_host
        port = self.server.server_port
        return self.headers.get("Host") in (f"127.0.0.1:{port}", f"localhost:{port}")

    def scope(self):
        if not self.server.public_host:
            return ""
        match = re.search(r"(?:^|;\s*)hsw_papers=([a-f0-9]{64})(?:;|$)", self.headers.get("Cookie", ""))
        if match:
            return digest(match[1])[:32]
        self.new_session = secrets.token_hex(32)
        return digest(self.new_session)[:32]

    def headers_for(self, status, mime, size, attachment=None):
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(size))
        self.send_header("Cache-Control", "no-store")
        if self.new_session:
            self.send_header("Set-Cookie", f"hsw_papers={self.new_session}; Path=/; HttpOnly; SameSite=Lax; Max-Age=2592000")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'; base-uri 'none'")
        if attachment:
            self.send_header("Content-Disposition", "attachment; filename*=UTF-8''" + quote(attachment, safe=""))
        self.end_headers()

    def respond(self, obj, code=200):
        payload = dumps(obj).encode()
        self.headers_for(code, "application/json; charset=utf-8", len(payload))
        self.wfile.write(payload)

    def archive(self, cfg, ids):
        with Library(cfg) as lib, tempfile.TemporaryFile() as stream:
            batch = Batch(lib, ids)
            with zipfile.ZipFile(stream, "w") as archive:
                batch.archive(archive)
            self.headers_for(200, "application/zip", stream.tell(), batch.folder + ".zip")
            stream.seek(0)
            shutil.copyfileobj(stream, self.wfile)

    def do_GET(self):
        if not self.allowed_host():
            return self.send_error(403)
        path = urlsplit(self.path).path
        params = parse_qs(urlsplit(self.path).query)
        qid = params.get("id", [""])[0]
        try:
            if path == "/library":
                offset = int(params.get("offset", ["0"])[0])
                if not 0 <= offset <= 100000000:
                    raise ValueError("无效页码")
                with closing(Catalog(DATA, self.scope())) as catalog:
                    return self.respond(catalog.page(params.get("q", [""])[0][:400], offset))
            if re.fullmatch(r"/library/[0-9]{1,18}", path):
                name = params.get("attachment", [""])[0]
                with closing(Catalog(DATA, self.scope())) as catalog:
                    file = catalog.open_item(int(path.split("/")[-1]), name)
                if not file:
                    return self.send_error(404)
                with file.open("rb") as stream:
                    mime = "application/octet-stream" if name else "application/pdf"
                    self.headers_for(200, mime, file.stat().st_size, name)
                    return shutil.copyfileobj(stream, self.wfile)
            if path == "/state":
                return self.respond(state(qid, self.scope()))
            if path == "/search.csv":
                if not qid:
                    raise ValueError("请先选择检索记录")
                snapshot = state(qid, self.scope())
                if snapshot["busy"]:
                    raise ValueError("请等待当前任务结束后再导出")
                payload = search_csv(snapshot)
                self.headers_for(200, "text/csv; charset=utf-8", len(payload), "search-results.csv")
                return self.wfile.write(payload)
            if path.startswith("/pdf/") or path == "/papers.zip":
                scope = self.scope()
                recent = recent_queries(scope)
                if qid not in recent and (scope or qid not in ("", "original")):
                    return self.send_error(404)
                cfg = query_config(qid or "original", recent.get(qid))
                if path == "/papers.zip":
                    if params.get("format", ["pdf"]) != ["pdf"]:
                        raise ValueError("仅支持下载 PDF")
                    return self.archive(cfg, params.get("paper", []))
            if path in ("/", "/style.css", "/ui.js"):
                file = ROOT / "web" / (path[1:] or "index.html")
            elif re.fullmatch(r"/pdf/(?:W|PMC|L)[0-9]+\.pdf", path):
                with Library(cfg) as lib:
                    wid = path[5:-4]
                    if not any(p["id"] == wid and p["pdf"] == "saved" for p in lib.results()):
                        return self.send_error(404)
                    file = lib.file_path(wid)
            else:
                return self.send_error(404)
            if not file.is_file() or file.is_symlink():
                return self.send_error(404)
            mime = mimetypes.guess_type(file.name)[0]
            if file.suffix == ".js":
                mime = "text/javascript"
            with file.open("rb") as stream:
                self.headers_for(200, mime, file.stat().st_size)
                shutil.copyfileobj(stream, self.wfile)
        except ERRORS as exc:
            self.respond({"error": str(exc)}, 400)

    def do_POST(self):
        if (not self.allowed_host() or self.path != "/action" or self.headers.get("Origin") != "http://" + self.headers["Host"]
                or self.headers.get_content_type() != "application/json"):
            return self.send_error(403)
        try:
            size = int(self.headers.get("Content-Length", 0))
            if not 0 < size <= 100000:
                raise ValueError("表单长度无效")
            qid = change(json.loads(self.rfile.read(size)), self.scope())
            self.respond({"id": qid})
        except ERRORS as exc:
            self.respond({"error": str(exc)}, 400)
        except (TypeError, KeyError, AttributeError):
            self.respond({"error": "请求参数无效"}, 400)


def import_history(cfg):
    files = history_files(DATA, cfg["research"]["name"])
    print("历史文献入库", import_files(DATA, files), flush=True)


def main():
    parser = argparse.ArgumentParser(description="本地研究文献库")
    parser.add_argument("action", nargs="?", default="web", choices=("web", "status", "import-library", *ACTIONS))
    parser.add_argument("--manifest-dir", type=Path, help="按指定目录的 completion.csv 导入正文和已确认附件")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--public-host", help="公网 HTTP 入口的主机名和端口，按浏览器隔离记录")
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()
    cfg = config()
    if args.action == "import-library":
        with exclusive():
            import_history(cfg)
            if args.manifest_dir:
                print("清单入库", import_files(DATA, manifest_files(args.manifest_dir)))
    elif args.action == "web":
        # Complete schema migration before the deployment health check. Large imports are resumable.
        Catalog(DATA).close()
        with ThreadingHTTPServer((args.host, args.port), Handler) as server:
            server.public_host = args.public_host
            threading.Thread(target=import_history, args=(cfg,), daemon=True).start()
            address = f"http://127.0.0.1:{server.server_port}"
            print("文献库", address, "按 Ctrl+C 关闭", flush=True)
            if not args.no_browser:
                webbrowser.open(address)
            server.serve_forever()
    elif args.action == "status":
        with Library(cfg) as lib:
            print(cfg["research"]["name"], lib.folder)
            print("今日 OpenAlex 请求", lib.used())
            for p in lib.records():
                print(p["id"], p["stage"], p["pdf"], p["title"])
    else:
        execute(args.action, cfg, print)
        if args.action == "plan":
            with Library(cfg) as lib:
                print(dumps(lib.get(lib.plan_key)))


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
    except ERRORS as exc:
        sys.exit(str(exc))
