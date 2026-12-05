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

2026-12-05 第二輪加固（限速 / 併發 / 冷卻 / session 生命週期）
-------------------------------------------------------------
點解要改：
    第一輪改完之後，scraper 係「每個 symbol 一次 request、冇間隔、冇鎖」。
    - 10 個 worker 同時跑，每個都即刻打 newsfilter.io，容易撞 429。
    - 冇 thread lock 嘅話，同一個 `requests.Session` 會被多個 thread 同時使用，
      cookie jar 會有 race condition。
    - 401/403 只會 trigger 重新登入，但係冇「唔好再打」嘅冷卻，
      遇到真係被 ban 嘅情況會不停重試。
    - session 冇明確過期時間，cookie 靜靜哋失效之後要等下一次 401 先發現。

改成咩（全部係行為層面，唔影響 RSC 解析邏輯）：
    - `NEWSFILTER_MIN_INTERVAL`（預設 1.5 秒）：兩次對外 request 之間最少間隔。
    - module level `_GLOBAL_REQUEST_LOCK`：所有 instance 共用同一把鎖，
      保證同一時間只有一條對外 request，session 唔會被並行使用。
    - `NEWSFILTER_SESSION_MAX_AGE`（預設 1800 秒）：session 超過呢個時間就主動重登。
    - `NEWSFILTER_403_COOLDOWN`（預設 300 秒）：search 頁回 403 之後冷卻 5 分鐘。
    - `NEWSFILTER_429_COOLDOWN`（預設 900 秒）：search 頁回 429 之後冷卻 15 分鐘。
    - `NEWSFILTER_LOGIN_COOLDOWN`（預設 300 秒）：登入失敗冷卻 5 分鐘。
    - 冷卻狀態會寫入 SQLite `system_status`，所以 container 重啟唔會即刻失效重試。

日後回遷方法：如果官方提供官方 API + 合理 rate limit，
可以喺呢個檔案保留舊流程做 fallback。
"""

import json
import os
import re
import time
import threading
from datetime import datetime, timedelta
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

# 2026-12-05 第二輪：所有 NewsFilterScraper instance 共用同一把鎖，
# 保證同一時間只有一條對外 request（避免並行使用同一個 session）。
_GLOBAL_REQUEST_LOCK = threading.Lock()

# 2026-12-05 第二輪：預設值（可以用環境變數覆蓋）
DEFAULT_MIN_INTERVAL = float(os.getenv("NEWSFILTER_MIN_INTERVAL", "1.5"))
DEFAULT_SESSION_MAX_AGE = int(os.getenv("NEWSFILTER_SESSION_MAX_AGE", "1800"))
DEFAULT_403_COOLDOWN = int(os.getenv("NEWSFILTER_403_COOLDOWN", "300"))
DEFAULT_429_COOLDOWN = int(os.getenv("NEWSFILTER_429_COOLDOWN", "900"))
DEFAULT_LOGIN_COOLDOWN = int(os.getenv("NEWSFILTER_LOGIN_COOLDOWN", "300"))

# system_status 內用嚟記錄冷卻狀態嘅 key
STATUS_COOLDOWN_UNTIL = "scrape_cooldown_until"
STATUS_COOLDOWN_REASON = "scrape_cooldown_reason"
STATUS_SESSION_AT = "scrape_session_at"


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

        # ---- 2026-12-05 第二輪：限速 / 冷卻 / session 生命週期 ----
        self.min_interval = float(
            os.getenv("NEWSFILTER_MIN_INTERVAL", str(DEFAULT_MIN_INTERVAL))
        )
        self.session_max_age = int(
            os.getenv("NEWSFILTER_SESSION_MAX_AGE", str(DEFAULT_SESSION_MAX_AGE))
        )
        self.cooldown_403 = int(
            os.getenv("NEWSFILTER_403_COOLDOWN", str(DEFAULT_403_COOLDOWN))
        )
        self.cooldown_429 = int(
            os.getenv("NEWSFILTER_429_COOLDOWN", str(DEFAULT_429_COOLDOWN))
        )
        self.cooldown_login = int(
            os.getenv("NEWSFILTER_LOGIN_COOLDOWN", str(DEFAULT_LOGIN_COOLDOWN))
        )

        self.session: Optional[requests.Session] = None
        self.logged_in = False
        self.last_error = ""
        # 2026-12-05 第二輪：錯誤分類，方便上層分辨「冷卻」同「登入失敗」
        self.last_error_kind = ""
        self._session_created_at: Optional[float] = None
        self._last_request_at: float = 0.0
        self._cooldown_until: float = 0.0
        self._cooldown_reason = ""
        # 可選：注入 SQLiteCacheManager，令冷卻狀態可以跨 container 重啟保留
        self.cache_manager = None

        if not self.username or not self.password:
            raise ValueError("Missing NewsFilter credentials in environment variables")

    # ---------------- 狀態持久化（system_status） ----------------

    def _status_get(self, key: str) -> Optional[str]:
        if self.cache_manager is None:
            return None
        try:
            return self.cache_manager.get_system_status(key)
        except Exception:
            return None

    def _status_set(self, key: str, value: str) -> None:
        if self.cache_manager is None:
            return
        try:
            self.cache_manager.set_system_status(key, value)
        except Exception:
            pass

    def load_persisted_cooldown(self) -> None:
        """由 SQLite 讀返上次殘留嘅冷卻狀態（container 重啟後唔會即刻重試）"""
        raw = self._status_get(STATUS_COOLDOWN_UNTIL)
        if not raw:
            return
        try:
            until = datetime.fromisoformat(raw)
        except ValueError:
            return
        remaining = (until - datetime.now()).total_seconds()
        if remaining > 0:
            self._cooldown_until = time.monotonic() + remaining
            self._cooldown_reason = (
                self._status_get(STATUS_COOLDOWN_REASON) or "unknown"
            )
            print(
                f"⛔ NewsFilter scrape cooldown active "
                f"(remaining {int(remaining)}s, reason={self._cooldown_reason})"
            )
        else:
            self._status_set(STATUS_COOLDOWN_UNTIL, "")
            self._status_set(STATUS_COOLDOWN_REASON, "")

    def _persist_cooldown(self) -> None:
        remaining = max(0.0, self._cooldown_until - time.monotonic())
        until = datetime.now() + timedelta(seconds=remaining)
        self._status_set(STATUS_COOLDOWN_UNTIL, until.isoformat())
        self._status_set(STATUS_COOLDOWN_REASON, self._cooldown_reason)

    # ---------------- 冷卻機制 ----------------

    def _cooldown_remaining(self) -> int:
        return int(max(0.0, self._cooldown_until - time.monotonic()))

    def _set_cooldown(self, seconds: int, reason: str) -> None:
        self._cooldown_until = time.monotonic() + max(0, seconds)
        self._cooldown_reason = reason
        self._persist_cooldown()
        print(f"⛔ NewsFilter scrape cooldown {seconds}s (reason={reason})")

    def _clear_cooldown(self) -> None:
        if self._cooldown_until:
            self._cooldown_until = 0.0
            self._cooldown_reason = ""
            self._status_set(STATUS_COOLDOWN_UNTIL, "")
            self._status_set(STATUS_COOLDOWN_REASON, "")

    def is_cooling_down(self) -> bool:
        return self._cooldown_remaining() > 0

    # ---------------- 限速 ----------------

    def _respect_min_interval(self) -> None:
        """
        保證兩次對外 request 之間最少相隔 min_interval 秒。
        呢個方法一定喺 _GLOBAL_REQUEST_LOCK 入面叫。
        """
        if self.min_interval <= 0:
            return
        now = time.monotonic()
        elapsed = now - self._last_request_at
        wait = self.min_interval - elapsed
        if wait > 0:
            print(f"⏳ Waiting {wait:.2f}s before next NewsFilter request")
            time.sleep(wait)
        self._last_request_at = time.monotonic()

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

        2026-12-05 第二輪：login 亦都會 respect min interval，
        而且登入失敗會觸發專屬冷卻，避免不停重試打同一個 auth endpoint。
        """
        if self.logged_in and self.session is not None:
            return True

        # 登入失敗冷卻
        if self._cooldown_remaining() > 0 and self._cooldown_reason == "login_failed":
            print(
                f"⚠️ Login cooldown active, skipping login "
                f"(remaining {self._cooldown_remaining()}s)"
            )
            return False

        sess = self._new_session()
        try:
            with _GLOBAL_REQUEST_LOCK:
                self._respect_min_interval()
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
            self.last_error_kind = "network"
            print(f"❌ NewsFilter web login request failed: {exc}")
            return False

        if resp.status_code == 200:
            self.session = sess
            self.logged_in = True
            self.last_error = ""
            self.last_error_kind = ""
            self._session_created_at = time.monotonic()
            self._status_set(STATUS_SESSION_AT, datetime.now().isoformat())
            self._clear_cooldown()
            print("✅ NewsFilter web login successful")
            return True

        self.last_error = f"login HTTP {resp.status_code}: {resp.text[:200]}"
        self.last_error_kind = "auth"
        print(
            f"❌ NewsFilter web login failed: HTTP {resp.status_code} "
            f"- {resp.text[:200]}"
        )
        # 2026-12-05 第二輪：登入失敗都唔即刻再試，設一個短冷卻
        self._set_cooldown(self.cooldown_login, "login_failed")
        return False

    def ensure_session(self) -> requests.Session:
        # 2026-12-05 第二輪：session 過期就主動重登，唔使等到 401
        if self.session is None or not self.logged_in or self._session_expired():
            if self.session is not None and self._session_expired():
                print("⏰ NewsFilter web session expired, re-login")
                self.logout()
            self.login()
        if self.session is None:
            # 登入失敗都照爬：search 頁對未登入訪客一樣會回文章，
            # 咁樣至少唔會因為 session 問題完全停擺。
            self.session = self._new_session()
        return self.session

    def logout(self) -> None:
        if self.session is not None:
            try:
                with _GLOBAL_REQUEST_LOCK:
                    self.session.post(
                        self.base_url + "/api/auth/logout", timeout=self.timeout
                    )
            except requests.RequestException:
                pass
        self.session = None
        self.logged_in = False
        self._session_created_at = None

    def _session_expired(self) -> bool:
        """2026-12-05 第二輪：session 生存時間上限"""
        if self._session_created_at is None:
            return True
        return (time.monotonic() - self._session_created_at) > self.session_max_age

    # ---------------- 爬取 ----------------

    def scrape_symbol(self, symbol: str, limit: int = 50) -> List[Dict[str, Any]]:
        """
        爬 search 頁攞某個 symbol 嘅新聞。

        成功回傳文章 list（舊 API 格式）；失敗回傳 []。
        """
        symbol = symbol.upper()

        # 2026-12-05 第二輪：冷卻期間唔好再打
        if self.is_cooling_down():
            self.last_error = (
                f"cooldown active ({self._cooldown_reason}), "
                f"remaining {self._cooldown_remaining()}s"
            )
            self.last_error_kind = "cooldown"
            print(
                f"⛔ Skip scraping {symbol}: cooldown active "
                f"({self._cooldown_reason}, remaining {self._cooldown_remaining()}s)"
            )
            return []

        sess = self.ensure_session()

        query = f'symbols:"{symbol}"'
        url = (
            f"{self.base_url}{self.search_path}"
            f"?query={requests.utils.quote(query, safe='')}"
        )

        html = ""
        for attempt in range(1, self.max_retries + 2):
            try:
                with _GLOBAL_REQUEST_LOCK:
                    self._respect_min_interval()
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
                self.last_error_kind = "network"
                print(f"❌ NewsFilter scrape request failed ({attempt}): {exc}")
                time.sleep(1.5 * attempt)
                continue

            if resp.status_code == 200:
                html = resp.text
                self._clear_cooldown()
                break

            self.last_error = f"scrape HTTP {resp.status_code}"
            print(f"❌ NewsFilter scrape HTTP {resp.status_code} (attempt {attempt})")

            # 2026-12-05 第二輪：429 / 403 專屬冷卻，唔好再重試
            if resp.status_code == 429:
                self.last_error_kind = "rate_limited"
                self._set_cooldown(self.cooldown_429, "http_429")
                break

            if resp.status_code == 403:
                self.last_error_kind = "forbidden"
                self._set_cooldown(self.cooldown_403, "http_403")
                break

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
            self.last_error_kind = "parse"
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
        self.last_error_kind = ""
        print(f"✅ Scraped {len(matched)} articles for {symbol} from newsfilter.io")

        cap = limit if limit and limit > 0 else self.page_limit
        if cap and len(matched) > cap:
            matched = matched[:cap]
        return matched

    def get_status(self) -> Dict[str, Any]:
        return {
            "logged_in": self.logged_in,
            "last_error": self.last_error,
            "last_error_kind": self.last_error_kind,
            "mode": "web_scraper",
            "min_interval": self.min_interval,
            "session_max_age": self.session_max_age,
            "cooldown_403": self.cooldown_403,
            "cooldown_429": self.cooldown_429,
            "cooldown_remaining": self._cooldown_remaining(),
            "cooldown_reason": self._cooldown_reason,
        }
