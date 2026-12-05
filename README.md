# NewsFilter Pro API

高速金融新聞 API - 使用 NewsFilter API + MongoDB + ChatGPT 翻譯

---

## 📋 項目概述

本項目提供高速的金融新聞 API 服務：

- **網頁爬蟲取數** - 2026-12-05 起改用 newsfilter.io 網頁登入 + 爬 search 頁（唔用 API key）
- **10 個 Worker 並行處理** - 支持高併發請求
- **多層緩存機制** - SQLite (TTL 可調) + MongoDB (持久存儲)
- **ChatGPT 翻譯（預設關閉）** - 由 `NEWSFILTER_TRANSLATE_ENABLED` 明確開關
- **限速 + 冷卻** - 全域 request lock、最小間隔、403/429 專屬冷卻

---

## ⚠️ 2026-12-05 重大變更：取數方式

NewsFilter 上游已經唔再接受舊嘅 `caching-key` / API key 認證
（`POST https://api.newsfilter.io/public/actions` type=`getTokens` 回 HTTP 403
`invalid API key`），所以舊嘅 Auth0 → caching-key → JWT → API 流程已經行唔通。

現行做法：

1. `POST https://newsfilter.io/api/auth/login`（email + password）攞 session cookie
2. 爬 `https://newsfilter.io/search?query=symbols:"<SYM>"`
3. 由 Next.js RSC flight payload 抽出 `articles` 陣列

舊流程嘅原始碼**保留為註解**喺 `app/services/newsfilter_auth.py`（標題含 `2026-12-05`），
一旦官方回復舊 API 就可以直接攞返用，唔使重新考古。

---

## 🚀 快速開始

### 本地運行

```bash
# 1. 安裝依賴
pip install -r requirements.txt

# 2. 配置環境變量
cp env.example .env
# 編輯 .env 填入你的憑證

# 3. 啟動服務
python newsfilter_api_pro.py
```

服務將在 `http://localhost:8001` 啟動

### Docker 運行

```bash
# 包含 MongoDB
docker-compose up -d
```

---

## 📁 項目結構

```
newsfilter_fastapi/
├── newsfilter_api_pro.py      # 主入口
├── app/
│   ├── services/
│   │   ├── news_service.py        # 核心新聞服務
│   │   ├── newsfilter_auth.py     # 認證管理（舊 JWT 流程保留為註解）
│   │   ├── newsfilter_scraper.py  # 網頁爬蟲（登入 + RSC 解析 + 限速冷卻）
│   │   └── worker_manager.py      # 10 Worker 排隊系統
│   ├── database/
│   │   ├── sqlite_cache.py        # SQLite 緩存 (TTL + 保留期可調)
│   │   └── mongodb_manager.py     # MongoDB 持久存儲
│   └── utils/
│       ├── chatgpt_translator.py  # ChatGPT 翻譯器（預設關閉）
│       └── news_analyzer.py       # 關鍵字評分
├── requirements.txt
├── docker-compose.yml
├── Dockerfile
├── CHANGELOG.md
└── .env
```

---

## 🔌 API 端點

### 獲取股票新聞
```
GET /news/symbol/{symbol}
```

**範例：**
```bash
curl http://localhost:8001/news/symbol/TSLA
```

**響應：**
```json
[
  {
    "title": "Tesla Stock Rises...",
    "title_cn": "特斯拉股價上漲...",
    "summary": "Tesla reported...",
    "summary_cn": "特斯拉報告...",
    "timestamp": 1770872706,
    "source": "CNBC",
    "link": "https://...",
    "tickers": ["TSLA"],
    "score": 6,
    "keywords": ["Positive", "Increase"]
  }
]
```

### 健康檢查
```
GET /health
```

### 服務狀態
```
GET /stats
```

返回 JWT 狀態、緩存統計、MongoDB 連接狀態

---

## ⚙️ 環境變量

在 `.env` 文件中配置（完整清單見 `env.example`）：

```env
# MongoDB (可選 - 如果不連接會使用 SQLite)
MONGODB_CONNECTION_STRING=mongodb://localhost:27017/newsfilter

# NewsFilter 憑證 (必填)
NEWSFILTER_USERNAME=your_email@example.com
NEWSFILTER_PASSWORD=your_password

# OpenAI API Key (可選 - 用於 ChatGPT 翻譯)
OPENAI_API_KEY=***

# 2026-12-05：翻譯開關（預設 0 = 關閉，回英文原文）
NEWSFILTER_TRANSLATE_ENABLED=0

# 2026-12-05：限速 / 冷卻
NEWSFILTER_MIN_INTERVAL=1.5
NEWSFILTER_SESSION_MAX_AGE=1800
NEWSFILTER_403_COOLDOWN=300
NEWSFILTER_429_COOLDOWN=900
NEWSFILTER_LOGIN_COOLDOWN=300

# 2026-12-05：cache TTL / 保留期
CACHE_TTL_HOURS=1
CACHE_RETENTION_HOURS=24

# API 設置
API_HOST=0.0.0.0
API_PORT=8001
```

---

## 🔄 數據流程

```
請求 → Worker 排隊 → 檢查 SQLite 緩存 (CACHE_TTL_HOURS)
                         ↓ (沒有)
                    檢查 MongoDB
                         ↓ (沒有)
                    爬 newsfilter.io search 頁 (限速 + 冷卻)
                         ↓
                    ChatGPT 翻譯 (預設關閉)
                         ↓
                    保存到 SQLite + MongoDB
                         ↓
                    返回結果
```

---

## 🐢 限速、冷卻同 Session 生命週期（2026-12-05）

| 設定 | 預設 | 作用 |
|------|------|------|
| `NEWSFILTER_MIN_INTERVAL` | 1.5 秒 | 兩次對外 request 最少間隔 |
| `_GLOBAL_REQUEST_LOCK` | — | 所有 instance 共用，session 唔會被並行使用 |
| `NEWSFILTER_SESSION_MAX_AGE` | 1800 秒 | session 超時就主動重新登入 |
| `NEWSFILTER_403_COOLDOWN` | 300 秒 | search 頁 403 之後冷卻 |
| `NEWSFILTER_429_COOLDOWN` | 900 秒 | search 頁 429 之後冷卻 |
| `NEWSFILTER_LOGIN_COOLDOWN` | 300 秒 | 登入失敗冷卻 |

冷卻狀態寫入 SQLite `system_status`，container 重啟唔會即刻失效重試。

---

## 🔐 認證 / Session 管理

- **網頁登入** - session cookie 由 `POST /api/auth/login` 取得
- **自動重登** - 過期或收到 401 時自動重新登入
- **失敗保護** - 登入失敗後 30 分鐘冷卻期（`login_failure`）
- **手動重置** - `POST /admin/reset-auth` 清除失敗狀態
- **舊 JWT 流程** - 保留為註解，見 `app/services/newsfilter_auth.py`

---

## 📊 緩存策略

| 存儲 | 保留時間 | 用途 |
|------|----------|------|
| SQLite | `CACHE_TTL_HOURS`（預設 1 小時） | 快速緩存 |
| SQLite | `CACHE_RETENTION_HOURS`（預設 24 小時） | 實際刪除時間 |
| MongoDB | 永久 | 歷史數據、去重 |

> 2026-12-05 修正：以前 `cleanup_old_cache()` 寫死 `-1 hour`，
> 而 FastAPI shutdown hook 會叫佢，導致 container 一重啟就清走全部有效 cache。
> 而家改用 `CACHE_RETENTION_HOURS`，shutdown 唔會再清走啱啱捉到嘅新聞。

---

## 🐳 Docker 部署

`docker-compose.yml` 包含：
- **newsfilter** - API 服務 (port 8001)
- **mongodb** - 數據庫 (port 27017)

```bash
# 啟動
docker-compose up -d

# 查看日誌
docker-compose logs -f newsfilter

# 停止
docker-compose down
```

---

## ⚠️ 注意事項

1. **NewsFilter 帳號** - 需要有效的 NewsFilter.io 訂閱帳號
2. **Rate Limiting** - 內置 slowapi 30/min + `NEWSFILTER_MIN_INTERVAL` 最小間隔
3. **MongoDB 可選** - 如果 MongoDB 未運行，系統會顯示警告但繼續使用 SQLite
4. **ChatGPT 可選** - `NEWSFILTER_TRANSLATE_ENABLED` 預設關閉，翻譯功能將返回原文
5. **憑證唔入 git** - `.env` / `*.db` / cookie / session 一律被 `.gitignore` 排除

---

## 📈 性能特點

- **10 Worker 並行** - 支持同時處理多個股票請求
- **非阻塞 I/O** - 使用 asyncio + ThreadPoolExecutor
- **智能緩存** - TTL 內相同請求直接返回緩存
- **優雅降級** - MongoDB/ChatGPT 不可用時自動降級
- **限速保護** - 全域 lock + 最小間隔 + 403/429 冷卻，避免撞上游 rate limit

---

## 📝 License

MIT License
