"""
Tests for the LLM provider fallback chain in src/llm_providers.py.

Provider clients are replaced with small fakes, so no network access or API keys are needed.

Run from the project root:
    python -m unittest discover -s tests -v
"""
import os
import sys
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))
import llm_providers
from llm_providers import GPT_OSS_20B, GPT_OSS_120B, AllProvidersFailed, LLMRouter

CF_20B = "@cf/openai/gpt-oss-20b"


class FakeAPIError(Exception):
    """Like the SDKs' APIStatusError: has status_code and the HTTP response headers."""
    def __init__(self, status_code, message="error", headers=None):
        super().__init__(message)
        self.status_code = status_code
        self.response = SimpleNamespace(headers=headers or {})


class APIConnectionError(Exception):
    """Same class name as the SDKs' network/timeout error."""


def chunk(content):
    return SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=content))])


class FakeStream:
    def __init__(self, pieces, error_after=None):
        self.pieces, self.error_after, self.closed = pieces, error_after, False

    def __iter__(self):
        yield chunk(None)
        for i, piece in enumerate(self.pieces):
            if i == self.error_after:
                raise FakeAPIError(500, "stream broke")
            yield chunk(piece)
        if self.error_after == len(self.pieces):
            raise FakeAPIError(500, "stream broke")
        yield SimpleNamespace(choices=[])

    def close(self):
        self.closed = True


class FakeClient:
    """
    behaviour maps the provider's model id to what the next requests do, in order: an Exception
    is raised, a list of pieces is answered, a FakeStream is returned as is. The last item repeats.
    """
    def __init__(self, behaviour=None, default=("ok",)):
        self.behaviour = {k: list(v) for k, v in (behaviour or {}).items()}
        self.default = list(default)
        self.calls, self.streams = [], []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        self.calls.append(kwargs)
        queue = self.behaviour.get(kwargs["model"])
        outcome = (queue.pop(0) if len(queue) > 1 else queue[0]) if queue else self.default
        if isinstance(outcome, Exception):
            raise outcome
        if not kwargs.get("stream"):
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="".join(outcome)))])
        stream = outcome if isinstance(outcome, FakeStream) else FakeStream(list(outcome))
        self.streams.append(stream)
        return stream

    def models_called(self):
        return [c["model"] for c in self.calls]


class FakeClock:
    def __init__(self, start):
        self.now = start

    def __call__(self):
        return self.now


# 21:00 UTC, three hours before Cloudflare's daily allocation resets
START = datetime(2026, 12, 11, 21, 0, tzinfo=timezone.utc).timestamp()
DEFAULT_CHAIN = [("cloudflare", GPT_OSS_20B), ("groq", GPT_OSS_20B), ("groq", GPT_OSS_120B)]
MESSAGES = [{"role": "user", "content": "hi"}]


class RouterTestCase(unittest.TestCase):
    def setUp(self):
        self.cloudflare = FakeClient(default=("cf",))
        self.groq = FakeClient(default=("groq",))
        self.clock = FakeClock(START)
        self.router = LLMRouter({"cloudflare": llm_providers.make_cloudflare_provider(self.cloudflare),
                                 "groq": llm_providers.make_groq_provider(self.groq)},
                                DEFAULT_CHAIN, clock=self.clock)
        patcher = mock.patch.object(llm_providers, "log")  # keep the test output clean
        patcher.start()
        self.addCleanup(patcher.stop)

    def answer(self, model=GPT_OSS_20B):
        return "".join(self.router.stream(MESSAGES, model=model))


class ChainOrderTests(RouterTestCase):
    def test_default_chain_matches_the_agreed_order(self):
        self.assertEqual(llm_providers.parse_chain(llm_providers.DEFAULT_FALLBACK_CHAIN, self.router.providers),
                         DEFAULT_CHAIN)

    def test_first_provider_answers_when_available(self):
        self.assertEqual(self.answer(), "cf")
        self.assertEqual(self.cloudflare.models_called(), [CF_20B])
        self.assertEqual(self.groq.calls, [])

    def test_selected_model_is_tried_first(self):
        order = [(p.name, m) for p, m in self.router.attempts(GPT_OSS_120B)]
        self.assertEqual(order, [("groq", GPT_OSS_120B), ("cloudflare", GPT_OSS_20B), ("groq", GPT_OSS_20B)])

    def test_provider_specific_settings_are_sent(self):
        self.answer()
        cf_call = self.cloudflare.calls[0]
        self.assertEqual(cf_call["max_tokens"], llm_providers.MAX_ANSWER_TOKENS)
        self.assertEqual(cf_call["extra_body"], {"options": {"rejectIfBusy": True}})
        self.assertNotIn("include_reasoning", cf_call)  # Groq-only parameter
        self.cloudflare.behaviour[CF_20B] = [FakeAPIError(429, "rate limited")]
        self.answer()
        self.assertFalse(self.groq.calls[0]["include_reasoning"])
        self.assertEqual(self.groq.calls[0]["model"], GPT_OSS_20B)

    def test_chain_skips_unconfigured_providers_and_unknown_models(self):
        chain = llm_providers.parse_chain(
            "cloudflare:openai/gpt-oss-20b, groq:openai/gpt-oss-20b, groq:llama-3.1-8b, groq:openai/gpt-oss-20b",
            {"groq": self.router.providers["groq"]})
        self.assertEqual(chain, [("groq", GPT_OSS_20B)])


class FallbackTests(RouterTestCase):
    def test_rate_limited_provider_falls_back_and_is_skipped_afterwards(self):
        self.cloudflare.behaviour[CF_20B] = [FakeAPIError(429, "rate limited", {"retry-after": "20"})]
        self.assertEqual(self.answer(), "groq")
        self.assertEqual(self.answer(), "groq")
        self.assertEqual(len(self.cloudflare.calls), 1)  # not asked again while limited
        self.clock.now += 21
        self.cloudflare.behaviour[CF_20B] = [["cf"]]
        self.assertEqual(self.answer(), "cf")

    def test_cloudflare_daily_limit_lasts_until_utc_midnight(self):
        self.cloudflare.behaviour[CF_20B] = [FakeAPIError(
            429, "3036: You have used up your daily free allocation of 10,000 neurons.")]
        self.assertEqual(self.answer(), "groq")
        self.cloudflare.behaviour[CF_20B] = [["cf"]]
        self.clock.now += 3 * 3600 - 60  # 23:59 UTC
        self.assertEqual(self.answer(), "groq")
        self.clock.now += 61             # 00:00:01 UTC, the allocation has reset
        self.assertEqual(self.answer(), "cf")

    def test_cloudflare_limit_blocks_all_its_models(self):
        router = LLMRouter({"cloudflare": llm_providers.make_cloudflare_provider(self.cloudflare),
                            "groq": llm_providers.make_groq_provider(self.groq)},
                           [("cloudflare", GPT_OSS_20B), ("cloudflare", GPT_OSS_120B), ("groq", GPT_OSS_20B)],
                           clock=self.clock)
        self.cloudflare.behaviour[CF_20B] = [FakeAPIError(429, "daily free allocation used up")]
        self.assertEqual("".join(router.stream(MESSAGES, model=GPT_OSS_20B)), "groq")
        self.assertEqual(self.cloudflare.models_called(), [CF_20B])  # the 120b entry was skipped

    def test_groq_limits_are_per_model(self):
        self.cloudflare.behaviour[CF_20B] = [FakeAPIError(429, "daily free allocation used up")]
        self.groq.behaviour[GPT_OSS_20B] = [FakeAPIError(429, "Limit 200000, Used 196964, Requested 3036",
                                                         {"retry-after": "600"})]
        self.groq.behaviour[GPT_OSS_120B] = [["big"]]
        self.assertEqual(self.answer(), "big")
        self.assertEqual(self.answer(), "big")
        self.assertEqual(self.groq.models_called(), [GPT_OSS_20B, GPT_OSS_120B, GPT_OSS_120B])

    def test_groq_429_mentioning_3036_is_not_a_daily_cloudflare_limit(self):
        self.groq.behaviour[GPT_OSS_20B] = [FakeAPIError(429, "Requested 3036", {"retry-after": "5"})]
        self.router.chain = [("groq", GPT_OSS_20B), ("groq", GPT_OSS_120B)]
        self.answer()
        self.clock.now += 6
        self.groq.behaviour[GPT_OSS_20B] = [["groq"]]
        self.assertEqual(self.answer(), "groq")

    def test_later_short_failure_does_not_shorten_a_long_block(self):
        provider = self.router.providers["cloudflare"]
        self.router._record_failure(provider, GPT_OSS_20B, FakeAPIError(429, "daily free allocation used up"))
        self.router._record_failure(provider, GPT_OSS_20B, APIConnectionError("timed out"))  # a request already running
        self.clock.now += llm_providers.OUTAGE_COOLDOWN + 1
        self.assertIsNotNone(self.router._blocked(provider, GPT_OSS_20B))

    def test_rejected_key_blocks_the_provider(self):
        self.cloudflare.behaviour[CF_20B] = [FakeAPIError(401, "invalid token")]
        self.answer()
        self.clock.now += llm_providers.AUTH_COOLDOWN - 1
        self.answer()
        self.assertEqual(len(self.cloudflare.calls), 1)

    def test_rejected_request_falls_back_without_blocking(self):
        self.cloudflare.behaviour[CF_20B] = [FakeAPIError(400, "unknown parameter")]
        self.assertEqual(self.answer(), "groq")
        self.assertEqual(self.answer(), "groq")
        self.assertEqual(len(self.cloudflare.calls), 2)  # tried again: the problem may be this request only

    def test_network_error_blocks_the_provider_briefly(self):
        self.cloudflare.behaviour[CF_20B] = [APIConnectionError("timed out")]
        self.assertEqual(self.answer(), "groq")
        self.answer()
        self.assertEqual(len(self.cloudflare.calls), 1)
        self.clock.now += llm_providers.OUTAGE_COOLDOWN + 1
        self.answer()
        self.assertEqual(len(self.cloudflare.calls), 2)

    def test_error_before_the_first_piece_falls_back(self):
        self.cloudflare.behaviour[CF_20B] = [FakeStream(["never"], error_after=0)]
        self.assertEqual(self.answer(), "groq")
        self.assertTrue(self.cloudflare.streams[0].closed)

    def test_error_after_the_first_piece_is_not_restarted_elsewhere(self):
        self.cloudflare.behaviour[CF_20B] = [FakeStream(["half ", "answer"], error_after=1)]
        stream = self.router.stream(MESSAGES, model=GPT_OSS_20B)
        self.assertEqual(next(stream), "half ")
        with self.assertRaises(FakeAPIError):
            next(stream)
        self.assertEqual(self.groq.calls, [])

    def test_empty_answer_falls_back(self):
        self.cloudflare.behaviour[CF_20B] = [[]]
        self.assertEqual(self.answer(), "groq")

    def test_empty_answers_everywhere_raise(self):
        self.cloudflare.default = self.groq.default = []
        with self.assertRaisesRegex(AllProvidersFailed, "empty answer"):
            self.answer()

    def test_all_providers_limited_says_when_to_retry(self):
        self.cloudflare.behaviour[CF_20B] = [FakeAPIError(429, "daily free allocation used up")]
        self.groq.behaviour[GPT_OSS_20B] = [FakeAPIError(429, "rate limited", {"retry-after": "300"})]
        self.groq.behaviour[GPT_OSS_120B] = [FakeAPIError(429, "rate limited", {"retry-after": "900"})]
        with self.assertRaisesRegex(AllProvidersFailed, "about 5 min"):
            self.answer()
        # While everything is limited no request is sent at all
        calls = len(self.cloudflare.calls) + len(self.groq.calls)
        with self.assertRaises(AllProvidersFailed):
            self.answer()
        self.assertEqual(len(self.cloudflare.calls) + len(self.groq.calls), calls)

    def test_request_starts_only_when_the_stream_is_read(self):
        stream = self.router.stream(MESSAGES, model=GPT_OSS_20B)
        self.assertEqual(self.cloudflare.calls, [])
        next(stream)
        self.assertEqual(len(self.cloudflare.calls), 1)

    def test_stream_is_closed_when_reading_stops_early(self):
        self.cloudflare.behaviour[CF_20B] = [["a", "b", "c"]]
        stream = self.router.stream(MESSAGES, model=GPT_OSS_20B)
        next(stream)
        stream.close()
        self.assertTrue(self.cloudflare.streams[0].closed)
        self.assertEqual(self.groq.calls, [])

    def test_complete_falls_back_too(self):
        self.cloudflare.behaviour[CF_20B] = [FakeAPIError(503, "down")]
        self.assertEqual(self.router.complete(MESSAGES, model=GPT_OSS_20B), "groq")
        self.assertFalse(self.groq.calls[0]["stream"])


class FromEnvTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(llm_providers, "log")
        patcher.start()
        self.addCleanup(patcher.stop)

    def env(self, **values):
        keys = ["GROQ_API_KEY", "CLOUDFLARE_ACCOUNT_ID", "CLOUDFLARE_API_TOKEN", "LLM_FALLBACK_CHAIN"]
        clean = {k: v for k, v in os.environ.items() if k not in keys}
        return mock.patch.dict(os.environ, {**clean, **values}, clear=True)

    def test_only_configured_providers_are_used(self):
        with self.env(GROQ_API_KEY="test"):
            router = llm_providers.router_from_env()
        self.assertEqual(router.chain, [("groq", GPT_OSS_20B), ("groq", GPT_OSS_120B)])

    def test_cloudflare_needs_account_id_and_token(self):
        with self.env(GROQ_API_KEY="test", CLOUDFLARE_API_TOKEN="token"):
            self.assertNotIn("cloudflare", llm_providers.providers_from_env())
        with self.env(CLOUDFLARE_ACCOUNT_ID="abc123", CLOUDFLARE_API_TOKEN="token"):
            providers = llm_providers.providers_from_env()
        client = providers["cloudflare"].client
        self.assertEqual(str(client.base_url).rstrip("/"),
                         "https://api.cloudflare.com/client/v4/accounts/abc123/ai/v1")

    def test_sdk_retries_are_switched_off(self):
        with self.env(GROQ_API_KEY="test", CLOUDFLARE_ACCOUNT_ID="abc", CLOUDFLARE_API_TOKEN="token"):
            providers = llm_providers.providers_from_env()
        for provider in providers.values():
            self.assertEqual(provider.client.max_retries, 0)

    def test_custom_chain_from_env(self):
        with self.env(GROQ_API_KEY="test", CLOUDFLARE_ACCOUNT_ID="abc", CLOUDFLARE_API_TOKEN="token",
                      LLM_FALLBACK_CHAIN="groq:openai/gpt-oss-120b,cloudflare:openai/gpt-oss-20b"):
            router = llm_providers.router_from_env()
        self.assertEqual(router.chain, [("groq", GPT_OSS_120B), ("cloudflare", GPT_OSS_20B)])

    def test_no_provider_raises(self):
        with self.env():
            with self.assertRaises(ValueError):
                llm_providers.router_from_env()


if __name__ == "__main__":
    unittest.main()
