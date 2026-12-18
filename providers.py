# providers.py
import json
import httpx
from typing import AsyncGenerator, Dict, Any

def build_provider_request(
    provider_name: str,
    base_url: str,
    api_key: str,
    model_name: str,
    messages: list[dict],
    stream: bool = True,
    **kwargs
) -> tuple[str, dict, dict]:
    """
    Normalizes outgoing requests for OpenRouter, Ollama Cloud, Gemini (OpenAI-compat or native),
    and standard OpenAI-compatible servers.
    """
    name = (provider_name or "").lower()
    base = base_url.rstrip("/")
    headers = {
        "Content-Type": "application/json",
        "HTTP-Referer": "http://localhost:59056",
        "X-Title": "Mimir Engine",
    }

    # --- Gemini Native REST (if using generativelanguage.googleapis.com) ---
    if "gemini" in name or "generativelanguage.googleapis.com" in base:
        # Native Gemini uses x-goog-api-key or ?key=
        endpoint = "streamGenerateContent?alt=sse" if stream else "generateContent"
        url = f"{base}/models/{model_name}:{endpoint}"
        headers["x-goog-api-key"] = api_key

        system_parts = []
        contents = []
        for m in messages:
            role = m.get("role", "user")
            text = m.get("content", "")
            if role == "system":
                system_parts.append({"text": text})
            else:
                contents.append({
                    "role": "model" if role == "assistant" else "user",
                    "parts": [{"text": text}]
                })

        body: Dict[str, Any] = {"contents": contents}
        if system_parts:
            body["systemInstruction"] = {"parts": system_parts}
        return url, headers, body

    # --- Ollama Cloud / Native Ollama ---
    if "ollama" in name and not base.endswith("/v1"):
        url = f"{base}/api/chat"
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        body = {
            "model": model_name,
            "messages": messages,
            "stream": stream,
        }
        return url, headers, body

    # --- OpenRouter & Standard OpenAI-Compatible ---
    if base.endswith("/chat/completions"):
        url = base
    elif base.endswith("/v1"):
        url = f"{base}/chat/completions"
    else:
        url = f"{base}/v1/chat/completions"

    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    body = {
        "model": model_name,
        "messages": messages,
        "stream": stream,
        **kwargs,
    }
    return url, headers, body


async def stream_provider_response(
    http_client: httpx.AsyncClient,
    provider_name: str,
    url: str,
    headers: dict,
    body: dict,
) -> AsyncGenerator[str, None]:
    """
    Streams normalized text deltas (strings) from any supported provider.
    Raises httpx.HTTPStatusError on 4xx/5xx so the caller can retry or fall back.
    """
    name = (provider_name or "").lower()
    is_gemini = "gemini" in name or "generativelanguage.googleapis.com" in url
    is_ollama_native = "/api/chat" in url

    async with http_client.stream("POST", url, json=body, headers=headers) as resp:
        if resp.status_code >= 400:
            err_bytes = await resp.aread()
            raise RuntimeError(f"HTTP {resp.status_code}: {err_bytes.decode('utf-8', errors='ignore')}")

        async for line in resp.aiter_lines():
            line = line.strip()
            if not line:
                continue

            if is_ollama_native:
                try:
                    data = json.loads(line)
                    delta = data.get("message", {}).get("content", "")
                    if delta:
                        yield delta
                except json.JSONDecodeError:
                    continue
            else:
                if not line.startswith("data: ") or line == "data: [DONE]":
                    continue
                try:
                    data = json.loads(line[6:])
                    if is_gemini:
                        parts = data.get("candidates", [{}])[0].get("content", {}).get("parts", [])
                        for p in parts:
                            if "text" in p:
                                yield p["text"]
                    else:
                        delta = data.get("choices", [{}])[0].get("delta", {}).get("content", "")
                        if delta:
                            yield delta
                except json.JSONDecodeError:
                    continue
