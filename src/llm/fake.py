# src/llm/fake.py
"""A scripted stand-in for the LLM client (Ticket 11).

Returns prepared replies in order and records every request it receives,
so tests can check exactly what would have been sent (for example: after a
rejection, did the next prompt include the reason code?). Never touches the
network, so the test suite and CI never need an API key or spend quota.
"""

import copy
from typing import Dict, List, Optional, Sequence, Union

from src.core.models import LLMResponse


class FakeLLMClient:
    """Same interface as OpenAICompatibleClient.complete().

    replies: each item is either the reply text, or an exception to raise
    for that call (e.g. LLMError("rate_limit", ...)) to test error paths.
    """

    def __init__(self, replies: Sequence[Union[str, Exception]], *,
                 model: str = "fake-model", provider: str = "fake"):
        self._replies = list(replies)
        self.model = model
        self.provider = provider
        # One entry per call: {"messages": [...], "seed": ...}. Deep-copied,
        # so later changes by the caller don't rewrite history.
        self.calls: List[Dict] = []

    def complete(self, messages: List[Dict[str, str]], *,
                 seed: Optional[int] = None) -> LLMResponse:
        if not messages:
            raise ValueError("messages must not be empty")
        self.calls.append({"messages": copy.deepcopy(messages), "seed": seed})
        if not self._replies:
            raise AssertionError(f"FakeLLMClient ran out of replies after "
                                 f"{len(self.calls) - 1} call(s)")
        reply = self._replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        prompt_chars = sum(len(m.get("content", "")) for m in messages)
        return LLMResponse(
            text=reply,
            model=self.model,
            provider=self.provider,
            # Rough, deterministic stand-ins (~4 characters per token).
            input_tokens=prompt_chars // 4,
            output_tokens=len(reply) // 4,
            latency_s=0.0,
            finish_reason="stop",
            settings={"seed": seed} if seed is not None else {},
        )
