"""
ChatGPT翻譯器 - 使用OpenAI API進行翻譯和分析

2026-12-05：新增明確開關 `NEWSFILTER_TRANSLATE_ENABLED`（預設關閉）
--------------------------------------------------------------------
點解要改：
    原本 `self.enabled = bool(self.api_key) and OPENAI_AVAILABLE`，
    即係「一有 OPENAI_API_KEY 就自動開翻譯」。問題係：
    - 唔知係邊個 key、會燒幾多 credits 都冇主動控制。
    - 開咗之後如果 OpenAI 回 429（credit 用完），每篇文章都會失敗重試，
      拖慢成個取數流程，而且 log 會被翻譯錯誤洗版。
    - 使用者要求「翻譯預設關閉」，由 env 明確控制。

改成咩：
    - `NEWSFILTER_TRANSLATE_ENABLED`：明確開關。
      值 `1` / `true` / `yes` / `on` → 開；其他（含未設定）→ 關。
    - 預設關閉，即係就算 `.env` 有 `OPENAI_API_KEY` 都唔會翻譯，
      全部回英文原文。
    - 翻譯失敗（HTTP 429 / 500 / timeout）→ 回英文原文，
      `translate_news()` 保持 `(title, summary)`、`analyze_news()` 保持
      `{"score","keywords","sentiment","summary_cn"}` schema，唔會改 response 格式。

日後回遷方法：刪走呢個判斷，或者喺 `.env` 加
`NEWSFILTER_TRANSLATE_ENABLED=1` 就會開返。
"""

import os
import json
import re
from typing import Dict, Any, Optional, Tuple
from dotenv import load_dotenv

load_dotenv()

# 檢查是否有openai庫，並偵測版本
try:
    import openai
    OPENAI_AVAILABLE = True
    try:
        # v1.0+ 有 openai.OpenAI class
        _test = openai.OpenAI
        OPENAI_V1 = True
    except AttributeError:
        # v0.x 沒有 openai.OpenAI class
        OPENAI_V1 = False
except ImportError:
    OPENAI_AVAILABLE = False
    OPENAI_V1 = False
    print("⚠️ OpenAI library not installed. Translation will return original text.")


def _env_flag(name: str, default: bool = False) -> bool:
    """2026-12-05：讀 boolean 類 env 變數（1/true/yes/on = True）"""
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


class ChatGPTTranslator:
    """使用ChatGPT進行翻譯和新聞分析"""

    def __init__(self):
        self.api_key = os.getenv("OPENAI_API_KEY")

        # 2026-12-05：明確開關，預設關閉
        # （舊行為係「有 API key 就開」，令翻譯默默哋食 credits）
        self.translate_enabled = _env_flag("NEWSFILTER_TRANSLATE_ENABLED", False)

        self.enabled = (
            self.translate_enabled and bool(self.api_key) and OPENAI_AVAILABLE
        )
        self.openai_v1 = OPENAI_V1

        if self.enabled:
            if self.openai_v1:
                # OpenAI v1.0+ API客戶端
                self.client = openai.OpenAI(api_key=self.api_key)
                print("✅ ChatGPT Translator initialized (v1.0+ API)")
            else:
                # OpenAI v0.x: 直接設置 api_key
                self.client = None
                openai.api_key = self.api_key
                print("✅ ChatGPT Translator initialized (v0.x legacy API)")
        else:
            self.client = None
            if not self.translate_enabled:
                print(
                    "⚠️ ChatGPT Translator disabled: "
                    "NEWSFILTER_TRANSLATE_ENABLED not set to 1 (2026-12-05)"
                )
            elif not OPENAI_AVAILABLE:
                print("⚠️ ChatGPT Translator disabled: openai library not installed")
            else:
                print("⚠️ ChatGPT Translator disabled: OPENAI_API_KEY not set")
    
    def _chat_completion(self, model: str, messages: list, max_tokens: int = 500, temperature: float = 0.3) -> str:
        """統一處理 v0.x 和 v1.0+ 的 API 呼叫，返回回應文字"""
        if self.openai_v1:
            response = self.client.chat.completions.create(
                model=model,
                messages=messages,
                max_tokens=max_tokens,
                temperature=temperature
            )
            return response.choices[0].message.content.strip()
        else:
            response = openai.ChatCompletion.create(
                model=model,
                messages=messages,
                max_tokens=max_tokens,
                temperature=temperature
            )
            return response["choices"][0]["message"]["content"].strip()
    
    def translate_to_chinese(self, text: str) -> str:
        """翻譯文字為繁體中文"""
        if not self.enabled or not text or not text.strip():
            return text
        
        try:
            return self._chat_completion(
                model="gpt-4o-mini",
                messages=[
                    {
                        "role": "system", 
                        "content": "你是一個專業翻譯員。請將以下英文翻譯成繁體中文。只輸出翻譯結果，不要加任何解釋。"
                    },
                    {"role": "user", "content": text}
                ],
                max_tokens=1000,
                temperature=0.3
            )
        except Exception as e:
            print(f"⚠️ Translation error: {e}")
            return text
    
    def translate_news(self, title: str, summary: str, title_cn: str = None, summary_cn: str = None) -> Tuple[str, str]:
        """翻譯新聞標題和摘要（如果已有中文翻譯則跳過）"""
        if not self.enabled:
            return title, summary
        
        # 檢查是否已有中文翻譯，如果有則跳過
        if title_cn and title_cn.strip() and title_cn != title:
            print(f"✅ Skip translation - title_cn already exists")
            existing_title_cn = title_cn
        else:
            existing_title_cn = None
            
        if summary_cn and summary_cn.strip() and summary_cn != summary:
            print(f"✅ Skip translation - summary_cn already exists")
            existing_summary_cn = summary_cn
        else:
            existing_summary_cn = None
            
        # 如果兩個都已存在，直接返回
        if existing_title_cn and existing_summary_cn:
            return existing_title_cn, existing_summary_cn
        
        try:
            # 只翻譯需要的部分
            if existing_title_cn:
                # 只翻譯摘要
                content = f"摘要: {summary}"
                system_prompt = """你是一個專業金融新聞翻譯員。請將以下英文摘要翻譯成繁體中文。
請以JSON格式輸出：{"summary_cn": "翻譯後摘要"}
只輸出JSON，不要其他內容。"""
                expected_key = "summary_cn"
                fallback = (existing_title_cn, summary)
            elif existing_summary_cn:
                # 只翻譯標題
                content = f"標題: {title}"
                system_prompt = """你是一個專業金融新聞翻譯員。請將以下英文標題翻譯成繁體中文。
請以JSON格式輸出：{"title_cn": "翻譯後標題"}
只輸出JSON，不要其他內容。"""
                expected_key = "title_cn"
                fallback = (title, existing_summary_cn)
            else:
                # 兩個都翻譯
                content = f"標題: {title}\n\n摘要: {summary}"
                system_prompt = """你是一個專業金融新聞翻譯員。請將以下英文新聞翻譯成繁體中文。
請以JSON格式輸出：{"title_cn": "翻譯後標題", "summary_cn": "翻譯後摘要"}
只輸出JSON，不要其他內容。"""
                expected_key = None
                fallback = (title, summary)
            
            result_text = self._chat_completion(
                model="gpt-4o-mini",
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": content}
                ],
                max_tokens=1500,
                temperature=0.3
            )
            
            # 嘗試解析JSON
            try:
                json_match = re.search(r'\{.*\}', result_text, re.DOTALL)
                if json_match:
                    result = json.loads(json_match.group())
                    
                    if expected_key == "title_cn":
                        return result.get("title_cn", title), existing_summary_cn
                    elif expected_key == "summary_cn":
                        return existing_title_cn, result.get("summary_cn", summary)
                    else:
                        return result.get("title_cn", title), result.get("summary_cn", summary)
            except json.JSONDecodeError:
                pass
            
            return fallback
            
        except Exception as e:
            print(f"⚠️ News translation error: {e}")
            # 2026-12-05：OpenAI 429（credit 用完）→ 關掉翻譯，之後全部回英文原文，
            # 避免每篇文章都再撞一次 429。
            if "429" in str(e) or "insufficient_quota" in str(e):
                self.enabled = False
                print("⚠️ OpenAI rate/quota error — translation disabled for this run")
            return title, summary
    
    def analyze_news(self, title: str, content: str) -> Dict[str, Any]:
        """使用ChatGPT分析新聞並返回評分和關鍵字"""
        if not self.enabled:
            return {"score": 0, "keywords": [], "sentiment": 0, "summary_cn": ""}
        
        try:
            system_msg = """你是一個金融分析終端，只能以JSON格式回應。
根據以下關鍵字和權重系統分析新聞並提供評分：

關鍵字權重：
- 高權重 (4分): Endpoints, Designation, Breakthrough, Pivotal, Revolutionary
- 中高權重 (3分): Phase III, Positive, Top-Line, Significant, Agreement, Partnership, Cancer, Approval Process
- 中權重 (2分): Phase II, FDA, Approval, Acquisition, Expansion, Contract, Innovation, Clinical Trial
- 低權重 (1分): Phase I, Grants, Investors, Merger, Preliminary, Development

輸出格式：
{
  "keywords": ["keyword1", "keyword2"],
  "score": 數字,
  "sentiment": -10.0到10.0之間的情緒分數,
  "summary_cn": "繁體中文摘要（一小段文字）"
}"""

            result_text = self._chat_completion(
                model="gpt-4o-mini",
                messages=[
                    {"role": "system", "content": system_msg},
                    {"role": "user", "content": f"標題: {title}\n內容: {content}"}
                ],
                max_tokens=500,
                temperature=0.3
            )
            
            # 解析JSON
            json_match = re.search(r'\{.*\}', result_text, re.DOTALL)
            if json_match:
                result = json.loads(json_match.group())
                return {
                    "score": result.get("score", 0),
                    "keywords": result.get("keywords", []),
                    "sentiment": result.get("sentiment", 0),
                    "summary_cn": result.get("summary_cn", "")
                }
            
            return {"score": 0, "keywords": [], "sentiment": 0, "summary_cn": ""}
            
        except Exception as e:
            print(f"⚠️ News analysis error: {e}")
            return {"score": 0, "keywords": [], "sentiment": 0, "summary_cn": ""}
