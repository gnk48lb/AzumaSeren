"""Tavily 网页正文抓取服务 (L1)"""

import json
import logging
import urllib.parse

import httpx

from app import config

logger = logging.getLogger(__name__)

_http_client: httpx.AsyncClient | None = None


def _redact_key(text: str, key: str) -> str:
    """脱敏字符串中出现的敏感 API Key"""
    if key and key in text:
        return text.replace(key, "***")
    return text


async def fetch_generic_webpage_content(url: str) -> str:
    """使用 Tavily Extract API 云端提取网页 Markdown 内容 (L1)"""
    clean_url = (url or "").strip()
    try:
        parsed = urllib.parse.urlparse(clean_url)
        if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
            return "Error: 无效的 URL，必须是以 http:// 或 https:// 开头的完整网址。"
    except Exception:
        return "Error: 无效的 URL，必须是以 http:// 或 https:// 开头的完整网址。"

    api_key = (getattr(config, "TAVILY_API_KEY", None) or "").strip()
    if not api_key:
        return "Error: 未配置 TAVILY_API_KEY，无法调用云端网页解析服务。"

    endpoint = "https://api.tavily.com/extract"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    payload = {
        "urls": [clean_url],
        "extract_depth": "basic",
        "format": "markdown",
    }

    try:
        if _http_client is not None:
            response = await _http_client.post(endpoint, json=payload, headers=headers)
        else:
            async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as client:
                response = await client.post(endpoint, json=payload, headers=headers)

        if response.status_code != 200:
            err_detail = ""
            try:
                err_json = response.json()
                if isinstance(err_json, dict):
                    err_detail = (
                        err_json.get("detail")
                        or err_json.get("error")
                        or err_json.get("message")
                        or response.text[:200]
                    )
                else:
                    err_detail = response.text[:200]
            except Exception:
                err_detail = response.text[:200]
            safe_err = _redact_key(str(err_detail or ""), api_key)
            return f"Error: Tavily Extract 接口请求失败 (HTTP {response.status_code}): {safe_err}"

        try:
            data = response.json()
        except (ValueError, json.JSONDecodeError):
            return "Error: Tavily Extract 返回了非法的 JSON 响应。"

        results = data.get("results") or []
        failed_results = data.get("failed_results") or []

        if results and isinstance(results[0], dict):
            raw_content = (results[0].get("raw_content") or "").strip()
            if raw_content:
                return raw_content

        if failed_results and isinstance(failed_results[0], dict):
            err_msg = failed_results[0].get("error") or "Unknown extraction error"
            safe_msg = _redact_key(str(err_msg), api_key)
            return f"Error: 网页内容提取失败 ({clean_url}): {safe_msg}"

        return f"Error: 网页内容提取为空 ({clean_url})，目标页面可能无有效正文或受反爬限制。"

    except httpx.TimeoutException:
        return f"Error: 网页内容提取超时 ({clean_url})。"
    except Exception as e:
        safe_err = _redact_key(str(e), api_key)
        return f"Error: 网页内容提取请求异常: {safe_err}"
