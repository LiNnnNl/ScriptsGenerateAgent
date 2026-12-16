import json
import logging
import os
import time
from urllib.parse import urlsplit

import httpx


logger = logging.getLogger(__name__)
_QUOTA_ERR_KEYWORDS = ("quota", "rate_limit", "ratelimit", "insufficient", "arrearage", "exceeded", "billing")


def _is_quota_http_error(exc):
    if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 429:
        return True
    msg = str(exc).lower()
    return any(key in msg for key in _QUOTA_ERR_KEYWORDS)


class LLMJsonClient:
    DEFAULT_TIMEOUT = 120
    DEFAULT_MAX_TOKENS = 4096
    DEFAULT_RETRIES = 3

    def __init__(self, model_env="CINEMATOGRAPHY_MODEL"):
        self.api_key = os.getenv("API_KEY", "").strip()
        raw_base = os.getenv("BASE_URL", "https://api.deepseek.com").strip().rstrip("/")
        self.api_url = raw_base + "/chat/completions"
        self.model = (os.getenv(model_env) or os.getenv("MODEL", "deepseek-chat")).strip()
        self._fallback_model = os.getenv("FALLBACK_MODEL", "doubao-seed-2-0-mini-260215")
        self.timeout = self.DEFAULT_TIMEOUT
        self.max_tokens = self.DEFAULT_MAX_TOKENS
        self.retries = self.DEFAULT_RETRIES

    @property
    def enabled(self):
        return bool(self.api_key)

    def complete_json(self, system_prompt, user_payload):
        if not self.enabled:
            raise RuntimeError("API_KEY not set in .env")

        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": json.dumps(user_payload, ensure_ascii=False, indent=2)},
            ],
            "temperature": 0,
            "top_p": 1,
            "stream": False,
            "max_tokens": self.max_tokens,
            "response_format": {"type": "json_object"},
        }

        hostname = urlsplit(self.api_url).hostname or ""
        if hostname.endswith(".volces.com"):
            thinking_type = os.getenv("STRUCTURED_MODEL_THINKING", "disabled").strip().lower()
            if thinking_type in {"enabled", "disabled", "auto"}:
                payload["thinking"] = {"type": thinking_type}

        last_error = None
        if 'bigmodel.cn' in self.api_url:
            payload['thinking'] = {'type': 'enabled'}
            payload['reasoning_effort'] = 'low'
            payload['max_tokens'] = max(payload['max_tokens'], 16384)

        quota_switched = False
        for attempt in range(1, self.retries + 1):
            try:
                # Match the AutoGen and character clients' direct HTTPS transport.
                with httpx.Client(timeout=self.timeout, trust_env=False) as client:
                    response = client.post(self.api_url, json=payload, headers={"Authorization": "Bearer " + self.api_key})
                    response.raise_for_status()
                    response_payload = response.json()

                choice = response_payload["choices"][0]
                finish_reason = choice.get("finish_reason")
                message = choice.get("message") or {}
                content = message.get("content")
                body_present = isinstance(content, str) and bool(content.strip())
                if finish_reason == "length" or not body_present:
                    logger.warning(
                        "JSON model reply model=%s attempt=%d/%d finish_reason=%s content_chars=%d reasoning_chars=%d",
                        payload["model"], attempt, self.retries, finish_reason,
                        len(content) if isinstance(content, str) else 0,
                        len(message.get("reasoning_content") or ""),
                    )
                if finish_reason == "length":
                    raise RuntimeError("模型的 JSON 输出因长度限制被截断（finish_reason=length）。")
                if not body_present:
                    reason = finish_reason or "unknown"
                    raise RuntimeError(f"模型未返回可用的 JSON 正文（finish_reason={reason}）。")
                return self._parse_json_object(content)
            except (httpx.HTTPError, TimeoutError, ValueError, KeyError, RuntimeError) as exc:
                last_error = exc
                if _is_quota_http_error(exc) and not quota_switched:
                    payload["model"] = self._fallback_model
                    quota_switched = True
                    continue
                if attempt >= self.retries:
                    break
                time.sleep(min(2 ** (attempt - 1), 4))

        raise RuntimeError(f"LLM API call failed after {self.retries} attempts: {last_error}")

    @staticmethod
    def _parse_json_object(content):
        try:
            parsed = json.loads(content)
        except json.JSONDecodeError as exc:
            raise ValueError("LLM response did not contain a valid JSON object.") from exc
        if not isinstance(parsed, dict):
            raise ValueError("LLM response must be a JSON object.")
        return parsed
