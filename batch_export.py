"""Build a Windows-friendly PDF folder and the matching spreadsheet."""
import csv
import io
import re
from datetime import datetime
from urllib.parse import quote


ROUTES = {"local": "本地缓存", "keyword": "OpenAlex 关键词", "semantic": "OpenAlex 语义", "openalex_doi": "OpenAlex DOI",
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


class Batch:
    def __init__(self, lib, selected):
        papers = {p["id"]: p for p in lib.results()}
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
            routes = [s.get("route", "") for s in p.get("sources", [])]
            sources = " + ".join(dict.fromkeys(ROUTES.get(r, r) for r in routes if r))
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
