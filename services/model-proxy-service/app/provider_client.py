import json
import time
from typing import Any
from urllib.parse import urlparse

import requests
from app.image_limits import decide_size, rate_limiter

from app import config
from app.logger import debug_log


def _to_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).lower() in {"1", "true", "yes", "on"}


def _parse_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except Exception:
        return default


def parse_usage(
    usage: dict[str, Any] | None,
    *,
    prompt_fallback: int = 0,
    completion_fallback: int = 0,
) -> dict[str, Any]:
    """把各家 usage 归一成 {prompt_tokens, completion_tokens, cached_tokens, cache_miss_tokens}。

    各家字段名不一样，别各自猜：
      - DeepSeek：`prompt_cache_hit_tokens` / `prompt_cache_miss_tokens`（都直接给）
      - OpenAI/兼容：`prompt_tokens_details.cached_tokens`（只给命中数）
      - Anthropic：`cache_read_input_tokens`（命中）/ `cache_creation_input_tokens`（写入，不算命中）
      - 其它（Ollama 等）：没有缓存概念 → cached=0、miss=prompt
    缓存命中是**计费口径**（DeepSeek 命中价低一个量级），所以日志和统计都要带上。
    """
    data = usage if isinstance(usage, dict) else {}
    prompt = _parse_int(data.get("prompt_tokens", 0)) or int(prompt_fallback or 0)
    completion = _parse_int(data.get("completion_tokens", 0)) or int(completion_fallback or 0)

    cached: int | None = None
    for key in ("prompt_cache_hit_tokens", "cache_read_input_tokens"):
        if data.get(key) is not None:
            cached = _parse_int(data.get(key))
            break
    if cached is None:
        details = data.get("prompt_tokens_details")
        if isinstance(details, dict) and details.get("cached_tokens") is not None:
            cached = _parse_int(details.get("cached_tokens"))
    cached = max(0, min(cached or 0, prompt or 0))

    miss_raw = data.get("prompt_cache_miss_tokens")
    miss = _parse_int(miss_raw) if miss_raw is not None else max(prompt - cached, 0)

    return {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "cached_tokens": cached,
        "cache_miss_tokens": max(miss, 0),
    }


def usage_log_fields(usage: dict[str, Any]) -> str:
    """日志摘要（**没有缓存命中就退回改造前的格式，不报错也不变形**）。

    - 有命中：`prompt=12000(cached=10000 miss=2000 hit=83.3%) completion=340`
    - 无命中/无缓存字段：`prompt=12000 completion=340`（与改造前完全一致）
    """
    prompt = int(usage.get("prompt_tokens", 0) or 0)
    cached = int(usage.get("cached_tokens", 0) or 0)
    miss = int(usage.get("cache_miss_tokens", 0) or 0)
    completion = int(usage.get("completion_tokens", 0) or 0)
    if cached <= 0:
        return f"prompt={prompt} completion={completion}"
    rate = (cached / prompt * 100) if prompt else 0.0
    return (
        f"prompt={prompt}(cached={cached} miss={miss} hit={rate:.1f}%) "
        f"completion={completion}"
    )


class ProviderClient:
    def chat_completion(
        self,
        profile: dict[str, Any],
        messages: list[dict[str, str]],
        params: dict[str, str],
    ) -> dict[str, Any]:
        provider = profile.get("provider", "openai_compatible")
        if provider in {"openai", "openai_compatible"}:
            return self._call_openai_compatible(profile, messages, params)
        if provider in {"ollama", "ollama_chat"}:
            return self._call_ollama(profile, messages, params)

        # 默认按 OpenAI-compatible 尝试
        return self._call_openai_compatible(profile, messages, params)

    def image_generation(
        self,
        profile: dict[str, Any],
        prompt: str,
        size: str = "",
        n: int = 1,
        params: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """生图：按 profile 的 api_url/method/api_key 直接 POST，返回图片 URL 列表。

        兼容两种返回（OpenAI Images API 与火山 ark 都用这个结构）：
          {"data": [{"url": "https://..."}]}
          {"data": [{"b64_json": "..."}]}
        b64 会转成 data URL，调用方无需区分。
        """
        # 闸门 1：尺寸（每次调用可指定；配置里的 max_size/max_pixels 只是上限，超了显式报错）
        decision = decide_size(profile, size)
        if not decision.ok:
            return {
                "urls": [],
                "provider": profile.get("provider", ""),
                "model": profile.get("model", ""),
                "error": decision.error,
            }

        # 闸门 2：频率（贵，先查再发；被限时把剩余等待秒数原样带回去）
        profile_name = str(profile.get("_profile_name") or profile.get("model") or "image")
        allowed, wait_seconds, limit_error = rate_limiter.check(profile_name, profile)
        if not allowed:
            return {
                "urls": [],
                "provider": profile.get("provider", ""),
                "model": profile.get("model", ""),
                "error": limit_error,
                "retry_after": wait_seconds,
            }

        gemini = self._is_gemini_image(profile)
        if gemini:
            body = self._gemini_image_body(profile, prompt, decision)
            merged: dict[str, Any] = {}
            for source in (profile.get("model_params") or {}, params or {}):
                if isinstance(source, dict):
                    for key, value in source.items():
                        if value is None or value == "":
                            continue
                        merged[str(key)] = value
            # Gemini 原生体里不塞 OpenAI 的 prompt/size/n，避免接口报未知字段
            merged.pop("response_format", None)
            merged.pop("model", None)
            merged.pop("prompt", None)
            merged.pop("size", None)
            merged.pop("n", None)
            ref = str(merged.pop("image", "") or "").strip()
            if ref:
                parts = body.setdefault("contents", [{}])[0].setdefault("parts", [])
                if ref.startswith("data:"):
                    header, _, payload = ref.partition(",")
                    mime = header[5:].split(";", 1)[0] or "image/png"
                    parts.append({"inline_data": {"mime_type": mime, "data": payload}})
            for key, value in merged.items():
                body.setdefault(key, value)
        else:
            body = {
                "model": profile.get("model", ""),
                "prompt": prompt,
                "n": max(int(n or 1), 1),
            }
            if decision.size:
                body["size"] = decision.size

            # model_params（profile 级）→ 本调用 params（覆盖）→ 只保留 key/value 字符串
            merged: dict[str, Any] = {}
            for source in (profile.get("model_params") or {}, params or {}):
                if isinstance(source, dict):
                    for key, value in source.items():
                        if value is None or value == "":
                            continue
                        merged[str(key)] = value
            for key, value in merged.items():
                body.setdefault(key, value)

        url = str(profile.get("api_url") or "").strip()
        if not url:
            raise RuntimeError("模型配置缺少 api_url（image 类型）")
        method = str(profile.get("method") or "POST").upper()
        headers = self._base_headers(profile)
        headers.setdefault("Content-Type", "application/json")
        if gemini:
            # Gemini 用 x-goog-api-key，不走 Authorization
            headers.pop("Authorization", None)
            key = str(profile.get("api_key") or "").strip()
            if key:
                headers["x-goog-api-key"] = key

        try:
            response = self._request(method, url, headers, body)
        except ProviderHTTPError as exc:
            return {
                "urls": [],
                "provider": profile.get("provider", ""),
                "model": profile.get("model", ""),
                "error": str(exc),
            }
        status = getattr(response, "status_code", 0)
        try:
            data = response.json()
        except Exception:
            return {
                "urls": [],
                "provider": profile.get("provider", ""),
                "model": profile.get("model", ""),
                "error": f"生图接口返回非 JSON（HTTP {status}）",
            }

        if status >= 400:
            message = ""
            if isinstance(data, dict):
                message = str(data.get("error") or data.get("message") or "")
            return {
                "urls": [],
                "provider": profile.get("provider", ""),
                "model": profile.get("model", ""),
                "error": f"生图接口 HTTP {status}: {message or data}",
            }

        urls: list[str] = []
        if gemini:
            urls = self._parse_gemini_images(data)
        items = []
        if isinstance(data, dict):
            for key in ("data", "images", "output"):
                value = data.get(key)
                if isinstance(value, list):
                    items = value
                    break
        for item in items:
            if isinstance(item, str):
                urls.append(item)
                continue
            if not isinstance(item, dict):
                continue
            remote = str(item.get("url") or "").strip()
            if remote:
                urls.append(remote)
                continue
            b64 = item.get("b64_json") or item.get("b64") or ""
            if b64:
                urls.append(f"data:image/png;base64,{b64}")
        if not urls:
            return {
                "urls": [],
                "provider": profile.get("provider", ""),
                "model": profile.get("model", ""),
                "error": f"生图接口没返回图片：{str(data)[:300]}",
            }
        rate_limiter.record(profile_name)
        return {
            "urls": urls,
            "provider": profile.get("provider", ""),
            "model": profile.get("model", ""),
            "size": decision.size,
            "error": "",
        }

    def embedding(
        self,
        profile: dict[str, Any],
        texts: list[str],
        params: dict[str, str],
    ) -> dict[str, Any]:
        """文本向量化：支持 OpenAI-compatible / Ollama 嵌入接口。

        profile 指向 model_list.json 中配置的 embedding 模型：
        {
          "embedding": {
            "provider": "openai_compatible",
            "api_url": "https://.../v1/embeddings",
            "model": "text-embedding-v4",
            ...
          }
        }
        """
        texts = [t for t in (texts or []) if t is not None]
        if not texts:
            raise RuntimeError("embedding input texts is empty")

        provider = profile.get("provider", "openai_compatible")
        if provider in {"ollama", "ollama_chat"}:
            return self._embed_ollama(profile, texts, params)
        return self._embed_openai_compatible(profile, texts, params)

    def _embed_openai_compatible(
        self,
        profile: dict[str, Any],
        texts: list[str],
        params: dict[str, str],
    ) -> dict[str, Any]:
        api_url = profile["api_url"]
        method = profile.get("method", "POST").upper()
        model = profile["model"]

        body = dict(profile.get("model_params", {}) or {})
        for key, value in params.items():
            body[key] = value
        body.update({"model": model, "input": texts})

        headers = self._base_headers(profile)
        response = self._request(method, api_url, headers, body)
        data = response.json()

        items: list[dict[str, Any]] = []
        if isinstance(data, dict) and isinstance(data.get("data"), list):
            # OpenAI 风格：data: [{embedding: [...], index: N}]
            for entry in data["data"]:
                if not isinstance(entry, dict):
                    continue
                vec = entry.get("embedding")
                if not isinstance(vec, list):
                    continue
                items.append({
                    "index": _parse_int(entry.get("index", len(items))),
                    "vector": [float(x) for x in vec],
                })
        elif isinstance(data, dict) and isinstance(data.get("embeddings"), list):
            # 部分兼容实现直接返回 embeddings 数组
            for i, vec in enumerate(data["embeddings"]):
                if not isinstance(vec, list):
                    continue
                items.append({"index": i, "vector": [float(x) for x in vec]})

        if not items:
            raise RuntimeError(f"embedding response has no vectors: {str(data)[:300]}")

        return {
            "ok": True,
            "embeddings": items,
            "provider": profile.get("provider", "openai_compatible"),
            "model": model,
            "error": "",
        }

    def _embed_ollama(
        self,
        profile: dict[str, Any],
        texts: list[str],
        params: dict[str, str],
    ) -> dict[str, Any]:
        api_url = profile["api_url"]
        model = profile["model"]

        body = dict(profile.get("model_params", {}) or {})
        for key, value in params.items():
            body[key] = value
        body.update({"model": model, "input": texts})

        headers = self._base_headers(profile)
        response = self._request("POST", api_url, headers, body)
        data = response.json()

        # 新版 /api/embed：{"embeddings": [[...], [...]]}
        # 老版 /api/embeddings：{"embedding": [...]}（一次一条，逐条调用）
        raw = data.get("embeddings")
        vectors: list[list] = []
        if isinstance(raw, list) and raw:
            if all(isinstance(item, list) for item in raw):
                vectors = raw
            elif all(isinstance(item, (int, float)) for item in raw):
                vectors = [raw]           # 单条但被拍平成一维
        if not vectors:
            single = data.get("embedding")
            if isinstance(single, list) and single and all(isinstance(x, (int, float)) for x in single):
                if len(texts) > 1:
                    raise RuntimeError(
                        "该 Ollama 端点（/api/embeddings）一次只返回一条向量，"
                        f"但本次需要 {len(texts)} 条；请把 profile 换成 /api/embed"
                    )
                vectors = [single]

        items: list[dict[str, Any]] = []
        for i, vec in enumerate(vectors):
            if isinstance(vec, list):
                items.append({"index": i, "vector": [float(x) for x in vec]})

        if not items:
            raise RuntimeError(f"embedding response has no vectors: {str(data)[:300]}")

        return {
            "ok": True,
            "embeddings": items,
            "provider": profile.get("provider", "ollama"),
            "model": model,
            "error": "",
        }

    def _base_headers(self, profile: dict[str, Any]) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}

        for key, value in profile.get("headers", {}).items():
            headers[str(key)] = str(value)

        api_key = profile.get("api_key", "")
        if api_key:
            auth_scheme = profile.get("auth_scheme", "Bearer")
            headers["Authorization"] = f"{auth_scheme} {api_key}"

        return headers

    # ── Gemini 原生生图（generateContent + inlineData）──────────────────
    @staticmethod
    def _is_gemini_image(profile: dict[str, Any]) -> bool:
        style = str(profile.get("image_style") or "").strip().lower()
        provider = str(profile.get("provider") or "").strip().lower()
        return style == "gemini" or provider in {"gemini", "gemini_native"}

    @staticmethod
    def _aspect_from_size(size: str) -> str:
        """'1024x768' → '4:3'；认不出来就回 1:1。"""
        text = str(size or "").lower().replace('×', 'x').strip()
        if 'x' not in text:
            return '1:1'
        try:
            w, h = (int(float(part)) for part in text.split('x')[:2])
        except Exception:
            return '1:1'
        if w <= 0 or h <= 0:
            return '1:1'
        ratio = w / h
        for label, target in (('1:1', 1.0), ('4:3', 4 / 3), ('3:4', 3 / 4),
                              ('16:9', 16 / 9), ('9:16', 9 / 16)):
            if abs(ratio - target) < 0.06:
                return label
        return '1:1'

    def _gemini_image_body(self, profile: dict[str, Any], prompt: str, decision) -> dict[str, Any]:
        image_size = str(profile.get("image_size") or "").strip()
        if not image_size:
            # 由 size 推断档位：长边 <=1024 → 1K，<=2048 → 2K，其他 4K
            longest = 1024
            try:
                longest = max(int(float(v)) for v in
                              str(decision.size or profile.get("default_size") or "1024").lower()
                              .replace('×', 'x').split('x')[:2])
            except Exception:
                pass
            image_size = '1K' if longest <= 1024 else ('2K' if longest <= 2048 else '4K')

        image_config: dict[str, Any] = {
            "aspectRatio": self._aspect_from_size(decision.size or profile.get("default_size") or ''),
            "imageSize": image_size,
        }
        image_config.update(profile.get("image_config") or {})

        generation_config: dict[str, Any] = {
            "responseModalities": list(profile.get("response_modalities") or ["IMAGE"]),
            "imageConfig": image_config,
        }
        generation_config.update(profile.get("generation_config") or {})

        body: dict[str, Any] = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": generation_config,
        }
        for key, value in (profile.get("body_extra") or {}).items():
            body.setdefault(str(key), value)
        return body

    @staticmethod
    def _parse_gemini_images(data: dict[str, Any]) -> list[str]:
        urls: list[str] = []
        candidates = data.get("candidates")
        if not isinstance(candidates, list):
            return urls
        for candidate in candidates:
            if not isinstance(candidate, dict):
                continue
            parts = ((candidate.get("content") or {}).get("parts")) or []
            for part in parts:
                if not isinstance(part, dict):
                    continue
                inline = part.get("inlineData") or part.get("inline_data") or {}
                b64 = inline.get("data") if isinstance(inline, dict) else ""
                mime = (inline.get("mimeType") or inline.get("mime_type") or "image/png") if isinstance(inline, dict) else "image/png"
                if b64:
                    urls.append(f"data:{mime};base64,{b64}")
        return urls

    # ── 统一采样参数（canonical）：用户只需在 model_params 顶层写这些键，
    #    按 provider 自动适配重排（ollama → options 嵌套；openai → 顶层）──
    _CANONICAL_FLOAT_KEYS = {
        "temperature", "top_p", "min_p", "tfs_z",
        "repetition_penalty", "presence_penalty", "frequency_penalty",
        "mirostat_tau", "mirostat_eta",
    }
    _CANONICAL_INT_KEYS = {
        "max_tokens", "num_ctx", "num_predict",
        "top_k", "repeat_last_n", "mirostat", "seed",
    }
    _CANONICAL_ALIASES = {"repeat_penalty": "repetition_penalty"}  # 兼容 ollama 旧写法
    _OLLAMA_SAMPLE_KEYS = {
        "temperature", "top_p", "top_k", "min_p", "tfs_z",
        "repetition_penalty", "repeat_last_n",
        "mirostat", "mirostat_tau", "mirostat_eta",
        "num_ctx", "num_predict", "seed",
    }
    _OPENAI_SAMPLE_KEYS = {
        "temperature", "top_p",
        "presence_penalty", "frequency_penalty",
        "max_tokens", "seed",
    }

    def _coerce_sampling_value(self, key: str, value: Any) -> Any:
        """canonical 采样键统一转数值类型（gRPC params 是字符串，model_params 是 JSON 原生类型）。"""
        if key in self._CANONICAL_FLOAT_KEYS:
            try:
                return float(value)
            except Exception:
                return value
        if key in self._CANONICAL_INT_KEYS:
            try:
                return int(float(value))
            except Exception:
                return value
        return value

    def _collect_sampling(self, body: dict) -> dict:
        """从 body 顶层 + 旧 options 包装收集 canonical 采样键（options 值优先，兼容 ollama 原始写法）。"""
        sampling: dict[str, Any] = {}
        nested = body.pop("options", None)
        sources = [body] + ([nested] if isinstance(nested, dict) else [])
        for src in sources:
            for key in list(src.keys()):
                value = src[key]
                k = self._CANONICAL_ALIASES.get(key, key)
                if k in self._CANONICAL_FLOAT_KEYS or k in self._CANONICAL_INT_KEYS:
                    sampling.setdefault(k, value)
                    if src is body:
                        body.pop(key, None)
        return sampling

    def _rearrange_sampling(self, profile: dict, body: dict, sampling: dict) -> dict:
        """按 provider 重排采样键：ollama → body.options；openai → 顶层；双向转换 max_tokens/num_predict。"""
        is_ollama = profile.get("provider") in {"ollama", "ollama_chat"}
        if is_ollama:
            # OpenAI 习惯写 max_tokens → ollama 用 num_predict
            if "max_tokens" in sampling and "num_predict" not in sampling:
                sampling["num_predict"] = sampling["max_tokens"]
            options = {k: v for k, v in sampling.items() if k in self._OLLAMA_SAMPLE_KEYS}
            body["options"] = options
        else:
            # ollama 习惯写 num_predict → OpenAI 用 max_tokens
            if "num_predict" in sampling and "max_tokens" not in sampling:
                sampling["max_tokens"] = sampling["num_predict"]
            for k, v in sampling.items():
                if k in self._OPENAI_SAMPLE_KEYS:
                    body[k] = v
                else:
                    debug_log(f"model_proxy: 参数 {k} 不被 openai_compatible 支持，已忽略")
        return body

    def _merge_params(self, profile: dict[str, Any], params: dict[str, str]) -> dict[str, Any]:
        body = {}
        body.update(profile.get("model_params", {}) or {})

        # profile 顶层默认（向后兼容）
        if "temperature" in profile:
            body.setdefault("temperature", profile["temperature"])
        if "max_tokens" in profile:
            body.setdefault("max_tokens", profile["max_tokens"])

        # request 覆盖值（类型转换）
        for key, value in params.items():
            if key == "stream":
                body[key] = _to_bool(value)
            elif key == "tools":
                # 原生工具：orchestrator 以 JSON 字符串传入，这里还原成数组
                try:
                    body["tools"] = json.loads(value) if isinstance(value, str) else value
                except Exception:  # noqa: BLE001
                    pass
            elif key == "tool_choice":
                body["tool_choice"] = value
            else:
                body[key] = self._coerce_sampling_value(key, value)

        # 统一采样适配 + 重排（非 canonical 键原样保留）
        sampling = self._collect_sampling(body)
        body = self._rearrange_sampling(profile, body, sampling)

        body["stream"] = False
        return body

    def _call_openai_compatible(
        self,
        profile: dict[str, Any],
        messages: list[dict[str, str]],
        params: dict[str, str],
    ) -> dict[str, Any]:
        api_url = profile["api_url"]
        method = profile.get("method", "POST").upper()
        model = profile["model"]

        body = self._merge_params(profile, params)
        body.update({
            "model": model,
            "messages": messages,
        })

        headers = self._base_headers(profile)

        # 原生工具能力：provider 默认值 + 模型级 supports_tools 覆盖
        if body.get("tools"):
            supported = profile.get("supports_tools")
            if supported is None:
                supported = str(profile.get("provider") or "").lower() != "ollama"
            if not supported:
                body.pop("tools", None)
                body.pop("tool_choice", None)

        had_tools = bool(body.get("tools"))
        tools_requested = len(body.get("tools") or [])
        proxy_url = str(profile.get("proxy_url") or "").strip()
        request_options = {"proxy_url": proxy_url} if proxy_url else {}
        if proxy_url:
            # 只把 CQU endpoint 的代理目标打进日志；这里不记录 profile/api_key。
            debug_log(
                f"[model-proxy] 使用 per-profile HTTPS relay model={model} "
                f"host={urlparse(api_url).hostname} proxy={proxy_url}"
            )
        try:
            response = self._request(method, api_url, headers, body, **request_options)
        except Exception as exc:  # noqa: BLE001
            # 模型不支持 tools 参数时回退纯文本协议（工具调用:xxx）
            if had_tools and "400" in str(exc):
                print(f"[model-proxy] {model} 不兼容 tools，回退文本协议: {str(exc)[:80]}", flush=True)
                body.pop("tools", None)
                body.pop("tool_choice", None)
                response = self._request(method, api_url, headers, body, **request_options)
            else:
                raise
        data = response.json()

        text, finish_reason, tool_text = self._parse_openai_compatible(data)
        try:
            _ch = (data.get("choices") or [{}])[0]
            _msg = _ch.get("message") or {}
            _tool_calls = _msg.get("tool_calls") or []
            tool_calls_count = len(_tool_calls)
            text_raw = str(_msg.get("content") or "")
            tool_calls_raw = _tool_calls[:5]
        except Exception:  # noqa: BLE001
            tool_calls_count = 0
            text_raw = ""
            tool_calls_raw = []

        # content 为空且没有工具调用时，原样重发一次。
        # content_filter 是安全拦截，重发大概率仍被拦截，直接返回提示。
        if not text and not tool_text and finish_reason != "content_filter":
            response = self._request(method, api_url, headers, body, **request_options)
            data = response.json()
            text, finish_reason, tool_text = self._parse_openai_compatible(data)

        # 透传模型原生思考（deepseek reasoning_content 等），供 orchestrator 两阶段世界书使用；
        # 不影响 text/重发逻辑。
        reasoning = ""
        try:
            choices = data.get("choices") or []
            if choices and isinstance(choices[0], dict):
                _msg = choices[0].get("message") or {}
                if isinstance(_msg, dict):
                    reasoning = str(_msg.get("reasoning_content") or _msg.get("thinking") or "").strip()
        except Exception:
            reasoning = ""

        if tool_text:
            # 原生工具调用：无论有没有正文都要拼上协议行，orchestrator 靠它执行工具
            text = (text.rstrip() + "\n" + tool_text).strip() if text else tool_text
        elif not text and finish_reason == "content_filter":
            text = "【模型输出被安全策略拦截，请调整措辞后重试】"

        usage = data.get("usage", {})

        return {
            "ok": True,
            "text": text,
            "reasoning": reasoning,
            **parse_usage(usage),

            "provider": profile.get("provider", "openai_compatible"),
            "model": model,
            "tools_requested": tools_requested,
            "tool_calls": tool_calls_count,
            # 原始响应（便于确认是否原生调用）：content 未改写的正文 + tool_calls 数组
            "finish_reason": finish_reason,
            "text_raw": text_raw,
            "tool_calls_raw": tool_calls_raw,
            "error": "",
        }

    def _parse_openai_compatible(self, data: dict[str, Any]) -> tuple[str, str, str]:
        """解析 OpenAI-compatible 响应，返回 (text, finish_reason, tool_text)。

        - text 仅取 message.content；
        - content 为空时把 tool_calls 转成协议文本（工具调用:...）放入 tool_text；
        - reasoning_content 不在此处回填，空输出交给调用方决定是否重发。
        """
        text = ""
        finish_reason = ""
        tool_text = ""
        if "choices" in data:
            choices = data.get("choices") or []
            choice = choices[0] if choices else {}
            message = choice.get("message", {}) if isinstance(choice, dict) else {}
            finish_reason = str(choice.get("finish_reason") or "")
            text = message.get("content") or ""
            # 不论 content 是否为空，都转换 tool_calls：
            # 很多模型（astra 等）会先说一句话再调用工具，只在空 content 时转会丢调用
            tool_text = self._format_tool_calls(message.get("tool_calls"))
        elif "text" in data:
            text = data["text"]
        else:
            text = str(data)
        return text, finish_reason, tool_text

    @staticmethod
    def _format_tool_calls(tool_calls: Any) -> str:
        """OpenAI tool_calls -> 协议文本「工具调用:name|arg...」，兼容上游语法解析。"""
        if not tool_calls:
            return ""

        shell_names = {"shell", "run-shell", "command"}
        lines = []
        for tc in tool_calls:
            if not isinstance(tc, dict):
                continue
            fn = tc.get("function") or {}
            name = str(fn.get("name") or "").strip()
            if not name:
                continue
            args = fn.get("arguments")
            if name.lower() in shell_names:
                command = ProviderClient._extract_shell_command(args)
                lines.append(f"工具调用:shell|{command}")
            else:
                args_text = ProviderClient._flatten_tool_arguments(args)
                lines.append(f"工具调用:{name}|{args_text}" if args_text else f"工具调用:{name}")
        return "\n".join(lines)

    @staticmethod
    def _flatten_tool_arguments(arguments: Any) -> str:
        """JSON 对象/数组/字符串 参数 -> 以 | 分隔的协议参数串。"""
        if isinstance(arguments, dict):
            return "|".join(str(v) for v in arguments.values() if str(v).strip())
        if isinstance(arguments, str):
            text = arguments.strip()
            if text.startswith("{") or text.startswith("["):
                try:
                    return ProviderClient._flatten_tool_arguments(json.loads(text))
                except Exception:
                    return text
            return text
        if isinstance(arguments, list):
            return "|".join(str(a) for a in arguments if str(a).strip())
        return str(arguments or "")

    @staticmethod
    def _extract_shell_command(arguments: Any) -> str:
        """shell 工具参数：优先取 command 字段，其余场景取第一个非空值。"""
        if isinstance(arguments, dict):
            command = str(arguments.get("command") or "").strip()
            if command:
                return command
            for value in arguments.values():
                if str(value).strip():
                    return str(value).strip()
            return ""
        if isinstance(arguments, str):
            text = arguments.strip()
            if text.startswith("{") or text.startswith("["):
                try:
                    return ProviderClient._extract_shell_command(json.loads(text))
                except Exception:
                    return text
            return text
        if isinstance(arguments, list):
            return "|".join(str(a) for a in arguments if str(a).strip())
        return str(arguments or "")

    def _call_ollama(
        self,
        profile: dict[str, Any],
        messages: list[dict[str, str]],
        params: dict[str, str],
    ) -> dict[str, Any]:
        api_url = profile["api_url"]
        method = profile.get("method", "POST").upper()
        model = profile["model"]

        body = self._merge_params(profile, params)
        body.update({
            "model": model,
            "messages": [self._to_ollama_message(m) for m in messages],
        })

        headers = self._base_headers(profile)
        response = self._request(method, api_url, headers, body)
        data = response.json()

        if "message" in data:
            msg = data["message"]
            reasoning = str(msg.get("reasoning_content", "") or msg.get("thinking", "") or "").strip()
            text = msg.get("content", "")
            if not text:
                text = reasoning
        elif "response" in data:
            text = data.get("response", "")
            reasoning = ""
        elif "text" in data:
            text = data.get("text", "")
            reasoning = ""
        else:
            text = str(data)
            reasoning = ""

        return {
            "ok": True,
            "text": text,
            "reasoning": reasoning,
            # Ollama 没有前缀缓存概念 → cached=0、miss=prompt
            **parse_usage(
                {},
                prompt_fallback=_parse_int(data.get("prompt_eval_count", 0)),
                completion_fallback=_parse_int(data.get("eval_count", 0)),
            ),
            "provider": profile.get("provider", "ollama"),
            "model": model,
            "error": "",
        }

    @staticmethod
    def _to_ollama_message(msg: dict[str, Any]) -> dict[str, Any]:
        """OpenAI 多模态 content 数组 -> Ollama 的 {content, images} 消息格式。"""
        content = msg.get("content")
        if not isinstance(content, list):
            return msg

        text_parts = []
        images: list[str] = []
        for part in content:
            if not isinstance(part, dict):
                continue
            if part.get("type") == "text":
                text_parts.append(str(part.get("text") or ""))
            elif part.get("type") == "image_url":
                url = (part.get("image_url") or {}).get("url", "")
                if url:
                    if url.startswith("data:") and ";base64," in url:
                        images.append(url.split(";base64,", 1)[1])
                    else:
                        images.append(url)

        out = {"role": msg.get("role", "user"), "content": "".join(text_parts)}
        if images:
            out["images"] = images
        return out

    def _request(
        self, method: str, url: str, headers: dict[str, str], body: dict[str, Any],
        *, proxy_url: str = "",
    ) -> requests.Response:
        """发请求，带分级重试。

        - 4xx：不重试（参数/权限问题，重试无意义），抛 ProviderHTTPError 并带响应体
        - 5xx：重试 3 次，固定 3 秒间隔
        - 连接/DNS/超时：重试 4 次，指数退避 1→3→9 秒（DNS 抖动通常持续几秒，
          固定 3 秒三次只有 6 秒窗口，容易整段落在故障里）
        """
        last_exc: Exception | None = None
        max_attempts = 4
        http_delays = [3, 3, 3]        # 5xx
        net_delays = [1, 3, 9]         # 连接 / DNS / 超时

        transport = {"proxies": {"https": proxy_url}, "allow_redirects": False} if proxy_url else {}
        if proxy_url and not url.lower().startswith("https://"):
            raise ValueError("proxy_url requires an HTTPS model endpoint")

        for attempt in range(max_attempts):
            net_error = False
            try:
                if method == "GET":
                    response = requests.get(
                        url,
                        headers=headers,
                        json=body,
                        timeout=config.REQUEST_TIMEOUT_SECONDS,
                        **transport,
                    )
                else:
                    response = requests.post(
                        url,
                        headers=headers,
                        json=body,
                        timeout=config.REQUEST_TIMEOUT_SECONDS,
                        **transport,
                    )

                if response.status_code < 500:
                    if response.status_code >= 400:
                        # 4xx 是参数/权限问题，重试也没用；把响应体原样带出去，
                        # 否则调用方只能看到 "400 Client Error: Bad Request"。
                        raise ProviderHTTPError(
                            f"HTTP {response.status_code}: {response.text[:1000]}"
                        )
                    return response

                debug_log(
                    f"model provider returned {response.status_code}, "
                    f"attempt {attempt + 1}/{max_attempts}"
                )
                last_exc = RuntimeError(
                    f"{response.status_code} {response.text[:1000]}"
                )

            except ProviderHTTPError:
                raise
            except requests.exceptions.RequestException as exc:
                # 连接失败 / DNS 解析失败 / 超时：退避拉长
                net_error = True
                last_exc = exc
                debug_log(
                    f"model request network error, attempt {attempt + 1}/{max_attempts}: {exc}"
                )
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                debug_log(
                    f"model request exception, attempt {attempt + 1}/{max_attempts}: {exc}"
                )

            if attempt < max_attempts - 1:
                delays = net_delays if net_error else http_delays
                time.sleep(delays[min(attempt, len(delays) - 1)])

        raise RuntimeError(str(last_exc) if last_exc else "model request failed")


class ProviderHTTPError(RuntimeError):
    """上游返回 4xx：消息里带响应体，便于上层把原因回给模型。"""


provider_client = ProviderClient()
