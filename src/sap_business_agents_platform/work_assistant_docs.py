"""Public documentation retrieval. No user text, cookies or business fields leave the host."""
from __future__ import annotations

import re
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit, urlunsplit
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


# Search the catalog locally. Only follow paths actually linked by an official
# page; even the model cannot construct a network request with user data.
CATALOG = {
    "sap-help": ("SAP Help Portal · S/4HANA FI MM 帮助 发票 采购 工作流", "https://help.sap.com/docs/"),
    "sap-api": ("SAP Business Accelerator Hub · OData API 业务数据接口", "https://api.sap.com/"),
    "codex": ("OpenAI Codex SDK · tools models configuration 工具 模型", "https://developers.openai.com/codex/"),
    "workbuddy": ("WorkBuddy CodeBuddy Python SDK · CLI 工具 模型 认证", "https://www.codebuddy.cn/docs/cli/sdk-python"),
    "workbuddy-errors": ("WorkBuddy CodeBuddy CLI troubleshooting · 故障排查", "https://www.codebuddy.cn/docs/cli/troubleshooting"),
}
HOSTS = {urlsplit(v[1]).hostname for v in CATALOG.values()}

# A local glossary maps *entire* vetted topics to public articles. Only constant
# addresses or links discovered in retrieved material may cross the boundary.
PUBLIC = {
    "inventory": ("Inventory · 库存 定义 计量", "https://en.wikipedia.org/wiki/Inventory"),
    "ap": ("Accounts payable · 应付 发票", "https://en.wikipedia.org/wiki/Accounts_payable"),
    "receiving": ("Goods receipt · 采购 入库", "https://en.wikipedia.org/wiki/Goods_receipt"),
    "odata": ("OData · 实体 分页 过滤", "https://www.odata.org/documentation/"),
    "a11y": ("Browser forms labels accessibility · 浏览器 表单 可访问性", "https://developer.mozilla.org/en-US/docs/Web/Accessibility"),
    "typescript": ("TypeScript types · 工程 类型检查", "https://www.typescriptlang.org/docs/"),
    "python": ("Python library · 工程 测试", "https://docs.python.org/3/library/"),
}
PUBLIC_HOSTS = {urlsplit(pair[1]).hostname for pair in PUBLIC.values()}
HOSTS |= PUBLIC_HOSTS

LIMIT = 1_000_000


def _url(url):
    link = urlsplit(url)
    if (link.scheme != "https" or link.hostname not in HOSTS or link.username or link.password
            or link.port not in (None, 443) or link.query or "\\" in url):
        raise ValueError("official_document_outside_catalog")
    return urlunsplit(("https", link.hostname, link.path or "/", "", ""))


class _Redirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return super().redirect_request(req, fp, code, msg, headers, _url(newurl))


class _Text(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.text, self.links, self.hidden = [], [], 0
        self.heading, self.prose = 0, False
        self.anchor = None

    def handle_starttag(self, tag, attrs):
        if re.fullmatch("h[1-6]",tag):
            self.heading += 1
        if tag in {"script", "style", "noscript", "title", "template"}:
            self.hidden += 1
        if tag == "a" and not self.hidden:
            self.anchor = [dict(attrs).get("href") or "", []]

    def handle_endtag(self, tag):
        if re.fullmatch("h[1-6]",tag):
            self.heading = max(0,self.heading-1)
        if tag == "a" and self.anchor:
            self.links.append((self.anchor[0]," ".join(self.anchor[1])[:180]))
            self.anchor = None
        if tag in {"script", "style", "noscript", "title", "template"}:
            self.hidden = max(0, self.hidden - 1)

    def handle_data(self, data):
        if not self.hidden and data.strip():
            self.prose |= not self.heading
            self.text.append(data.strip())
            if self.anchor:
                self.anchor[1].append(data.strip())


def fetch(url):
    request = Request(_url(url), headers={"Accept": "text/html,text/plain", "User-Agent": "SAPBusinessAgents/docs"})
    with build_opener(ProxyHandler({}), _Redirect()).open(request, timeout=5) as response:
        if response.headers.get_content_type() not in {"text/html", "text/plain", "application/xhtml+xml"}:
            raise ValueError("official_document_not_text")
        content = response.read(LIMIT + 1)
        if len(content) > LIMIT:
            raise ValueError("official_document_too_large")
        return _url(response.geturl()), content.decode(response.headers.get_content_charset() or "utf-8", "replace")


class Documents:
    def __init__(self, reader=None):
        self.pages = dict(CATALOG)
        self.cache = {}
        self.reader = reader or fetch

    def public_search(self, query):
        self.pages.update({"public-"+k:v for k,v in PUBLIC.items()})
        return self._search(query, public=True)

    def search(self, query):
        return self._search(query, public=False)

    def _search(self, query, *, public):
        words = set(re.findall(r"[a-z0-9_-]+|[\u3400-\u9fff]+", str(query).casefold()))
        words.update(part[n:n+2] for part in list(words) if re.search(r"[\u3400-\u9fff]",part) for n in range(len(part)-1))
        def score(item):
            return sum(word in (item[0]+" "+item[1][0]+" "+item[1][1]).casefold() for word in words)
        # Only the body cache is shared. Include discovered links by their own origin.
        entries = (item for item in self.pages.items()
                   if (urlsplit(item[1][1]).hostname in PUBLIC_HOSTS) == public)
        ranked = sorted((i for i in entries if not words or score(i)), key=score, reverse=True)
        return [{"id":k,"title":value[0],"url":value[1]} for k,value in ranked]

    def read(self, key):
        import hashlib
        if key not in self.pages:
            raise ValueError("unknown_official_document")
        if key not in self.cache:
            try:
                url, html = self.reader(self.pages[key][1])
            except HTTPError as exc:
                code = "denied" if exc.code in (401,403,429) else "http_error"
                raise ValueError("official_document_"+code) from exc
            except OSError as exc:
                timed_out = isinstance(getattr(exc,"reason",exc),TimeoutError)
                raise ValueError("official_document_timeout" if timed_out else "official_document_connection_failed") from exc
            except (LookupError,UnicodeError) as exc:
                raise ValueError("official_document_not_text") from exc
            url = _url(url)
            page = _Text()
            page.feed(html)
            page.close()
            body = " ".join(page.text).strip()
            if not page.prose or not body or body.casefold() in {"sap help portal | sap online help","sap help portal",
                    "sap business accelerator hub", self.pages[key][0].casefold()}:
                raise ValueError("official_document_empty_body")
            links = {}
            for raw, title in page.links:
                try:
                    dest = _url(urljoin(url, raw))
                except ValueError:
                    continue
                if not raw or dest == url or dest in links or len(links) >= 60:
                    continue
                ref = "doc-" + hashlib.sha256(dest.encode()).hexdigest()[:16]
                links[dest] = ref
                self.pages[ref] = (title or urlsplit(dest).path, dest)
            self.cache[key] = (url, "\n".join(page.text), list(links.values()))
        return self.cache[key]
