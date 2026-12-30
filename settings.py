import json
import os
from datetime import date
from hashlib import sha256
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent
CONFIG = ROOT / "config" / "config.json"
DATA = ROOT / "data"
LITERATURE_SOURCES = ("europepmc", "semantic_scholar")
CACHE_DEFAULTS = {
    "local": {"auto_cleanup": False, "history_days": 0, "link_days": 30},
    "public": {"auto_cleanup": True, "history_days": 30, "link_days": 7},
}
load_dotenv(ROOT / ".env")


def digest(value):
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True).encode()
    return sha256(encoded).hexdigest()


def validate(cfg):
    try:
        cache = cfg.setdefault("cache", {})
        for profile, defaults in CACHE_DEFAULTS.items():
            policy = cache.setdefault(profile, {})
            for field, default in defaults.items():
                value = policy.setdefault(field, default)
                if type(value) is not type(default) or (type(value) is int and not 0 <= value <= 36500):
                    raise ValueError(f"cache.{profile}.{field} 需为布尔值或对应的非负整数天数")
        research = cfg["research"]
        model = cfg["model"]
        search = cfg["search"]
        chemistry = cfg.setdefault("chemcrow", {})
        if type(cfg.setdefault("fulltext", {}).setdefault("multi_source", True)) is not bool:
            raise ValueError("fulltext.multi_source 需要布尔值")
        if type(chemistry.setdefault("enabled", True)) is not bool:
            raise ValueError("chemcrow.enabled 需要布尔值")
        sources = chemistry.setdefault("sources", list(LITERATURE_SOURCES))
        if (not isinstance(sources, list) or not sources or any(s not in LITERATURE_SOURCES for s in sources)
                or len(sources) != len(set(sources))):
            raise ValueError("chemcrow.sources 应为非空且无重复的来源列表，可选 " + ", ".join(LITERATURE_SOURCES))
        for field, default, upper in (("page_size", 10, 50), ("max_pages", 5, 100)):
            n = chemistry.setdefault(field, default)
            if type(n) is not int or not 1 <= n <= upper:
                raise ValueError(f"chemcrow.{field} 应为 1 至 {upper} 的整数")
        search.setdefault("default_count", 10)
        limits = cfg["limits"]
        limits.setdefault("max_rounds", "auto")
        limits.setdefault("model_per_day", "auto")
        for field in ("name", "question", "include", "exclude", "terms", "seeds"):
            if not isinstance(research[field], str):
                raise ValueError(f"研究方向字段 {field} 需要文本")
        if not research["name"].strip() or not research["question"].strip():
            raise ValueError("请输入文献库名称和研究问题")
        url = urlsplit(model["base_url"])
        if not url.hostname or url.username or url.query or url.fragment or (
            url.scheme != "https" and not (url.scheme == "http" and url.hostname in ("localhost", "127.0.0.1"))
        ):
            raise ValueError("模型地址需要使用 HTTPS 或本机 HTTP")
        if not model["model"].strip() or not model["key_env"].isidentifier():
            raise ValueError("请检查模型 ID 和密钥环境变量名")
        if model["key_env"] == "OPENALEX_API_KEY":
            raise ValueError("请单独配置模型密钥")
        if model["key_env"] == "DASHSCOPE_API_KEY" and not (
            url.hostname == "dashscope.aliyuncs.com" or url.hostname.endswith(".maas.aliyuncs.com")
            or url.hostname == "dashscope-intl.aliyuncs.com"
        ):
            raise ValueError("切换模型提供商时，请使用独立的密钥环境变量")
        if not isinstance(model["extra_body"], dict) or {"model", "messages"} & model["extra_body"].keys():
            raise ValueError("请检查 extra_body 参数")
        for group, ranges in (
            (search, dict(default_count=(1, 10000), year_from=(0, 3000), year_to=(0, 3000), keyword_limit=(0, 100),
                          semantic_limit=(0, 50), batch_size=(1, 15), overlap_days=(1, 3650))),
            (limits, dict(max_rounds=(1, 100), openalex_per_run=(0, 1000), openalex_per_day=(0, 10000),
                          model_per_run=(0, 500), model_per_day=(0, 10000), pdf_per_run=(0, 500), pdf_mb=(1, 500)))
        ):
            for field, (low, high) in ranges.items():
                if group is limits and field != "pdf_mb" and group[field] == "auto":
                    continue
                if type(group[field]) is not int or not low <= group[field] <= high:
                    raise ValueError(f"{field} 应为 {low} 至 {high} 的整数")
        if search["year_from"] > (search["year_to"] or date.today().year):
            raise ValueError("起始年份不能晚于结束年份")
        if not (search["keyword_limit"] or search["semantic_limit"]):
            raise ValueError("请至少启用一种检索")
    except (KeyError, TypeError, AttributeError) as exc:
        raise ValueError("配置结构不完整，请检查 config.json") from exc
    return cfg


def config():
    return validate(json.loads(CONFIG.read_text(encoding="utf-8-sig")))


def key(name):
    value = os.getenv(name)
    if not value:
        raise ValueError(f"请在 .env 配置 {name} 后重启")
    return value
