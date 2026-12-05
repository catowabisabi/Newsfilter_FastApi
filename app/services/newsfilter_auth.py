"""
NewsFilter 認證 / 取數管理器

2026-12-05 改動說明（重要，勿刪）
=================================
本檔案原本係用「Auth0 登入 → caching-key → JWT → API」流程去 NewsFilter
攞新聞。2026-12-05 實測發現上游已經唔再接受舊 credential，所以改成
**直接爬 newsfilter.io 網頁**（即帳戶登入 + 抓 search 頁 HTML），
完全唔使用 API key / caching-key / JWT。

新流程（現行生效）
------------------
1. POST https://newsfilter.io/api/auth/login   body {"email","password"} → session cookie
2. GET  https://newsfilter.io/search?query=symbols:"<SYM>"  → 網頁 HTML
3. 由 Next.js RSC flight payload 內嵌嘅 articles 陣列抽出新聞
   實作見 app/services/newsfilter_scraper.py

舊流程點解失效
--------------
* 舊流程第 3 步 POST https://api.newsfilter.io/public/actions
  body {"type":"getTokens"} → HTTP 403 {"error":"invalid API key"}。
* 上游唔再接受寫死喺 code 嘅 caching-key 做認證，所以就算 Auth0
  step1 / step2 成功，都攞唔到 accessToken（2026-12-05 實測確認）。
* 失效點係「API credential」，唔係帳戶本身：
  - 舊 Auth0（login.newsfilter.io/co/authenticate）用舊密碼仍然登入到；
  - 但現行 web auth（newsfilter.io/api/auth/login）用舊密碼會回
    HTTP 401 "Email and password do not match"，要用新密碼。
  兩套 auth 係分開嘅 credential state，唔可以當成一回事。

日後回遷方法
------------
如果 NewsFilter 官方重新接受 caching-key，或者 getTokens 回復 200：
  1. 解除下面「2026-12-05 停用區塊」嘅註解（去掉行首 #）；
  2. 喺 app/services/news_service.py 將 _fetch_from_api() 換返舊版本
     （舊版本同樣以註解保留喺該檔案內，標題含 "2026-12-05 停用"）；
  3. 詳細 3-step 參數已經寫喺停用區塊嘅註解入面，直接對住改就得。
"""

import requests
import json
import time
from datetime import datetime, timedelta
from typing import Dict, Any, List, Optional
import os
from dotenv import load_dotenv
from app.database.sqlite_cache import SQLiteCacheManager
from app.services.newsfilter_scraper import NewsFilterScraper

# 加載環境變量
load_dotenv()

# =============================================================================
# 2026-12-05 —— 停用區塊：舊版 Auth0 + caching-key + JWT 取數流程
# -----------------------------------------------------------------------------
# ⚠️ 下面係原文，完整保留，一行都冇刪，只係加咗 # 註解。
#
# 點解要停用：
#   * Step 3  POST https://api.newsfilter.io/public/actions
#             body {"type":"getTokens"} → HTTP 403 {"error":"invalid API key"}
#   * 上游已經唔再接受寫死喺 code 嘅 caching-key，所以 Auth0 登入成功
#     都攞唔到 accessToken（2026-12-05 實測：step1/step2 成功、step3 403）。
#
# 改咗做咩：
#   * 改成登入 https://newsfilter.io/api/auth/login 攞 session cookie，
#     再爬 https://newsfilter.io/search?query=symbols:"<SYM>" 網頁 HTML。
#   * 詳情見 app/services/newsfilter_scraper.py 同 news_service.py。
#
# 日後回遷方法（舊 3-step 參數，方便直接對住改）：
#   Step 1  POST https://login.newsfilter.io/co/authenticate
#           header  auth0-client: <base64 client 描述>
#           payload {client_id, username, password,
#                    credential_type: "http://auth0.com/oauth/grant-type/password-realm",
#                    realm: "Username-Password-Authentication"}
#           → 200 {"login_ticket": "...", "co_verifier": "..."}
#   Step 2  GET  https://login.newsfilter.io/authorize
#           ?client_id=..&response_type=code
#           &redirect_uri=https://newsfilter.io/callback
#           &scope=openid profile email&audience=NewsFilter.io
#           &login_ticket=..&co_verifier=..
#           &realm=Username-Password-Authentication&auth0Client=<base64>
#           → 302 Location 含 ?code=...
#   Step 3  POST https://api.newsfilter.io/public/actions
#           header  caching-key: <caching-key>
#           body {isPublic:true, type:"getTokens", code:"..",
#                 redirectUri:"https://newsfilter.io/callback"}
#           → 200 {"accessToken":"..","expiresIn":86400}
#   Step 4  POST https://api.newsfilter.io/actions
#           header Authorization: Bearer <accessToken>  +  caching-key: <caching-key>
#           body {type:"filterArticles", isPublic:false,
#                 queryString:"title:\"XXX\" OR description:\"XXX\" OR symbols:\"XXX\"",
#                 from:0, size:50}
#           → 200 {"articles":[...]}
#
# 備註：Step 1 / Step 2 嘅 Auth0 登入用「舊密碼」仲係 work 嘅；
#       但現行 web auth（newsfilter.io/api/auth/login）要用「新密碼」。
#       兩套 credential 分開，唔好溝埋一齊。
# =============================================================================
# class NewsFilterAuth:
#     """NewsFilter JWT认证管理器"""
#
#     def __init__(self):
#         self.auth_url = os.getenv("NEWSFILTER_AUTH_URL", "https://login.newsfilter.io/co/authenticate")
#         self.token_url = os.getenv("NEWSFILTER_TOKEN_URL", "https://api.newsfilter.io/public/actions")
#
#         self.username = os.getenv("NEWSFILTER_USERNAME")
#         self.password = os.getenv("NEWSFILTER_PASSWORD")
#         self.client_id = os.getenv("NEWSFILTER_CLIENT_ID")
#
#         if not all([self.username, self.password, self.client_id]):
#             raise ValueError("Missing NewsFilter credentials in environment variables")
#
#         self.cache_manager = SQLiteCacheManager()
#
#         # 系统状态
#         self.is_login_failed = False
#         self.last_failure_time = None
#         self.failure_sleep_duration = 30 * 60  # 30分钟
#
#         print("🔐 NewsFilter Auth Manager initialized")
#
#     def _check_login_failure_status(self) -> bool:
#         """检查是否处于登录失败睡眠期"""
#         failure_status = self.cache_manager.get_system_status("login_failure")
#
#         if failure_status:
#             failure_time = datetime.fromisoformat(failure_status)
#             if datetime.now() - failure_time < timedelta(seconds=self.failure_sleep_duration):
#                 self.is_login_failed = True
#                 self.last_failure_time = failure_time
#                 return True
#
#         self.is_login_failed = False
#         return False
#
#     def _set_login_failure(self):
#         """设置登录失败状态"""
#         self.is_login_failed = True
#         self.last_failure_time = datetime.now()
#         self.cache_manager.set_system_status("login_failure", self.last_failure_time.isoformat())
#         print("❌ Login failed, entering 30-minute sleep mode")
#
#     def _clear_login_failure(self):
#         """清除登录失败状态"""
#         self.is_login_failed = False
#         self.last_failure_time = None
#         self.cache_manager.set_system_status("login_failure", "")
#         print("✅ Login failure status cleared")
#
#     def get_remaining_sleep_time(self) -> int:
#         """获取剩余睡眠时间（秒）"""
#         if not self.is_login_failed or not self.last_failure_time:
#             return 0
#
#         elapsed = datetime.now() - self.last_failure_time
#         remaining = self.failure_sleep_duration - elapsed.total_seconds()
#
#         return max(0, int(remaining))
#
#     def is_token_valid(self) -> bool:
#         """检查当前token是否有效"""
#         # 不再检查登录失败状态，只要token有效就使用
#         # if self._check_login_failure_status():
#         #     return False
#
#         token_info = self.cache_manager.get_jwt_token()
#         if not token_info:
#             return False
#
#         try:
#             expires_at = datetime.fromisoformat(token_info["expires_at"])
#             # 提前1分钟过期，避免频繁重新登录
#             return datetime.now() < expires_at - timedelta(minutes=1)
#         except:
#             return False
#
#     def get_valid_token(self) -> Optional[str]:
#         """获取有效的access token"""
#         # 首先检查现有token是否有效
#         if self.is_token_valid():
#             token_info = self.cache_manager.get_jwt_token()
#             return token_info["access_token"] if token_info else None
#
#         # Token 無效或過期，先確認是否在冷卻期
#         if self._check_login_failure_status():
#             # 在冷卻期內：嘗試用舊 token 作最後手段，否則返回 None
#             token_info = self.cache_manager.get_jwt_token()
#             if token_info:
#                 print("⚠️ In failure cooldown, attempting with cached (possibly expired) token as last resort")
#                 return token_info["access_token"]
#             return None
#
#         # 不在冷卻期，嘗試重新登錄
#         print("🔄 Token expired or missing, attempting re-login...")
#         return self._login_and_get_token()
#
#     def _login_and_get_token(self) -> Optional[str]:
#         """执行登录并获取token"""
#         print("🔑 Attempting NewsFilter login...")
#
#         try:
#             # 使用 Session 讓 step1 的 cookies (auth0, did 等) 自動帶入 step2
#             session = requests.Session()
#             session.headers.update({
#                 "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/145.0.0.0 Safari/537.36",
#                 "Origin": "https://newsfilter.io",
#                 "Referer": "https://newsfilter.io/",
#             })
#
#             # 第一步：用户认证
#             auth_result = self._authenticate_user(session)
#             if not auth_result["success"]:
#                 self._set_login_failure()
#                 return None
#
#             # 第二步：获取token (如果需要额外步骤)
#             token = self._get_token_from_auth(auth_result, session)
#             if token:
#                 self._clear_login_failure()
#                 return token
#             else:
#                 self._set_login_failure()
#                 return None
#
#         except Exception as e:
#             print(f"❌ Login error: {e}")
#             self._set_login_failure()
#             return None
#
#     def _authenticate_user(self, session: requests.Session) -> Dict[str, Any]:
#         """用户认证第一步"""
#         headers = {
#             "Accept": "*/*",
#             "Accept-Language": "zh-HK,zh;q=0.9,en-US;q=0.8,en;q=0.7",
#             "Content-Type": "application/json",
#             "auth0-client": "eyJuYW1lIjoiYXV0aDAuanMiLCJ2ZXJzaW9uIjoiOS4xMi4xIn0="
#         }
#
#         payload = {
#             "client_id": self.client_id,
#             "username": self.username,
#             "password": self.password,
#             "credential_type": "http://auth0.com/oauth/grant-type/password-realm",
#             "realm": "Username-Password-Authentication"
#         }
#
#         response = session.post(self.auth_url, headers=headers, json=payload, timeout=30)
#
#         if response.status_code == 200:
#             data = response.json()
#             print("✅ User authentication successful")
#             return {
#                 "success": True,
#                 "data": data
#             }
#         else:
#             print(f"❌ Authentication failed: {response.status_code} - {response.text}")
#             return {
#                 "success": False,
#                 "error": response.text
#             }
#
#     def _get_token_from_auth(self, auth_result: Dict[str, Any], session: requests.Session) -> Optional[str]:
#         """从认证结果获取token"""
#         auth_data = auth_result["data"]
#
#         # 检查是否直接包含access_token
#         if "access_token" in auth_data:
#             access_token = auth_data["access_token"]
#             refresh_token = auth_data.get("refresh_token")
#             expires_in = auth_data.get("expires_in", 86400)
#
#             self.cache_manager.save_jwt_token(access_token, refresh_token, expires_in)
#             print("🔑 JWT token obtained and saved")
#             return access_token
#
#         # 如果需要通过public API获取token
#         elif "login_ticket" in auth_data:
#             return self._exchange_ticket_for_token(auth_data, session)
#
#         print("❌ No token or ticket found in auth response")
#         return None
#
#     def _exchange_ticket_for_token(self, auth_data: Dict[str, Any], session: requests.Session) -> Optional[str]:
#         """
#         3-step Auth0 cross-origin flow:
#         Step 2: GET /authorize with login_ticket → redirect with ?code=...
#         Step 3: POST /public/actions {type: "getTokens", code} → accessToken
#         """
#         from urllib.parse import urlparse, parse_qs
#
#         login_ticket = auth_data.get("login_ticket", "")
#         co_verifier  = auth_data.get("co_verifier", "")
#
#         try:
#             # ── Step 2: /authorize → extract authorization code ──
#             authorize_url = (
#                 f"https://login.newsfilter.io/authorize"
#                 f"?client_id={self.client_id}"
#                 f"&response_type=code"
#                 f"&redirect_uri=https://newsfilter.io/callback"
#                 f"&scope=openid profile email"
#                 f"&audience=NewsFilter.io"
#                 f"&login_ticket={login_ticket}"
#                 f"&co_verifier={co_verifier}"
#                 f"&realm=Username-Password-Authentication"
#                 f"&auth0Client=eyJuYW1lIjoiYXV0aDAuanMiLCJ2ZXJzaW9uIjoiOS4xMi4xIn0="
#             )
#
#             r_auth = session.get(authorize_url, allow_redirects=False, timeout=30)
#             location = r_auth.headers.get("Location", "")
#
#             parsed = urlparse(location)
#             qs = parse_qs(parsed.query)
#             auth_code = qs.get("code", [None])[0]
#
#             if not auth_code:
#                 print(f"❌ /authorize did not return code. Status: {r_auth.status_code}, Location: {location[:200]}")
#                 return None
#
#             print(f"✅ Got authorization code ({len(auth_code)} chars)")
#
#             # ── Step 3: getTokens with authorization code ──
#             r_tok = session.post(
#                 self.token_url,
#                 headers={
#                     "Accept": "application/json, text/plain, */*",
#                     "Content-Type": "application/json;charset=UTF-8",
#                     "caching-key": "sfksmdmdg0aadsf224533130",
#                 },
#                 json={
#                     "isPublic": True,
#                     "type": "getTokens",
#                     "code": auth_code,
#                     "redirectUri": "https://newsfilter.io/callback",
#                 },
#                 timeout=30,
#             )
#
#             if r_tok.status_code != 200:
#                 print(f"❌ getTokens failed: HTTP {r_tok.status_code} - {r_tok.text[:200]}")
#                 return None
#
#             token_data = r_tok.json()
#
#             if not isinstance(token_data, dict) or "accessToken" not in token_data:
#                 print(f"❌ getTokens returned unexpected data: {str(token_data)[:200]}")
#                 return None
#
#             access_token = token_data["accessToken"]
#             expires_in = token_data.get("expiresIn", 86400)
#
#             self.cache_manager.save_jwt_token(access_token, None, expires_in)
#             print(f"🔑 JWT token obtained and saved (expires in {expires_in}s)")
#             return access_token
#
#         except Exception as e:
#             print(f"❌ Token exchange error: {e}")
#             import traceback
#             traceback.print_exc()
#             return None
#
#     def force_refresh_token(self) -> bool:
#         """强制刷新token"""
#         print("🔄 Forcing token refresh...")
#
#         # 清除现有token
#         self.cache_manager.set_system_status("force_refresh", "true")
#
#         # 尝试获取新token
#         new_token = self._login_and_get_token()
#
#         if new_token:
#             print("✅ Token refresh successful")
#             return True
#         else:
#             print("❌ Token refresh failed")
#             return False
#
#     def get_auth_headers(self) -> Optional[Dict[str, str]]:
#         """获取包含认证信息的headers"""
#         token = self.get_valid_token()
#
#         if not token:
#             return None
#
#         return {
#             "Authorization": f"Bearer {token}",
#             "Content-Type": "application/json;charset=UTF-8",
#             "Accept": "application/json, text/plain, */*",
#             "Origin": "https://newsfilter.io",
#             "Referer": "https://newsfilter.io/",
#             "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
#             "caching-key": "sfksmdmdg0aadsf224533130"
#         }
#
#     def get_status(self) -> Dict[str, Any]:
#         """获取认证状态"""
#         return {
#             "is_login_failed": self.is_login_failed,
#             "remaining_sleep_time": self.get_remaining_sleep_time(),
#             "has_valid_token": self.is_token_valid(),
#             "last_failure_time": self.last_failure_time.isoformat() if self.last_failure_time else None
#         }


# =============================================================================
# 2026-12-05 —— 新流程：web session 爬蟲取數（現行生效）
# =============================================================================
class NewsFilterAuth:
    """
    NewsFilter 認證 / 取數管理器（2026-12-05 web scraper 版本）

    舊版（Auth0 + caching-key + JWT）已經停用，原始碼保留喺本檔案上面
    嘅「2026-12-05 停用區塊」入面。
    """

    def __init__(self):
        # 舊流程 URL：保留參考，2026-12-05 起唔再使用
        self.auth_url = os.getenv(
            "NEWSFILTER_AUTH_URL", "https://login.newsfilter.io/co/authenticate"
        )
        self.token_url = os.getenv(
            "NEWSFILTER_TOKEN_URL", "https://api.newsfilter.io/public/actions"
        )

        self.username = os.getenv("NEWSFILTER_USERNAME")
        self.password = os.getenv("NEWSFILTER_PASSWORD")
        # client_id 只係舊 Auth0 流程需要；新流程唔需要，保留只為向前兼容
        self.client_id = os.getenv("NEWSFILTER_CLIENT_ID")

        if not all([self.username, self.password]):
            raise ValueError("Missing NewsFilter credentials in environment variables")

        self.cache_manager = SQLiteCacheManager()

        # 系統狀態
        self.is_login_failed = False
        self.last_failure_time = None
        self.failure_sleep_duration = 30 * 60  # 30分鐘

        # 2026-12-05：網頁爬蟲（登入 + 抓 search 頁）
        self.scraper = NewsFilterScraper()
        # 2026-12-05 第二輪：將 SQLiteCacheManager 注入 scraper，
        # 令 403/429 冷卻狀態可以寫入 system_status，跨 container 重啟保留。
        self.scraper.cache_manager = self.cache_manager
        # 2026-12-05 第二輪：讀返上次殘留嘅冷卻狀態
        self.scraper.load_persisted_cooldown()

        print("🔐 NewsFilter Auth Manager initialized (2026-12-05 web-scraper mode)")

    # ------------------------------------------------------------------
    # 登入失敗冷卻機制（沿用舊版邏輯，行為一致）
    # ------------------------------------------------------------------

    def _check_login_failure_status(self) -> bool:
        """檢查是否處於登入失敗睡眠期"""
        failure_status = self.cache_manager.get_system_status("login_failure")

        if failure_status:
            failure_time = datetime.fromisoformat(failure_status)
            if datetime.now() - failure_time < timedelta(seconds=self.failure_sleep_duration):
                self.is_login_failed = True
                self.last_failure_time = failure_time
                return True

        self.is_login_failed = False
        return False

    def _set_login_failure(self):
        """設置登入失敗狀態"""
        self.is_login_failed = True
        self.last_failure_time = datetime.now()
        self.cache_manager.set_system_status(
            "login_failure", self.last_failure_time.isoformat()
        )
        print("❌ Login failed, entering 30-minute sleep mode")

    def _clear_login_failure(self):
        """清除登入失敗狀態"""
        self.is_login_failed = False
        self.last_failure_time = None
        self.cache_manager.set_system_status("login_failure", "")
        print("✅ Login failure status cleared")

    def get_remaining_sleep_time(self) -> int:
        """獲取剩余睡眠時間（秒）"""
        if not self.is_login_failed or not self.last_failure_time:
            return 0

        elapsed = datetime.now() - self.last_failure_time
        remaining = self.failure_sleep_duration - elapsed.total_seconds()

        return max(0, int(remaining))

    # ------------------------------------------------------------------
    # 2026-12-05 新流程：爬蟲取數
    # ------------------------------------------------------------------

    def scrape_articles(self, symbol: str, limit: int = 50) -> List[Dict[str, Any]]:
        """
        用 web session 爬 newsfilter.io 攞某個 symbol 嘅新聞。

        回傳格式同舊 API 一樣（title / description / url / publishedAt /
        source / symbols），所以下游翻譯、寫 cache、寫 MongoDB 唔使改。
        失敗回傳 []。

        2026-12-05 第二輪：區分「冷卻」同「登入失敗」。
            - 冷卻（403 / 429 / rate limit）唔應該觸發 30 分鐘登入冷卻，
              因為帳戶密碼係啱嘅，只係上游叫我哋慢啲。
            - 只有真正嘅登入／認證失敗先走 30 分鐘冷卻。
        """
        if self._check_login_failure_status():
            print(
                f"⚠️ In failure cooldown, skipping {symbol} "
                f"(remaining {self.get_remaining_sleep_time()}s)"
            )
            return []

        try:
            articles = self.scraper.scrape_symbol(symbol, limit)
        except Exception as exc:
            print(f"❌ NewsFilter scrape exception: {exc}")
            self._set_login_failure()
            return []

        if self.scraper.last_error:
            # 2026-12-05 第二輪：先睇錯誤分類
            kind = getattr(self.scraper, "last_error_kind", "")
            if kind in ("cooldown", "rate_limited", "forbidden"):
                # 冷卻狀態：scraper 自己已經記低，唔好觸發 30 分鐘登入冷卻
                print(
                    f"⛔ NewsFilter scrape skipped for {symbol} "
                    f"(kind={kind}): {self.scraper.last_error}"
                )
                return []
            # 有明確錯誤（登入失敗 / HTTP 錯誤 / 解析失敗）
            self._set_login_failure()
            return []

        # 成功（就算 0 篇都當成功，唔好誤觸冷卻）
        self._clear_login_failure()
        return articles

    def reset_session(self):
        """清走 web session，下次請求會重新登入"""
        self.scraper.logout()

    def _login_and_get_token(self) -> Optional[str]:
        """
        2026-12-05：舊版呢個 method 係攞 JWT access token。
        新流程唔再用 token，改為重新登入 web session。
        保留 method 名係為咗兼容舊 caller。
        """
        print("🔄 Re-establishing NewsFilter web session...")
        self.reset_session()
        if self.scraper.login():
            return "web-session"
        return None

    def get_valid_token(self) -> Optional[str]:
        """
        2026-12-05：舊版呢個 method 回 JWT token。
        新流程改用 session cookie，回一個 session 佔位值。
        """
        if not self.scraper.logged_in:
            self.scraper.login()
        return "web-session" if self.scraper.logged_in else None

    def get_auth_headers(self) -> Optional[Dict[str, str]]:
        """
        2026-12-05：舊版呢個 method 砌 Authorization: Bearer + caching-key。
        舊流程已經停用，呢個 method 唔再砌舊 headers。
        新 code 應該用 scrape_articles()，唔好用呢度。
        """
        print(
            "⚠️ get_auth_headers() is deprecated (2026-12-05): "
            "舊 caching-key / JWT 流程已停用，請改用 scrape_articles()"
        )
        return None

    def get_status(self) -> Dict[str, Any]:
        """獲取認證狀態"""
        scraper_status = self.scraper.get_status()
        return {
            "is_login_failed": self.is_login_failed,
            "remaining_sleep_time": self.get_remaining_sleep_time(),
            "has_valid_token": self.scraper.logged_in,
            "last_failure_time": (
                self.last_failure_time.isoformat() if self.last_failure_time else None
            ),
            "mode": "web_scraper",
            "scraper": scraper_status,
        }
