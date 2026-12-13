from __future__ import annotations

import json
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from app import llm


class LyzrProviderTests(unittest.TestCase):
    transcript = "ಕಾಳು ಇಂದು ತಿನ್ನಲಿಲ್ಲ"

    def setUp(self) -> None:
        self.settings = SimpleNamespace(
            llm_provider="lyzr",
            lyzr_api_key="test-key-do-not-log",
            lyzr_agent_id="synthetic-agent-id",
            lyzr_user_id="pashu-saathi-demo",
        )
        self.valid_response = {"response": json.dumps({
            "reported_quotes": ["ಇಂದು ತಿನ್ನಲಿಲ್ಲ"],
            "unclear_quotes": [],
        }, ensure_ascii=False)}

    def _run_extraction(self, response_data: dict[str, object]):
        response = Mock()
        response.json.return_value = response_data
        response.raise_for_status.return_value = None
        with (
            patch.object(llm, "settings", self.settings),
            patch.object(llm.db, "cache_key", return_value="test-cache-key"),
            patch.object(llm.db, "get_cache", return_value=None),
            patch.object(llm.db, "put_cache") as put_cache,
            patch.object(llm.db, "log_event") as log_event,
            patch.object(llm.httpx, "post", return_value=response) as post,
        ):
            result = llm.extract_facts(self.transcript)
        return result, post, put_cache, log_event

    def test_lyzr_request_uses_isolated_session_and_validates_json(self) -> None:
        (facts, cached, model), post, put_cache, log_event = self._run_extraction(self.valid_response)

        self.assertEqual(facts["reported_quotes"], ["ಇಂದು ತಿನ್ನಲಿಲ್ಲ"])
        self.assertFalse(cached)
        self.assertEqual(model, "lyzr:synthetic-agent-id")
        self.assertEqual(post.call_args.args[0], llm.LYZR_CHAT_ENDPOINT)
        self.assertEqual(post.call_args.kwargs["headers"]["x-api-key"], "test-key-do-not-log")
        payload = post.call_args.kwargs["json"]
        self.assertEqual(payload["user_id"], "pashu-saathi-demo")
        self.assertTrue(payload["session_id"].startswith("pashu-saathi-"))
        self.assertIn(self.transcript, payload["message"])
        self.assertEqual(put_cache.call_args.args[3], "lyzr:synthetic-agent-id")
        log_event.assert_called_once()

    def test_lyzr_output_not_quoted_in_transcript_is_rejected(self) -> None:
        response = {"response": json.dumps({
            "reported_quotes": ["ವೈದ್ಯಕೀಯವಾಗಿ ತುರ್ತು"],
            "unclear_quotes": [],
        }, ensure_ascii=False)}
        http_response = Mock()
        http_response.json.return_value = response
        http_response.raise_for_status.return_value = None
        with (
            patch.object(llm, "settings", self.settings),
            patch.object(llm.db, "cache_key", return_value="test-cache-key"),
            patch.object(llm.db, "get_cache", return_value=None),
            patch.object(llm.db, "put_cache") as put_cache,
            patch.object(llm.httpx, "post", return_value=http_response),
        ):
            with self.assertRaises(llm.LLMUnavailable):
                llm.extract_facts(self.transcript)
        put_cache.assert_not_called()

    def test_lyzr_missing_credentials_does_not_make_request(self) -> None:
        settings = SimpleNamespace(
            llm_provider="lyzr",
            lyzr_api_key="",
            lyzr_agent_id="",
            lyzr_user_id="pashu-saathi-demo",
        )
        with (
            patch.object(llm, "settings", settings),
            patch.object(llm.db, "cache_key", return_value="test-cache-key"),
            patch.object(llm.db, "get_cache", return_value=None),
            patch.object(llm.httpx, "post") as post,
        ):
            with self.assertRaises(llm.LLMUnavailable):
                llm.extract_facts(self.transcript)
        post.assert_not_called()

    def test_validated_cache_hit_skips_lyzr(self) -> None:
        cached_facts = {"reported_quotes": ["ಇಂದು ತಿನ್ನಲಿಲ್ಲ"], "unclear_quotes": []}
        with (
            patch.object(llm, "settings", SimpleNamespace(llm_provider="lyzr")),
            patch.object(llm.db, "cache_key", return_value="test-cache-key"),
            patch.object(llm.db, "get_cache", return_value={"facts": cached_facts, "model": "lyzr:cached"}),
            patch.object(llm.db, "log_event"),
            patch.object(llm.httpx, "post") as post,
        ):
            facts, cache_hit, model = llm.extract_facts(self.transcript)

        self.assertEqual(facts, cached_facts)
        self.assertTrue(cache_hit)
        self.assertEqual(model, "lyzr:cached")
        post.assert_not_called()


if __name__ == "__main__":
    unittest.main()
