# Changelog

所有重要變更都會記錄喺呢個檔案。

格式參考 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，
版本號參考 [Semantic Versioning](https://semver.org/lang/zh-CN/)。

## [Unreleased]

## [2.0.1] - 2026-12-05

### 修正

- **NewsFilter**：修正 container shutdown／recreate 會清空全部有效 cache 嘅問題。
  `cleanup_old_cache()` 原本硬編碼 `DELETE ... WHERE created_at < -1 hour`，
  而 FastAPI lifespan shutdown hook 會無條件叫佢，
  實測 845 rows → 0。而家改用 `CACHE_RETENTION_HOURS`（預設 24 小時），
  shutdown 唔會再清走啱啱捉到嘅新聞。
- **NewsFilter**：`CACHE_HOURS` / `RETENTION_DAYS` 呢兩個 env 變數以前從來冇被
  程式讀取過，改咗都冇效果。而家 TTL 用 `CACHE_TTL_HOURS`、
  保留期用 `CACHE_RETENTION_HOURS`，舊名稱保留做 fallback。
- **NewsFilter**：加入最小 request 間隔 `NEWSFILTER_MIN_INTERVAL`（預設 1.5 秒），
  避免 10 個 worker 同時打 newsfilter.io 撞 429。
- **NewsFilter**：加入全域 `_GLOBAL_REQUEST_LOCK`，同一個 `requests.Session`
  唔會再被多個 thread 同時使用（cookie jar race condition）。
- **NewsFilter**：加入明確 session 過期時間 `NEWSFILTER_SESSION_MAX_AGE`
  （預設 1800 秒），過期就主動重新登入，唔使等下一次 401 先發現。
- **NewsFilter**：加入 403 專屬冷卻 `NEWSFILTER_403_COOLDOWN`（預設 300 秒）、
  429 專屬冷卻 `NEWSFILTER_429_COOLDOWN`（預設 900 秒）、
  登入失敗冷卻 `NEWSFILTER_LOGIN_COOLDOWN`（預設 300 秒）。
  冷卻狀態寫入 SQLite `system_status`，container 重啟唔會即刻失效重試。
- **NewsFilter**：區分「冷卻」同「登入失敗」。冷卻唔再誤觸 30 分鐘登入冷卻。
- **NewsFilter**：OpenAI 翻譯而家由 `NEWSFILTER_TRANSLATE_ENABLED` 明確控制，
  **預設關閉**。以前只要有 `OPENAI_API_KEY` 就自動開，會默默哋食 credits；
  而家關閉時全部回英文原文，response schema 完全不變。
- **NewsFilter**：OpenAI 回 429／quota 錯誤時自動關閉翻譯，避免每篇文章都再撞一次。
- **NewsFilter**：舊流程註解內嘅 `caching-key` literal 改為 `[REDACTED]`。

### 變更

- `NEWSFILTER_LEGACY_PASSWORD`（舊 Auth0 密碼）保留喺 `.env` 唔會被移除，
  但現行 scraper 唔會讀取，亦唔會寫入任何 log。

## [2.0.0] - 2026-12-05

### 變更

- **NewsFilter**：取數方式由「Auth0 → caching-key → JWT → API」改為
  「網頁登入 → 爬 search 頁 → 解析 Next.js RSC payload」。
  原因：上游唔再接受舊 `caching-key`，`POST /public/actions` type=`getTokens`
  回 HTTP 403 `invalid API key`。
- 舊流程原始碼保留為註解喺 `app/services/newsfilter_auth.py`，
  標題含 `2026-12-05`，方便日後回遷。

### 新增

- `app/services/newsfilter_scraper.py` — 網頁爬蟲（RSC 解析）。
- `CHANGELOG.md` — 本檔案。
