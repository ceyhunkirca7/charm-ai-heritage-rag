"""
check_llm_providers.py — Sends one short question to every entry of the LLM fallback chain.

Use it after adding or changing API keys in .env, to see that each provider answers, how fast,
and that only the answer (no reasoning text) comes back. Each entry is asked directly, without
falling back, and uses a few hundred tokens of the provider's quota.

Run from the project root:
    python scripts/check_llm_providers.py
"""
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))
from dotenv import load_dotenv

load_dotenv()
import llm_providers

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

MESSAGES = [
    {"role": "system", "content": "Answer in one short sentence."},
    {"role": "user", "content": "What is the capital of Turkey?"},
]


def check(provider, model):
    started = time.perf_counter()
    first_piece = None
    pieces = []
    stream = provider.client.chat.completions.create(
        model=provider.model_ids[model], messages=MESSAGES, temperature=0.0, stream=True,
        **provider.extra_kwargs)
    try:
        for chunk in stream:
            if not chunk.choices:
                continue
            piece = getattr(chunk.choices[0].delta, "content", None)
            if piece:
                if first_piece is None:
                    first_piece = time.perf_counter() - started
                pieces.append(piece)
    finally:
        stream.close()
    return "".join(pieces).strip(), first_piece, time.perf_counter() - started


def main():
    providers = llm_providers.providers_from_env()
    chain = llm_providers.parse_chain(
        os.getenv("LLM_FALLBACK_CHAIN", llm_providers.DEFAULT_FALLBACK_CHAIN), providers)
    missing = sorted({"cloudflare", "groq"} - set(providers))
    if missing:
        print(f"Not configured in .env (left out of the chain): {', '.join(missing)}")
    if not chain:
        print("No provider is configured.")
        return 1

    failed = 0
    for provider, model in [(providers[name], model) for name, model in chain]:
        label = f"{provider.name}/{model}"
        try:
            answer, first_piece, total = check(provider, model)
        except Exception as exc:
            failed += 1
            status = getattr(exc, "status_code", None)
            print(f"FAIL  {label}: {f'HTTP {status}' if status else type(exc).__name__}: {str(exc)[:300]}")
            continue
        if not answer:
            failed += 1
            print(f"FAIL  {label}: empty answer")
            continue
        print(f"OK    {label}: first piece {first_piece:.2f} s, done {total:.2f} s, "
              f"{len(answer)} chars: {answer[:120]!r}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
