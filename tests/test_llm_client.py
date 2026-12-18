# tests/test_llm_client.py
"""Ticket 11: the LLM client. No test here touches the network: the client
gets a fake session (scripted HTTP replies) and a fake clock."""

import itertools
import json

import pytest
import requests
from requests.structures import CaseInsensitiveDict

from src.core.config import Config
from src.llm.client import (
    MAX_WAIT_S,
    PROVIDER_BASE_URLS,
    LLMError,
    OpenAICompatibleClient,
    make_client,
)
from src.llm.fake import FakeLLMClient

KEY = "gsk_test_secret_key_123"
MESSAGES = [{"role": "user", "content": "Suggest an index."}]


# ------------------------------------------------------------
# Fakes: scripted HTTP replies, a fake clock, recorded sleeps
# ------------------------------------------------------------

class _Resp:
    def __init__(self, status=200, body=None, headers=None, text=None):
        self.status_code = status
        self._body = body
        self.headers = CaseInsensitiveDict(headers or {})
        self.text = text if text is not None else json.dumps(body)

    def json(self):
        if self._body is None:
            raise ValueError("not JSON")
        return self._body


class _Session:
    """Returns (or raises) the scripted outcomes in order; records requests."""

    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.requests = []

    def _next(self, method, url, json=None, headers=None, timeout=None):
        self.requests.append({"method": method, "url": url, "json": json,
                              "headers": headers, "timeout": timeout})
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    def post(self, url, json=None, headers=None, timeout=None):
        return self._next("POST", url, json, headers, timeout)

    def get(self, url, headers=None, timeout=None):
        return self._next("GET", url, None, headers, timeout)


def _ok(content="{\"sql\": \"CREATE INDEX ...\"}", finish="stop", **extra):
    body = {
        "model": "openai/gpt-oss-120b",
        "choices": [{"message": {"role": "assistant", "content": content},
                     "finish_reason": finish}],
        "usage": {"prompt_tokens": 120, "completion_tokens": 45},
    }
    body.update(extra)
    return _Resp(200, body, headers={"x-ratelimit-remaining-tokens": "7500",
                                     "x-request-id": "abc"})


def _client(session, **kwargs):
    sleeps = []
    ticks = itertools.count(start=0, step=0.5)  # every clock read = +0.5 s
    settings = dict(base_url="https://api.example.test/v1/", model="openai/gpt-oss-120b",
                    api_key=KEY, provider="groq", max_retries=3)
    settings.update(kwargs)
    client = OpenAICompatibleClient(session=session, sleep=sleeps.append,
                                    clock=lambda: next(ticks), **settings)
    return client, sleeps


# ------------------------------------------------------------
# Successful calls
# ------------------------------------------------------------

def test_success_reads_reply_and_evidence():
    session = _Session(_ok())
    client, sleeps = _client(session, temperature=0.7, reasoning_effort="medium")

    reply = client.complete(MESSAGES)

    sent = session.requests[0]
    assert sent["url"] == "https://api.example.test/v1/chat/completions"  # trailing / handled
    assert sent["headers"]["Authorization"] == f"Bearer {KEY}"
    assert sent["json"] == {"model": "openai/gpt-oss-120b", "messages": MESSAGES,
                            "max_tokens": 4096, "temperature": 0.7,
                            "reasoning_effort": "medium"}
    assert reply.text == "{\"sql\": \"CREATE INDEX ...\"}"
    assert reply.model == "openai/gpt-oss-120b"
    assert reply.provider == "groq"
    assert (reply.input_tokens, reply.output_tokens) == (120, 45)
    assert reply.latency_s == 0.5 and reply.wait_s == 0.0 and reply.retries == 0
    assert reply.finish_reason == "stop" and not reply.truncated
    assert reply.settings == {"max_tokens": 4096, "temperature": 0.7,
                              "reasoning_effort": "medium"}
    assert reply.rate_limits == {"x-ratelimit-remaining-tokens": "7500"}
    assert sleeps == []


def test_optional_settings_are_only_sent_when_set():
    session = _Session(_ok(), _ok())
    client, _ = _client(session, temperature=None, seed=None, reasoning_effort=None)

    client.complete(MESSAGES)
    client.complete(MESSAGES, seed=42)  # per-call seed (the agent loop uses this)

    assert set(session.requests[0]["json"]) == {"model", "messages", "max_tokens"}
    assert session.requests[1]["json"]["seed"] == 42


def test_per_call_seed_overrides_configured_seed():
    session = _Session(_ok(), _ok())
    client, _ = _client(session, seed=7)

    client.complete(MESSAGES)
    reply = client.complete(MESSAGES, seed=8)

    assert session.requests[0]["json"]["seed"] == 7
    assert session.requests[1]["json"]["seed"] == 8
    assert reply.settings["seed"] == 8


def test_no_key_means_no_authorization_header():
    session = _Session(_ok())
    client, _ = _client(session, api_key="", provider="ollama")
    client.complete(MESSAGES)
    assert "Authorization" not in session.requests[0]["headers"]


def test_truncated_reply_with_no_text():
    # A reasoning model that spent every token thinking: no content at all.
    session = _Session(_ok(content=None, finish="length"))
    client, _ = _client(session)
    reply = client.complete(MESSAGES)
    assert reply.text == ""
    assert reply.truncated


def test_reasoning_tokens_are_recorded():
    session = _Session(_ok(usage={"prompt_tokens": 100, "completion_tokens": 300,
                                  "completion_tokens_details": {"reasoning_tokens": 250}}))
    client, _ = _client(session)
    reply = client.complete(MESSAGES)
    assert reply.output_tokens == 300
    assert reply.reasoning_tokens == 250


def test_empty_messages_rejected():
    client, _ = _client(_Session())
    with pytest.raises(ValueError):
        client.complete([])


# ------------------------------------------------------------
# Rate limits: wait, retry, and keep the wait OUT of latency
# ------------------------------------------------------------

def test_rate_limit_then_success_waits_retry_after():
    session = _Session(_Resp(429, {"error": {"message": "slow down"}},
                             headers={"retry-after": "2"}),
                       _ok())
    client, sleeps = _client(session)

    reply = client.complete(MESSAGES)

    assert sleeps == [2.0]
    assert reply.retries == 1
    # 0.5 s for the refused request + 2 s pause; the successful call = 0.5 s
    assert reply.wait_s == pytest.approx(2.5)
    assert reply.latency_s == pytest.approx(0.5)


def test_rate_limit_without_retry_after_uses_backoff():
    session = _Session(_Resp(429, {}), _Resp(429, {}), _ok())
    client, sleeps = _client(session)
    reply = client.complete(MESSAGES)
    assert sleeps == [1.0, 2.0]
    assert reply.retries == 2


def test_rate_limit_that_never_clears_raises():
    session = _Session(*[_Resp(429, {}, headers={"retry-after": "1"}) for _ in range(3)])
    client, sleeps = _client(session, max_retries=2)

    with pytest.raises(LLMError) as err:
        client.complete(MESSAGES)

    assert err.value.kind == "rate_limit"
    assert err.value.status == 429
    assert sleeps == [1.0, 1.0]


def test_long_retry_after_fails_fast_so_caller_can_resume_later():
    # e.g. the DAILY limit is used up: waiting an hour inside the call is useless.
    session = _Session(_Resp(429, {}, headers={"retry-after": str(MAX_WAIT_S * 60)}))
    client, sleeps = _client(session)

    with pytest.raises(LLMError) as err:
        client.complete(MESSAGES)

    assert err.value.kind == "rate_limit"
    assert err.value.retry_after_s == MAX_WAIT_S * 60
    assert sleeps == []
    assert len(session.requests) == 1


# ------------------------------------------------------------
# Other failures
# ------------------------------------------------------------

def test_auth_error_is_not_retried_and_never_shows_the_key():
    session = _Session(_Resp(401, {"error": {"message": f"Invalid API Key {KEY}"}}))
    client, sleeps = _client(session)

    with pytest.raises(LLMError) as err:
        client.complete(MESSAGES)

    assert err.value.kind == "auth"
    assert KEY not in str(err.value)
    assert KEY not in repr(client)
    assert sleeps == []


def test_server_error_is_retried():
    session = _Session(_Resp(503, {}), _ok())
    client, sleeps = _client(session)
    reply = client.complete(MESSAGES)
    assert reply.retries == 1
    assert sleeps == [1.0]


def test_timeouts_are_retried_then_reported():
    session = _Session(*[requests.Timeout() for _ in range(4)])
    client, sleeps = _client(session, max_retries=3, timeout_s=60)

    with pytest.raises(LLMError) as err:
        client.complete(MESSAGES)

    assert err.value.kind == "timeout"
    assert sleeps == [1.0, 2.0, 4.0]
    assert session.requests[0]["timeout"] == 60


def test_connection_error():
    session = _Session(requests.ConnectionError())
    client, _ = _client(session, max_retries=0)
    with pytest.raises(LLMError) as err:
        client.complete(MESSAGES)
    assert err.value.kind == "connection"


def test_rejected_setting_names_the_env_variable_to_clear():
    body = {"error": {"message": "Unsupported parameter: 'temperature' is not "
                                 "supported with this model."}}
    session = _Session(_Resp(400, body))
    client, sleeps = _client(session, temperature=0.7)

    with pytest.raises(LLMError) as err:
        client.complete(MESSAGES)

    assert err.value.kind == "bad_request"
    assert "temperature" in str(err.value)
    assert "LLM_TEMPERATURE" in str(err.value)
    assert sleeps == []  # a bad request won't get better by retrying


def test_unknown_model_points_to_check_script():
    body = {"error": {"message": "The model `gpt-nope` does not exist"}}
    client, _ = _client(_Session(_Resp(404, body)))
    with pytest.raises(LLMError) as err:
        client.complete(MESSAGES)
    assert err.value.kind == "bad_request"
    assert "check_llm.py" in str(err.value)


def test_bad_request_message_never_echoes_the_key():
    body = {"error": {"message": f"bad header {KEY}"}}
    client, _ = _client(_Session(_Resp(400, body)))
    with pytest.raises(LLMError) as err:
        client.complete(MESSAGES)
    assert KEY not in str(err.value)


@pytest.mark.parametrize("resp", [
    _Resp(200, None, text="<html>oops</html>"),   # not JSON
    _Resp(200, {"choices": []}),                  # no choices
    _Resp(200, {"model": "x"}),                   # no choices at all
    _Resp(200, {"choices": [{"message": {"content": 42}}]}),  # text isn't a string
])
def test_malformed_replies_are_bad_response(resp):
    client, _ = _client(_Session(resp))
    with pytest.raises(LLMError) as err:
        client.complete(MESSAGES)
    assert err.value.kind == "bad_response"


def test_list_models():
    body = {"data": [{"id": "openai/gpt-oss-20b"}, {"id": "openai/gpt-oss-120b"}]}
    session = _Session(_Resp(200, body))
    client, _ = _client(session)
    assert client.list_models() == ["openai/gpt-oss-120b", "openai/gpt-oss-20b"]
    assert session.requests[0]["url"] == "https://api.example.test/v1/models"


# ------------------------------------------------------------
# make_client: settings from .env -> a client, with clear errors
# ------------------------------------------------------------

def _cfg(**kwargs):
    # Explicit values, so the developer's own .env doesn't affect the test.
    settings = dict(llm_provider="groq", llm_base_url="", llm_api_key=KEY,
                    llm_model="openai/gpt-oss-120b", llm_max_tokens=4096,
                    llm_temperature=0.7, llm_seed=None, llm_reasoning_effort="medium",
                    llm_timeout_s=30.0, llm_max_retries=2)
    settings.update(kwargs)
    return Config(**settings)


def test_make_client_uses_the_provider_preset():
    client = make_client(_cfg())
    assert client.base_url == PROVIDER_BASE_URLS["groq"]
    assert client.model == "openai/gpt-oss-120b"
    assert (client.temperature, client.reasoning_effort) == (0.7, "medium")
    assert (client.timeout_s, client.max_retries) == (30.0, 2)


def test_make_client_base_url_override():
    client = make_client(_cfg(llm_provider="custom", llm_base_url="http://my-llm:8000/v1",
                              llm_api_key=""))
    assert client.base_url == "http://my-llm:8000/v1"


def test_make_client_local_ollama_needs_no_key():
    client = make_client(_cfg(llm_provider="ollama", llm_api_key="", llm_model="qwen2.5-coder:7b"))
    assert client.base_url == PROVIDER_BASE_URLS["ollama"]


@pytest.mark.parametrize("settings, expected", [
    ({"llm_provider": "nonsense"}, "unknown LLM_PROVIDER"),
    ({"llm_api_key": ""}, "LLM_API_KEY is not set"),
    ({"llm_model": ""}, "LLM_MODEL is not set"),
])
def test_make_client_explains_missing_settings(settings, expected):
    with pytest.raises(LLMError) as err:
        make_client(_cfg(**settings))
    assert err.value.kind == "config"
    assert expected in str(err.value)


def test_make_client_without_model_for_listing():
    client = make_client(_cfg(llm_model=""), require_model=False)
    assert client.model == ""


# ------------------------------------------------------------
# The fake client (used by the M3 agent-loop tests)
# ------------------------------------------------------------

def test_fake_client_replies_in_order_and_records_requests():
    fake = FakeLLMClient(["first", "second"])
    messages = [{"role": "user", "content": "attempt 1"}]

    assert fake.complete(messages).text == "first"
    messages.append({"role": "user", "content": "attempt 2"})  # caller changes its list
    assert fake.complete(messages, seed=5).text == "second"

    assert len(fake.calls) == 2
    assert len(fake.calls[0]["messages"]) == 1  # recorded as it was at call time
    assert fake.calls[1]["seed"] == 5


def test_fake_client_raises_scripted_errors_and_runs_out():
    fake = FakeLLMClient([LLMError("rate_limit", "slow down")])
    with pytest.raises(LLMError):
        fake.complete(MESSAGES)
    with pytest.raises(AssertionError, match="ran out of replies"):
        fake.complete(MESSAGES)
