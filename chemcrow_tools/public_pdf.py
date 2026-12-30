"""Read an external open-access PDF safely, including redirects and publisher landing pages."""
import ipaddress
import os
import re
import socket
from contextlib import ExitStack, contextmanager
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

import requests
import urllib3

import providers
from providers import ApiError, TransientError


class Citation(HTMLParser):
    link = None

    def handle_starttag(self, tag, attrs):
        fields = dict(attrs)
        if tag == "meta" and (fields.get("name") or "").lower() == "citation_pdf_url":
            self.link = fields.get("content")
        if tag == "link" and fields.get("type") == "application/pdf":
            self.link = fields.get("href")


def destination(url):
    # API metadata, redirects and HTML are untrusted. Resolve once and connect to that exact IP.
    if not isinstance(url, str) or len(url) > 4096 or re.search(r"[\s\\\x00-\x1f]", url):
        raise ApiError("无效的全文地址")
    parts = urlsplit(url)
    host = parts.hostname or ""
    # Apply the same source exclusions to third-party links and each redirect.
    if ("." + host.rstrip(".")).endswith((".chemrxiv.org", ".unpaywall.org", ".arxiv.org")):
        raise ApiError("已跳过停用的全文来源")
    if (parts.scheme != "https" or parts.username is not None or parts.port not in (443, None)
            or not re.fullmatch("[A-Za-z0-9.-]+", host) or "." not in host):
        raise ApiError("仅允许公开 HTTPS 全文地址")
    providers.pacer.check_pdf(host.rstrip("."))
    addresses = [ipaddress.ip_address(info[4][0]) for info in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)]
    if not addresses or any(not addr.is_global or addr.is_multicast or addr.is_reserved
                            or getattr(addr, "ipv4_mapped", None) for addr in addresses):
        raise ApiError("全文地址指向非公网主机")
    addr = min(addresses, key=lambda a: a.version)
    path = parts.path or "/"
    if parts.query:
        path += "?" + parts.query
    return host, str(addr), path


@contextmanager
def pdf_pool(host, ip):
    # CONNECT to the validated public address, retaining the publisher name for TLS.
    options = dict(server_hostname=host, assert_hostname=host, cert_reqs="CERT_REQUIRED",
                   timeout=urllib3.Timeout(connect=15, read=60))
    proxy = os.getenv("PDF_HTTPS_PROXY", "").strip()
    if proxy:
        with urllib3.ProxyManager(proxy, **options) as manager:
            yield manager.connection_from_host(ip, port=443, scheme="https")
    else:
        with urllib3.HTTPSConnectionPool(ip, port=443, **options) as pool:
            yield pool


def fetch(url, target, max_mb, *, probe=False):
    landing = False
    try:
        for _ in range(6):
            host, ip, path = destination(url)
            with pdf_pool(host, ip) as pool:
                headers = {"Host": host, "User-Agent": "LiteratureAssistant/1.0",
                           "Accept-Encoding": "identity", "Accept": "application/pdf,text/html"}
                opts = {}
                if probe:
                    opts["timeout"] = urllib3.Timeout(connect=10, read=12)
                with ExitStack() as cleanup:
                    # Every redirect and citation link has its own destination. A queued
                    # probe or download must see a challenge received by the previous one.
                    site = host.rstrip(".")
                    with providers.pacer.pdf_lock(site):
                        providers.pacer.check_pdf(site)
                        providers.pacer.wait(site)
                        raw = pool.urlopen("GET", path, redirect=False, retries=False, preload_content=False,
                                           headers=headers, **opts)
                        response = requests.Response()
                        response.raw = raw
                        cleanup.enter_context(response)
                        code = raw.status
                        delay = providers.retry_after_seconds(raw.headers.get("Retry-After"))
                        if raw.headers.get("cf-mitigated", "").lower() == "challenge":
                            providers.pacer.pdf_challenge(site, code, delay)
                        providers.pacer.received(site, code, delay)
                    if code in (301, 302, 303, 307, 308) and raw.headers.get("Location"):
                        url = urljoin(url, raw.headers["Location"])
                        continue
                    if code in (408, 429, 500, 502, 503, 504):
                        raise TransientError(f"全文 HTTP {code}", delay)
                    if code != 200:
                        raise ApiError(f"全文 HTTP {code}")
                    if "text/html" in raw.headers.get("Content-Type", "").lower() and not landing:
                        parser = Citation()
                        parser.feed(raw.read(512 * 1024, decode_content=False).decode("utf-8", "ignore"))
                        if not parser.link:
                            raise ApiError("落地页未提供公开 PDF")
                        url = urljoin(url, parser.link)
                        landing = True
                        continue
                    if probe:
                        size = raw.headers.get("Content-Length", "")
                        if size.isdigit() and int(size) > max_mb * 1024**2:
                            raise ApiError("文件超出大小限制")
                        if b"%PDF-" not in raw.read(1024, decode_content=False):
                            raise ApiError("未检测到 PDF 文件头")
                        return
                    providers.save_content(response, target, max_mb)
                    return
        raise ApiError("全文跳转次数过多")
    except urllib3.exceptions.SSLError as exc:
        raise providers.tls_error("全文站点", exc) from None
    except (urllib3.exceptions.HTTPError, socket.gaierror, TimeoutError, ConnectionError):
        raise TransientError("全文站点连接或传输失败") from None
    except (TypeError, ValueError, UnicodeError):
        raise ApiError("无效的全文链接或页面") from None
