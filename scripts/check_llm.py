# scripts/check_llm.py
"""Check the LLM settings in .env with one tiny real request (Ticket 11).

Run by hand, from the flashquery/ folder:

    python scripts/check_llm.py

1. Lists the models your key can use (to choose LLM_MODEL).
2. If LLM_MODEL is set, sends one tiny message and prints the model that
   answered, tokens, time, retries and your rate-limit headers.

Uses one request (plus the free model list) of your quota. Never prints the
API key. Not part of the test suite, so CI never needs a key.
"""

import sys

from src.core.config import config
from src.llm.client import LLMError, make_client


def main() -> int:
    try:
        client = make_client(require_model=False)
    except LLMError as exc:
        print(f"Settings problem: {exc}")
        return 1

    print(f"Provider : {client.provider}")
    print(f"Address  : {client.base_url}")
    print(f"Key      : {'set' if config.llm_api_key else 'not set'}")
    print(f"Model    : {client.model or '(LLM_MODEL not set)'}")
    print()

    try:
        models = client.list_models()
    except LLMError as exc:
        print(f"Could not list models ({exc.kind}): {exc}")
        models = []
    if models:
        print(f"Models available to this key ({len(models)}):")
        for name in models:
            marker = "  <- LLM_MODEL" if name == client.model else ""
            print(f"  {name}{marker}")
        print()

    if not client.model:
        print("Set LLM_MODEL in .env to one of the models above, then run this again.")
        return 1
    if models and client.model not in models:
        print(f"Warning: LLM_MODEL '{client.model}' is not in the list above.")

    print("Sending one test message...")
    try:
        reply = client.complete([
            {"role": "user", "content": "Reply with exactly the word OK."},
        ])
    except LLMError as exc:
        print(f"FAILED ({exc.kind}): {exc}")
        return 1

    print(f"Reply         : {reply.text.strip()[:200]!r}")
    print(f"Answered by   : {reply.model}")
    print(f"Finish reason : {reply.finish_reason}" + ("  (CUT OFF)" if reply.truncated else ""))
    reasoning = f" (of which reasoning: {reply.reasoning_tokens})" if reply.reasoning_tokens else ""
    print(f"Tokens        : {reply.input_tokens} in, {reply.output_tokens} out{reasoning}")
    print(f"Time          : {reply.latency_s:.2f} s (+ {reply.wait_s:.2f} s waiting, "
          f"{reply.retries} retries)")
    print(f"Settings sent : {reply.settings}")
    if reply.rate_limits:
        print("Rate limits   :")
        for name, value in sorted(reply.rate_limits.items()):
            print(f"  {name}: {value}")
    print()
    print("OK: the LLM settings work.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
