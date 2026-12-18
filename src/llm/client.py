# src/llm/client.py
"""LLM client (Ticket 11): send chat messages, get the reply plus evidence.

The ONLY module in FlashQuery that talks to the internet. It doesn't decide
what to ask (prompt: Ticket 12) or judge the answer (output checker:
Ticket 13); it delivers messages and returns an LLMResponse.

Speaks the OpenAI-compatible chat format, which Groq, OpenAI, OpenRouter,
Ollama and many other providers accept:

    POST {base_url}/chat/completions
    {"model": ..., "messages": [{"role": "user", "content": ...}], ...}

Why our own small client instead of a library such as litellm:
  - We do retries ourselves, so time spent waiting on rate limits is
    measured and kept apart from the real cost of a call (RQ4).
  - Fewer third-party packages in the process that holds the keys.
  - Every line can be read and explained.

The API key only ever goes into the Authorization header. It is never
logged, never stored in a result and never put into an error message.
"""

import time
from typing import Any, Callable, Dict, List, Optional, Protocol

import requests

from src.core.config import Config, config
from src.core.models import LLMResponse

# Preset addresses for LLM_PROVIDER. Any other OpenAI-compatible provider:
# LLM_PROVIDER=custom plus LLM_BASE_URL.
PROVIDER_BASE_URLS = {
    "groq": "https://api.groq.com/openai/v1",
    "openai": "https://api.openai.com/v1",
    "openrouter": "https://openrouter.ai/api/v1",
    "ollama": "http://localhost:11434/v1",  # local, no key needed
}
# Presets that refuse requests without a key (custom/local ones may not need one).
PROVIDERS_NEEDING_KEY = {"groq", "openai", "openrouter"}

# Longest single pause we'll take before retrying. If the provider asks for
# more (e.g. the DAILY limit is used up), waiting won't help: fail at once
# with retry_after_s set, so a caller can stop cleanly and resume later.
MAX_WAIT_S = 60.0
# Pause before retry n (no retry-after header): 1 s, 2 s, 4 s, ...
BACKOFF_BASE_S = 1.0

# Optional request settings -> the .env setting that controls each one
# (used to say which setting to remove when a provider rejects it).
_OPTIONAL_SETTINGS = {
    "temperature": "LLM_TEMPERATURE",
    "seed": "LLM_SEED",
    "reasoning_effort": "LLM_REASONING_EFFORT",
}
_MAX_ERROR_DETAIL = 300  # characters of the provider's error message to keep


class LLMError(RuntimeError):
    """The LLM call failed (after any retries).

    kind tells the caller what to do about it:
      config       settings missing or wrong (fix .env)
      auth         the provider rejected the API key
      rate_limit   too many requests (retry_after_s = how long to wait, if known)
      timeout      no reply in time
      connection   provider unreachable (network, wrong address, Ollama not running)
      bad_request  the provider rejected the request (wrong model, unsupported setting)
      http         other provider error (5xx after retries, unexpected status)
      bad_response the reply wasn't in the expected format
    """

    def __init__(self, kind: str, message: str, status: Optional[int] = None,
                 retry_after_s: Optional[float] = None):
        super().__init__(message)
        self.kind = kind
        self.status = status
        self.retry_after_s = retry_after_s


class ChatClient(Protocol):
    """What the rest of FlashQuery relies on. The real client and the fake
    (src/llm/fake.py) both provide it, so tests never touch the network."""

    def complete(self, messages: List[Dict[str, str]], *,
                 seed: Optional[int] = None) -> LLMResponse: ...


class OpenAICompatibleClient:
    """Client for any provider that accepts the OpenAI chat format."""

    def __init__(
        self,
        *,
        base_url: str,
        model: str,
        api_key: str = "",
        provider: str = "custom",
        max_tokens: int = 4096,
        temperature: Optional[float] = None,
        seed: Optional[int] = None,
        reasoning_effort: Optional[str] = None,
        timeout_s: float = 60.0,
        max_retries: int = 3,
        session: Any = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.perf_counter,
    ):
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.provider = provider
        self.max_tokens = max_tokens
        self.temperature = temperature
        self.seed = seed
        self.reasoning_effort = reasoning_effort or None
        self.timeout_s = timeout_s
        self.max_retries = max_retries
        self._api_key = api_key
        # Injected so tests can use a fake network and a fake clock.
        self._session = session if session is not None else requests.Session()
        self._sleep = sleep
        self._clock = clock

    def __repr__(self) -> str:  # never show the key
        return f"OpenAICompatibleClient(provider={self.provider!r}, model={self.model!r})"

    # ----------------------------------------------------------------
    # Public
    # ----------------------------------------------------------------

    def complete(self, messages: List[Dict[str, str]], *,
                 seed: Optional[int] = None) -> LLMResponse:
        """Send `messages` and return the reply.

        `seed` overrides LLM_SEED for this call. The agent loop uses it to
        give every attempt its own seed: same prompt + same seed would give
        the same answer, which would make "retry without feedback" pointless.

        Retries rate limits (honouring retry-after), timeouts, connection
        errors and 5xx errors up to max_retries times; raises LLMError if
        the call still fails.
        """
        if not messages:
            raise ValueError("messages must not be empty")

        payload = self._payload(messages, seed)
        url = f"{self.base_url}/chat/completions"
        retries = 0
        wait_s = 0.0  # pauses + failed attempts, kept OUT of latency

        while True:
            resp = None
            pause: Optional[float] = None  # None = use our own backoff
            start = self._clock()
            try:
                resp = self._session.post(url, json=payload, headers=self._headers(),
                                          timeout=self.timeout_s)
            except requests.Timeout:
                failure = LLMError("timeout", f"no reply from {self.provider} "
                                              f"within {self.timeout_s:g} s")
            except requests.ConnectionError:
                failure = LLMError("connection", f"could not reach {self.base_url} "
                                                 f"(network down, wrong LLM_BASE_URL, "
                                                 f"or the local server isn't running)")
            elapsed = self._clock() - start  # each request is timed exactly once

            if resp is not None:
                status = resp.status_code
                if status == 200:
                    return self._parse(resp, payload, elapsed, wait_s, retries)
                if status in (401, 403):
                    raise LLMError("auth", f"{self.provider} rejected LLM_API_KEY "
                                           f"(HTTP {status}). Check the key in .env.", status)
                if status == 429:
                    pause = _retry_after(resp)
                    if pause is not None and pause > MAX_WAIT_S:
                        raise LLMError(
                            "rate_limit",
                            f"{self.provider} rate limit reached; it asks to wait "
                            f"{pause:.0f} s (probably a daily limit). Try again later.",
                            status, retry_after_s=pause)
                    failure = LLMError("rate_limit", f"{self.provider} rate limit reached "
                                                     f"(still limited after {retries} retries)",
                                       status, retry_after_s=pause)
                elif status >= 500:
                    failure = LLMError("http", f"{self.provider} server error (HTTP {status})",
                                       status)
                elif status in (400, 404, 422):
                    raise LLMError("bad_request", self._bad_request_message(resp, payload),
                                   status)
                else:
                    raise LLMError("http", f"unexpected reply from {self.provider} "
                                           f"(HTTP {status})", status)

            # Only retryable failures get here: the failed attempt counts as waiting.
            wait_s += elapsed
            if retries >= self.max_retries:
                raise failure
            if pause is None:
                pause = min(BACKOFF_BASE_S * 2 ** retries, MAX_WAIT_S)
            self._sleep(pause)
            wait_s += pause
            retries += 1

    def list_models(self) -> List[str]:
        """Model IDs the provider offers to this key (GET {base_url}/models).
        Used by scripts/check_llm.py to choose LLM_MODEL."""
        try:
            resp = self._session.get(f"{self.base_url}/models", headers=self._headers(),
                                     timeout=self.timeout_s)
        except requests.Timeout as exc:
            raise LLMError("timeout", f"no reply from {self.provider}") from exc
        except requests.ConnectionError as exc:
            raise LLMError("connection", f"could not reach {self.base_url}") from exc
        if resp.status_code in (401, 403):
            raise LLMError("auth", f"{self.provider} rejected LLM_API_KEY "
                                   f"(HTTP {resp.status_code})", resp.status_code)
        if resp.status_code != 200:
            raise LLMError("http", f"could not list models (HTTP {resp.status_code})",
                           resp.status_code)
        try:
            data = resp.json().get("data", [])
            return sorted(str(m["id"]) for m in data)
        except (ValueError, AttributeError, KeyError, TypeError) as exc:
            raise LLMError("bad_response", "the model list wasn't in the expected "
                                           "format") from exc

    # ----------------------------------------------------------------
    # Internals
    # ----------------------------------------------------------------

    def _headers(self) -> Dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        return headers

    def _payload(self, messages: List[Dict[str, str]], seed: Optional[int]) -> Dict[str, Any]:
        """Core fields always; optional settings only when set (some models
        reject e.g. temperature, so "not set" must mean "not sent")."""
        payload: Dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "max_tokens": self.max_tokens,
        }
        if self.temperature is not None:
            payload["temperature"] = self.temperature
        seed = seed if seed is not None else self.seed
        if seed is not None:
            payload["seed"] = seed
        if self.reasoning_effort:
            payload["reasoning_effort"] = self.reasoning_effort
        return payload

    def _parse(self, resp: Any, payload: Dict[str, Any], latency_s: float,
               wait_s: float, retries: int) -> LLMResponse:
        try:
            data = resp.json()
        except ValueError as exc:
            raise LLMError("bad_response", f"{self.provider} replied with something "
                                           f"that isn't JSON") from exc
        choices = data.get("choices") if isinstance(data, dict) else None
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise LLMError("bad_response", f"{self.provider}'s reply has no choices")

        message = choices[0].get("message") or {}
        text = message.get("content")
        if text is None:
            # e.g. a reasoning model used every token on thinking: the
            # finish_reason ("length") says why; the caller sees text == "".
            text = ""
        if not isinstance(text, str):
            raise LLMError("bad_response", f"{self.provider}'s reply text isn't a string")

        usage = data.get("usage") or {}
        details = usage.get("completion_tokens_details") or {}
        return LLMResponse(
            text=text,
            model=str(data.get("model") or self.model),
            provider=self.provider,
            input_tokens=usage.get("prompt_tokens"),
            output_tokens=usage.get("completion_tokens"),
            latency_s=latency_s,
            wait_s=wait_s,
            retries=retries,
            finish_reason=choices[0].get("finish_reason"),
            reasoning_tokens=details.get("reasoning_tokens"),
            settings={k: payload[k] for k in ("max_tokens", *_OPTIONAL_SETTINGS)
                      if k in payload},
            rate_limits={k.lower(): v for k, v in resp.headers.items()
                         if k.lower().startswith("x-ratelimit-")},
        )

    def _bad_request_message(self, resp: Any, payload: Dict[str, Any]) -> str:
        """The provider's own explanation, plus a hint if it names one of
        the optional settings we sent."""
        detail = ""
        try:
            body = resp.json()
            error = body.get("error") if isinstance(body, dict) else None
            detail = error.get("message", "") if isinstance(error, dict) else str(error or "")
        except ValueError:
            detail = getattr(resp, "text", "") or ""
        detail = " ".join(str(detail).split())[:_MAX_ERROR_DETAIL]
        if self._api_key:  # never echo the key, even if the provider did
            detail = detail.replace(self._api_key, "***")

        message = f"{self.provider} rejected the request (HTTP {resp.status_code})"
        if detail:
            message += f": {detail}"
        lowered = detail.lower()
        for setting, env_name in _OPTIONAL_SETTINGS.items():
            if setting in payload and setting in lowered:
                message += (f". This model may not support `{setting}`: "
                            f"leave {env_name} empty in .env")
                break
        else:
            if "model" in lowered:
                message += ". Check LLM_MODEL (scripts/check_llm.py lists the models)"
        return message


def _retry_after(resp: Any) -> Optional[float]:
    """Seconds from the retry-after header, if present and a number."""
    value = resp.headers.get("retry-after")
    try:
        return max(0.0, float(value)) if value is not None else None
    except ValueError:
        return None  # e.g. an HTTP date; fall back to our own backoff


def make_client(cfg: Optional[Config] = None, *, require_model: bool = True) -> OpenAICompatibleClient:
    """Build the client from .env settings, with clear errors for missing ones."""
    cfg = cfg or config
    provider = cfg.llm_provider or "groq"
    base_url = cfg.llm_base_url or PROVIDER_BASE_URLS.get(provider)
    if not base_url:
        raise LLMError("config", f"unknown LLM_PROVIDER '{provider}'. Use one of "
                                 f"{', '.join(sorted(PROVIDER_BASE_URLS))}, or set "
                                 f"LLM_BASE_URL for another OpenAI-compatible provider.")
    if provider in PROVIDERS_NEEDING_KEY and not cfg.llm_base_url and not cfg.llm_api_key:
        raise LLMError("config", f"LLM_API_KEY is not set. Add your {provider} key to .env.")
    if require_model and not cfg.llm_model:
        raise LLMError("config", "LLM_MODEL is not set. Run `python scripts/check_llm.py` "
                                 "to list the available models, then set it in .env.")
    return OpenAICompatibleClient(
        base_url=base_url,
        model=cfg.llm_model,
        api_key=cfg.llm_api_key,
        provider=provider,
        max_tokens=cfg.llm_max_tokens,
        temperature=cfg.llm_temperature,
        seed=cfg.llm_seed,
        reasoning_effort=cfg.llm_reasoning_effort or None,
        timeout_s=cfg.llm_timeout_s,
        max_retries=cfg.llm_max_retries,
    )
