"""
NewsFilter 網頁爬蟲（不使用 API key / caching-key / JWT）

2026-12-05 新增
--------------
背景：NewsFilter 上游已經唔再接受舊嘅 `caching-key` / API key 認證
（`POST https://api.newsfilter.io/public/actions` type=`getTokens` 回 HTTP 403
`invalid API key`），所以舊嘅 API 取數流程已經行唔通。

改法：直接用帳戶 username / password 登入 https://newsfilter.io 攞 session cookie，
再爬 https://newsfilter.io/search?query=symbols:"<SYM>" 網頁 HTML，
由 Next.js RSC flight payload 內嵌嘅 articles 陣列抽出新聞。

回傳欄位同舊 API 完全相容：
    id, title, description, url, sourceUrl, publishedAt,
    source{id, name}, symbols[], industries[], sectors[]
所以 news_service.py 嘅 `_convert_to_legacy_format()` / `_process_articles()`
翻譯、寫 SQLite、寫 MongoDB 全部唔使改。

日後回遷方法：只要 NewsFilter 官方重新接受舊 caching-key，或者
`POST /public/actions` type=`getTokens` 回復正常，就可以喺
`app/services/newsfilter_auth.py` 嘅註解區塊（標題含 "2026-12-05"）
直接攞返原本嘅 Auth0 3-step 流程實作，唔使重新考古。
"""

import json
import os
import re
import time
from typing import Any, Dict, List, Optional

import requests
from dotenv import load_dotenv

load_dotenv()

# ---------------------------------------------------------------------------
# 常數
# ---------------------------------------------------------------------------
NEWSFILTER_BASE_URL = "https://newsfilter.io"
NEWSFILTER_LOGIN_PATH = "/api/auth/login"
NEWSFILTER_SEARCH_PATH = "/search"

BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/145.0.0.0 Safari/537.36"
)


def decode_rsc_payload(raw: str) -> str:
    """
    把 Next.js flight payload 入面嘅 escaped 字串解返做正常 JSON 文字。

    RSC payload 形如  [{\\"id\\":\\"abc\\",...}]  （即每個 " 都被 \\" 包住）
    """
    out: List[str] = []
    i = 0
    n = len(raw)
    simple = {
        '"': '"', '\\': '\\', '/': '/',
        'n': '\n', 't': '\t', 'r': '\r', 'b': '\b', 'f': '\f',
    }
    while i < n:
        ch = raw[i]
        if ch == '\\' and i + 1 < n:
            nxt = raw[i + 1]
            if nxt in simple:
                out.append(simple[nxt])
                i += 2
                continue
            if nxt == 'u' and i + 6 <= n:
                try:
                    out.append(chr(int(raw[i + 2:i + 6], 16)))
                    i += 6
                    continue
                except ValueError:
                    pass
            out.append(nxt)
            i += 2
            continue
        out.append(ch)
        i += 1
    return ''.join(out)


def extract_articles_array(html: str) -> Optional[List[Dict[str, Any]]]:
    """
    由網頁 HTML 抽出內嵌嘅 articles 陣列。

    做法：搵 `\"articles\":[` marker → 用括號配對搵出陣列結尾 → RSC decode → JSON parse。
    唔靠 CSS class 名，所以 NewsFilter 改 class 名都唔會斷。
    """
    marker = '\\"articles\\":['
    idx = html.find(marker)
    if idx < 0:
        return None

    start = html.find('[', idx)
    if start < 0:
        return None

    depth = 0
    end = -1
    for k in range(start, len(html)):
        if html[k] == '[':
            depth += 1
        elif html[k] == ']':
            depth -= 1
            if depth == 0:
                end = k
                break
    if end < 0:
        return None

    try:
        data = json.loads(decode_rsc_payload(html[start:end + 1]))
    except (ValueError, TypeError):
        return None

    if isinstance(data, list):
        return [a for a in data if isinstance(a, dict)]
    return None


class NewsFilterScraper:
    """
    用帳戶登入 newsfilter.io 之後，直接爬網頁攞新聞。

    2026-12-05：取代舊嘅 Auth0 + caching-key + JWT API 流程。
    """

    def __init__(self) -> None:
        self.username = os.getenv("NEWSFILTER_USERNAME")
        self.password = os.getenv("NEWSFILTER_PASSWORD")

        self.base_url = os.getenv(
            "NEWSFILTER_BASE_URL", NEWSFILTER_BASE_URL
        ).rstrip('/')
        self.login_path = os.getenv(
            "NEWSFILTER_LOGIN_PATH", NEWSFILTER_LOGIN_PATH
        )
        self.search_path = os.getenv(
            "NEWSFILTER_SEARCH_PATH", NEWSFILTER_SEARCH_PATH
        )

        self.timeout = int(os.getenv("NEWSFILTER_SCRAPE_TIMEOUT", "30"))
        self.max_retries = int(os.getenv("NEWSFILTER_SCRAPE_RETRIES", "2"))
        self.page_limit = int(os.getenv("NEWSFILTER_SCRAPE_PAGE_LIMIT", "50"))

        self.session: Optional[requests.Session] = None
        self.logged_in = False
        self.last_error = ""

        if not self.username or not self.password:
            raise ValueError("Missing NewsFilter credentials in environment variables")

    # ---------------- session 管理 ----------------

    def _new_session(self) -> requests.Session:
        sess = requests.Session()
        sess.headers.update({
            "User-Agent": BROWSER_UA,
            "Accept": "application/json, text/plain, */*",
            "Origin": self.base_url,
            "Referer": self.base_url + "/",
        })
        return sess

    def login(self) -> bool:
        """
        登入 newsfilter.io 攞 session cookie。

        2026-12-05：注意呢個係「現行 web auth」，同舊嘅
        `login.newsfilter.io/co/authenticate`（Auth0）係兩套唔同嘅 credential state。
        舊密碼對呢個 endpoint 會回 HTTP 401 `Email and password do not match`。
        """
        if self.logged_in and self.session is not None:
            return True

        sess = self._new_session()
        try:
            resp = sess.post(
                self.base_url + self.login_path,
                json={
                    "email": self.username,
                    "password": self.password,
                },
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            self.last_error = f"login request failed: {exc}"
            print(f"❌ NewsFilter web login request failed: {exc}")
            return False

        if resp.status_code == 200:
            self.session = sess
            self.logged_in = True
            self.last_error = ""
            print("✅ NewsFilter web login successful")
            return True

        self.last_error = f"login HTTP {resp.status_code}: {resp.text[:200]}"
        print(
            f"❌ NewsFilter web login failed: HTTP {resp.status_code} "
            f"- {resp.text[:200]}"
        )
        return False

    def ensure_session(self) -> requests.Session:
        if self.session is None or not self.logged_in:
            self.login()
        if self.session is None:
            # 登入失敗都照爬：search 頁對未登入訪客一樣會回文章，
            # 咁樣至少唔會因為 session 問題完全停擺。
            self.session = self._new_session()
        return self.session

    def logout(self) -> None:
        if self.session is not None:
            try:
                self.session.post(
                    self.base_url + "/api/auth/logout", timeout=self.timeout
                )
            except requests.RequestException:
                pass
        self.session = None
        self.logged_in = False

    # ---------------- 爬取 ----------------

    def scrape_symbol(self, symbol: str, limit: int = 50) -> List[Dict[str, Any]]:
        """
        爬 search 頁攞某個 symbol 嘅新聞。

        成功回傳文章 list（舊 API 格式）；失敗回傳 []。
        """
        symbol = symbol.upper()
        sess = self.ensure_session()

        query = f'symbols:"{symbol}"'
        url = (
            f"{self.base_url}{self.search_path}"
            f"?query={requests.utils.quote(query, safe='')}"
        )

        html = ""
        for attempt in range(1, self.max_retries + 2):
            try:
                resp = sess.get(
                    url,
                    headers={
                        "Accept": "text/html,application/xhtml+xml,"
                                  "application/xml;q=0.9,*/*;q=0.8",
                        "User-Agent": BROWSER_UA,
                        "Referer": self.base_url + "/",
                    },
                    timeout=self.timeout,
                )
            except requests.RequestException as exc:
                self.last_error = f"scrape request failed: {exc}"
                print(f"❌ NewsFilter scrape request failed ({attempt}): {exc}")
                time.sleep(1.5 * attempt)
                continue

            if resp.status_code == 200:
                html = resp.text
                break

            self.last_error = f"scrape HTTP {resp.status_code}"
            print(f"❌ NewsFilter scrape HTTP {resp.status_code} (attempt {attempt})")

            if resp.status_code in (401, 403):
                # session 可能過期或者失效 → 重新登入再試
                self.logged_in = False
                self.login()

            time.sleep(1.5 * attempt)

        if not html:
            return []

        articles = extract_articles_array(html)
        if articles is None:
            self.last_error = "could not parse articles array from page"
            print("⚠️ Could not parse articles array from NewsFilter page")
            return []

        # 只保留真正掛住該 symbol 嘅文章（search 可能命中標題內容相關嘅文章）
        matched: List[Dict[str, Any]] = []
        for art in articles:
            symbols = art.get("symbols") or []
            if isinstance(symbols, list) and symbols and symbol not in symbols:
                continue
            matched.append(art)

        self.last_error = ""
        print(f"✅ Scraped {len(matched)} articles for {symbol} from newsfilter.io")

        cap = limit if limit and limit > 0 else self.page_limit
        if cap and len(matched) > cap:
            matched = matched[:cap]
        return matched

    def get_status(self) -> Dict[str, Any]:
        return {
            "logged_in": self.logged_in,
            "last_error": self.last_error,
            "mode": "web_scraper",
        }
