"""
llm_providers.py — Sends chat requests to the first LLM provider that can answer.

The same gpt-oss models are served by several providers, each with its own free quota. Requests
go down a fallback chain, by default:

    Cloudflare Workers AI gpt-oss-20b -> Groq gpt-oss-20b -> Groq gpt-oss-120b

When a provider says its limit is used up (HTTP 429), is down, or rejects the key, the next entry
is tried. A provider that hit a limit is skipped until the limit resets (the time the provider
reports, or 00:00 UTC for Cloudflare's daily allocation), so later questions do not wait for it.
Providers without credentials in .env are left out of the chain.

Switching only happens before the first piece of an answer is shown; an answer that breaks off
halfway is reported as an error rather than restarted on another provider.
"""
import logging
import os
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

log = logging.getLogger("charm")

GPT_OSS_20B  = "openai/gpt-oss-20b"
GPT_OSS_120B = "openai/gpt-oss-120b"

# Order in which (provider, model) pairs are tried. The model chosen in the UI moves to the front.
# Can be overridden in .env, e.g. LLM_FALLBACK_CHAIN=groq:openai/gpt-oss-20b,cloudflare:openai/gpt-oss-20b
DEFAULT_FALLBACK_CHAIN = f"cloudflare:{GPT_OSS_20B},groq:{GPT_OSS_20B},groq:{GPT_OSS_120B}"

# gpt-oss models are reasoning models: "low" keeps latency and token use down ("medium", "high")
REASONING_EFFORT = os.getenv("LLM_REASONING_EFFORT", "low")
MAX_ANSWER_TOKENS = 4096  # Cloudflare's own default is only 256 tokens, too short for an answer

# How long a provider is skipped after an error (seconds)
RATE_LIMIT_COOLDOWN = 60       # 429 without a retry-after header
CAPACITY_COOLDOWN   = 10       # Cloudflare "capacity temporarily exceeded"
AUTH_COOLDOWN       = 10 * 60  # wrong or revoked API key
OUTAGE_COOLDOWN     = 30       # 5xx, timeouts, connection errors
MAX_COOLDOWN        = 24 * 60 * 60

REQUEST_TIMEOUT = 30.0  # seconds without data before a request is given up
CONNECT_TIMEOUT = 5.0


class AllProvidersFailed(RuntimeError):
    """No provider in the chain could answer."""


@dataclass
class Provider:
    name: str
    client: object               # OpenAI-compatible client: client.chat.completions.create(...)
    model_ids: dict              # model name used in this app -> the provider's own model id
    extra_kwargs: dict = field(default_factory=dict)
    shared_limit: bool = False   # True: one quota for all models (Cloudflare); False: one per model (Groq)


def make_groq_provider(client) -> Provider:
    return Provider(
        name="groq",
        client=client,
        model_ids={GPT_OSS_20B: GPT_OSS_20B, GPT_OSS_120B: GPT_OSS_120B},
        # The reasoning text itself is not needed, only the answer
        extra_kwargs={"reasoning_effort": REASONING_EFFORT, "include_reasoning": False},
    )


def make_cloudflare_provider(client) -> Provider:
    return Provider(
        name="cloudflare",
        client=client,
        model_ids={GPT_OSS_20B: "@cf/openai/gpt-oss-20b", GPT_OSS_120B: "@cf/openai/gpt-oss-120b"},
        extra_kwargs={
            "reasoning_effort": REASONING_EFFORT,
            "max_tokens": MAX_ANSWER_TOKENS,
            # Fail at once when Cloudflare is busy instead of queueing, so the next provider answers
            "extra_body": {"options": {"rejectIfBusy": True}},
        },
        shared_limit=True,  # the 10,000 free neurons per day are shared by all models
    )


def _timeout():
    import httpx
    return httpx.Timeout(REQUEST_TIMEOUT, connect=CONNECT_TIMEOUT)


def providers_from_env() -> dict:
    """Creates a client for every provider whose credentials are set in .env."""
    providers = {}
    # The SDKs' own retries are switched off: on a rate limit they would wait (up to a minute)
    # instead of letting the next provider answer straight away.
    groq_key = os.getenv("GROQ_API_KEY")
    if groq_key:
        from groq import Groq
        providers["groq"] = make_groq_provider(Groq(api_key=groq_key, max_retries=0, timeout=_timeout()))

    account_id = os.getenv("CLOUDFLARE_ACCOUNT_ID")
    api_token = os.getenv("CLOUDFLARE_API_TOKEN")
    if account_id and api_token:
        from openai import OpenAI
        providers["cloudflare"] = make_cloudflare_provider(OpenAI(
            api_key=api_token,
            base_url=f"https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/v1",
            max_retries=0,
            timeout=_timeout(),
        ))
    return providers


def parse_chain(text: str, providers: dict) -> list:
    """'cloudflare:openai/gpt-oss-20b,groq:...' -> [(provider name, model), ...] for configured providers."""
    chain = []
    for entry in (text or "").split(","):
        entry = entry.strip()
        if not entry:
            continue
        name, _, model = entry.partition(":")
        name, model = name.strip(), model.strip()
        if name not in providers:
            continue  # not configured in .env
        if model not in providers[name].model_ids:
            log.warning("Ignoring fallback chain entry %r: %s does not serve that model", entry, name)
            continue
        if (name, model) not in chain:
            chain.append((name, model))
    return chain


def router_from_env():
    """Builds the router from .env; raises ValueError when no provider is configured."""
    providers = providers_from_env()
    chain = parse_chain(os.getenv("LLM_FALLBACK_CHAIN", DEFAULT_FALLBACK_CHAIN), providers)
    if not chain:
        raise ValueError("No LLM provider is configured. Add GROQ_API_KEY and/or "
                         "CLOUDFLARE_ACCOUNT_ID + CLOUDFLARE_API_TOKEN to your .env file.")
    log.info("Fallback chain: %s", " -> ".join(f"{name}/{model}" for name, model in chain))
    return LLMRouter(providers, chain)


def _retry_after(exc):
    """The provider's retry-after header in seconds, if it sent one."""
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None) or {}
    try:
        return float(headers.get("retry-after"))
    except (TypeError, ValueError):
        return None


def _is_connection_error(exc) -> bool:
    """Timeouts and network errors of the Groq/OpenAI SDKs (both name the class APIConnectionError)."""
    return any(cls.__name__ == "APIConnectionError" for cls in type(exc).__mro__)


def _seconds_until_utc_midnight(now: float) -> float:
    current = datetime.fromtimestamp(now, tz=timezone.utc)
    midnight = (current + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return (midnight - current).total_seconds()


def _format_wait(seconds: float) -> str:
    if seconds < 60:
        return f"{max(1, round(seconds))} s"
    minutes = round(seconds / 60)
    if minutes < 60:
        return f"{minutes} min"
    return f"{minutes // 60} h {minutes % 60} min"


class LLMRouter:
    def __init__(self, providers: dict, chain: list, clock=time.time):
        self.providers = providers
        self.chain = chain
        self.clock = clock
        self._blocked_until = {}  # cooldown key -> (time it ends, reason)
        self._lock = threading.Lock()

    # ── Chain and cooldowns ───────────────────────────────
    def _cooldown_key(self, provider: Provider, model: str, whole_provider: bool) -> str:
        return provider.name if whole_provider or provider.shared_limit else f"{provider.name}:{model}"

    def _blocked(self, provider: Provider, model: str):
        """(seconds left, reason) if this provider/model is being skipped, otherwise None."""
        now = self.clock()
        with self._lock:
            for key in (provider.name, f"{provider.name}:{model}"):
                until, reason = self._blocked_until.get(key, (0, ""))
                if until > now:
                    return until - now, reason
        return None

    def attempts(self, model: str) -> list:
        """Chain entries in the order they are tried: the requested model first, then the rest."""
        ordered = ([entry for entry in self.chain if entry[1] == model]
                   + [entry for entry in self.chain if entry[1] != model])
        return [(self.providers[name], entry_model) for name, entry_model in ordered]

    def _record_failure(self, provider: Provider, model: str, exc: Exception):
        status = getattr(exc, "status_code", None)
        message = str(exc)
        whole_provider = False
        is_cloudflare = provider.name == "cloudflare"  # Cloudflare error codes 3036 / 3040
        if status == 429:
            if "daily free allocation" in message or (is_cloudflare and "3036" in message):
                reason, cooldown = "daily limit reached", _seconds_until_utc_midnight(self.clock())
                whole_provider = True
            elif "Capacity temporarily exceeded" in message or (is_cloudflare and "3040" in message):
                reason, cooldown = "busy", CAPACITY_COOLDOWN
            else:
                reason, cooldown = "rate limit reached", _retry_after(exc) or RATE_LIMIT_COOLDOWN
        elif status in (401, 403):
            reason, cooldown, whole_provider = "API key rejected, check .env", AUTH_COOLDOWN, True
        elif (status is not None and status >= 500) or _is_connection_error(exc):
            reason, cooldown, whole_provider = "unavailable", OUTAGE_COOLDOWN, True
        elif status is not None:
            # e.g. 400: the request itself was refused; try the next provider but keep this one
            reason, cooldown = "request rejected", None
        else:
            reason, cooldown = "error", None

        label = f"{provider.name}/{model}"
        detail = f"HTTP {status}" if status else type(exc).__name__
        if cooldown:
            cooldown = min(cooldown, MAX_COOLDOWN)
            key = self._cooldown_key(provider, model, whole_provider)
            until = self.clock() + cooldown
            with self._lock:
                # A request that was already running may fail later with a shorter wait: keep the longer one
                if until > self._blocked_until.get(key, (0, ""))[0]:
                    self._blocked_until[key] = (until, reason)
            log.warning("%s: %s (%s), skipped for %s", label, reason, detail, _format_wait(cooldown))
        else:
            log.warning("%s: %s (%s): %s", label, reason, detail, message[:200])
        return f"{label}: {reason}"

    def _all_failed(self, failures: list) -> AllProvidersFailed:
        waits = [blocked[0] for provider, model in self.attempts("")
                 if (blocked := self._blocked(provider, model))]
        log.error("No provider could answer: %s", "; ".join(failures) or "all are being skipped")
        if waits:
            return AllProvidersFailed("All AI model providers are over their usage limits right now. "
                                      f"Please try again in about {_format_wait(min(waits))}.")
        return AllProvidersFailed("The AI model could not answer right now. Please try again in a moment.")

    def _call(self, provider: Provider, model: str, messages: list, temperature: float, stream: bool):
        return provider.client.chat.completions.create(
            model=provider.model_ids[model],
            messages=messages,
            temperature=temperature,
            stream=stream,
            **provider.extra_kwargs,
        )

    # ── Requests ──────────────────────────────────────────
    def stream(self, messages: list, model: str, temperature: float = 0.0, on_start=None):
        """
        Yields the answer piece by piece from the first provider that can answer. Being a
        generator, nothing is sent until the first piece is read. The connection is closed when
        the reader stops early (e.g. the user closed the page). on_start("groq/gpt-oss-20b") is
        called when the first piece arrives.
        """
        failures = []
        for provider, entry_model in self.attempts(model):
            if self._blocked(provider, entry_model):
                continue
            try:
                stream = self._call(provider, entry_model, messages, temperature, stream=True)
            except Exception as exc:
                failures.append(self._record_failure(provider, entry_model, exc))
                continue

            produced = False
            try:
                for chunk in stream:
                    if not chunk.choices:  # e.g. a final chunk that only carries usage statistics
                        continue
                    piece = getattr(chunk.choices[0].delta, "content", None)
                    if piece:
                        if not produced and on_start:
                            on_start(f"{provider.name}/{entry_model.split('/')[-1]}")
                        produced = True
                        yield piece
            except Exception as exc:
                if produced:
                    raise  # part of the answer is already on screen; it cannot be restarted elsewhere
                failures.append(self._record_failure(provider, entry_model, exc))
                continue
            finally:
                close = getattr(stream, "close", None)
                if close:
                    close()

            if produced:
                return
            log.warning("%s/%s: empty answer", provider.name, entry_model)
            failures.append(f"{provider.name}/{entry_model}: empty answer")

        if failures and all(f.endswith("empty answer") for f in failures):
            raise AllProvidersFailed("The model returned an empty answer. Please try again.")
        raise self._all_failed(failures)

    def complete(self, messages: list, model: str, temperature: float = 0.0, purpose: str = "request") -> str:
        """Returns the whole answer from the first provider that can answer (no streaming)."""
        failures = []
        for provider, entry_model in self.attempts(model):
            if self._blocked(provider, entry_model):
                continue
            try:
                response = self._call(provider, entry_model, messages, temperature, stream=False)
                text = (response.choices[0].message.content or "").strip()
            except Exception as exc:
                failures.append(self._record_failure(provider, entry_model, exc))
                continue
            if text:
                log.debug("%s by %s/%s", purpose, provider.name, entry_model)
                return text
            failures.append(f"{provider.name}/{entry_model}: empty answer")
        raise self._all_failed(failures)
