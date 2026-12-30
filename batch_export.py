"""Export search snapshots and Windows-friendly PDF batches."""
import csv
import io
import re
from datetime import datetime
from urllib.parse import quote


ROUTES = {"local": "历史题录", "catalog": "文献库", "keyword": "OpenAlex 关键词", "semantic": "OpenAlex 语义", "openalex_doi": "OpenAlex DOI",
          "chemcrow": "Europe PMC", "europepmc": "Europe PMC",
          "semantic_scholar": "Semantic Scholar"}
CSV_NAME = "文献清单.csv"
HEADERS = ("序号", "PDF 文件名", "DOI", "标题", "作者", "年份", "期刊", "相关性评分",
           "入选理由", "检索来源", "实际下载来源", "下载状态", "失败原因", "DOI 链接", "文献 ID")


def pdf_name(paper, used):
    value = paper.get("doi") or paper["id"]
    stem = re.sub(r'[\x00-\x1f<>:"/\\|?*]', "_", value).strip(" .")
    # Reserve space for the batch directory, extension and any collision suffix.
    stem = stem.encode("utf-8")[:140].decode("utf-8", "ignore").rstrip(" .") or paper["id"]
    if re.fullmatch(r"(?i:con|prn|aux|nul|com\d|lpt\d)(?:\..*)?", stem):
        stem = "_" + stem
    name = stem + ".pdf"
    index = 1
    while name.casefold() in used:
        index += 1
        name = f"{stem}_{index}.pdf"
    used.add(name.casefold())
    return name


def cell(value):
    text = "" if value is None else str(value)
    # Treat untrusted titles and other metadata as text in spreadsheet programs.
    return "'" + text if text.lstrip().startswith(("=", "+", "-", "@")) else text


def source_names(paper):
    routes = (s.get("route") for s in paper.get("sources", []))
    return " + ".join(dict.fromkeys(ROUTES.get(r, r) for r in routes if r))


def search_rows(snapshot):
    """Keep ranking for topics and preserve gaps in the ordered DOI list."""
    papers, targets = snapshot["papers"], snapshot["targets"]
    if targets.get("mode") != "doi":
        for paper in papers:
            yield paper.get("doi"), paper, "已入选", ""
        if not papers:
            yield "", {}, "检索中断" if snapshot["summary"].get("interrupted") else "无结果", ""
        return
    matched = {p["doi"]: p for p in papers}
    summary = snapshot["summary"]
    for doi in targets["dois"]:
        if doi in matched:
            yield doi, matched[doi], "精确命中", ""
            continue
        errors = [f"{ROUTES.get(route, route)} · {failed[doi]}"
                  for route, failed in summary.get("doi_errors", {}).items() if doi in failed]
        status = "查询未完成" if errors or summary.get("interrupted") else "未命中"
        yield doi, {}, status, "；".join(errors)
    for raw in targets.get("invalid", []):
        yield raw, {}, "DOI 格式无效", ""


def search_csv(snapshot):
    targets, summary = snapshot["targets"], snapshot["summary"]
    exact = targets.get("mode") == "doi"
    checking = snapshot["checking_pdf"]
    pdf_labels = {"saved": "已保存", "ready": "可下载", "failed": "下载失败",
                  "lookup": "检查中" if checking else "未确认", "missing": "暂无 PDF"}
    text = io.StringIO(newline="")
    writer = csv.writer(text)
    writer.writerow(("序号", "检索结果", "DOI", "标题", "作者", "年份", "期刊", "检索来源",
                     "相关性评分", "匹配依据" if exact else "入选理由", "原文依据", "摘要",
                     "PDF 状态", "可用来源", "实际下载来源", "失败原因", "DOI 链接", "文献 ID",
                     "检索方式", "检索内容", "目标篇数", "返回篇数", "去重候选数", "符合条件数",
                     "检索轮次", "OpenAlex 检索调用次数", "模型调用次数", "检索状态", "PDF 检查状态", "导出时间"))
    context = ("DOI 精确检索" if exact else "主题检索", snapshot["question"], targets.get("count"),
               len(snapshot["papers"]), snapshot["candidates"], snapshot["included"], summary.get("rounds"),
               summary.get("openalex"), summary.get("model"), summary.get("status"),
               "进行中" if checking else "未运行" if not summary.get("pdf_checked") else "已结束",
               datetime.now().astimezone().isoformat(timespec="seconds"))
    for i, (doi, p, status, error) in enumerate(search_rows(snapshot), 1):
        hint = p.get("pdf_hint") or " + ".join(name for name, key in (("PMC", "pmc_pdf"), ("OpenAlex", "available"))
                                              if p.get(key))
        row = (i, status, doi, p.get("title"), "；".join(p.get("authors") or []), p.get("year"),
               p.get("journal"), source_names(p), p.get("score"), p.get("reason"), p.get("evidence"),
               p.get("abstract"), pdf_labels.get(p.get("pdf")), hint, p.get("pdf_source"),
               error or p.get("error"), "https://doi.org/" + quote(doi) if doi and status != "DOI 格式无效" else "",
               p.get("id"), *context)
        writer.writerow(map(cell, row))
    return text.getvalue().encode("utf-8-sig")


class Batch:
    def __init__(self, lib, selected):
        papers = lib.downloadable_results()
        if not selected or not set(selected) <= papers.keys():
            raise ValueError("请选择当前结果中的文献")
        self.folder = datetime.now().strftime("Literature_%Y%m%d_%H%M%S")
        self.pdfs = {}
        used = set()
        text = io.StringIO(newline="")
        writer = csv.writer(text)
        writer.writerow(HEADERS)
        for i, wid in enumerate(dict.fromkeys(selected), 1):
            p = papers[wid]
            doi = p.get("doi") or ""
            sources = source_names(p)
            filename = ""
            if p["pdf"] == "saved":
                filename = pdf_name(p, used)
                self.pdfs[filename] = lib.file_path(wid)
            row = (i, filename, doi, p.get("title"), "；".join(p.get("authors") or []),
                   p.get("year"), p.get("journal"), p.get("score"), p.get("reason"), sources,
                   (p.get("pdf_source") or "未记录") if filename else "",
                   "已保存" if filename else "未下载", "" if filename else p.get("error") or "未取得 PDF",
                   "https://doi.org/" + quote(doi) if doi else "", wid)
            writer.writerow(map(cell, row))
        self.csv = text.getvalue().encode("utf-8-sig")

    def archive(self, out):
        for name, path in self.pdfs.items():
            out.write(path, self.folder + "/" + name)
        out.writestr(self.folder + "/" + CSV_NAME, self.csv)
