"""模型客户端工厂测试。"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from cathy.model_clients import (  # noqa: E402
    OpenAIResponsesClient,
    build_model_client,
)


class ModelClientFactoryTest(unittest.TestCase):
    @patch("cathy.model_clients.openai_responses.OpenAI")
    def test_defaults_to_responses_and_accepts_alias(self, _openai_cls) -> None:
        config = {
            "api_key": "key",
            "api_base": "https://example.test/v1",
            "model": "example",
        }
        for options in ({}, {"type": "responses"}, {"client_type": "openai_responses"}):
            with self.subTest(options=options):
                client = build_model_client({**config, **options})
                self.assertIsInstance(client, OpenAIResponsesClient)
                self.assertFalse(hasattr(client, "chat"))

    def test_rejects_removed_chat_types(self) -> None:
        for key in ("type", "client_type"):
            for value in (
                "openai_compatible",
                "openai_compatible_chat",
                "chat_completions",
            ):
                with self.subTest(key=key, value=value):
                    with self.assertRaisesRegex(ValueError, "仅支持 openai_responses"):
                        build_model_client({key: value})

    @patch("cathy.model_clients.openai_responses.OpenAI")
    def test_builds_astra_responses_client(self, _openai_cls) -> None:
        client = build_model_client(
            {
                "type": "openai_responses",
                "api_key": "openai-key",
                "api_base": "https://api.openai.com/v1",
                "model": "gpt-6-astra",
                "reasoning_effort": "high",
                "max_output_tokens": 16384,
                "async_tools": False,
                "use_previous_response_id": False,
            }
        )

        self.assertIsInstance(client, OpenAIResponsesClient)
        self.assertEqual(client.reasoning_effort, "high")
        self.assertEqual(client.max_output_tokens, 16384)
        self.assertFalse(client.async_tools)
        self.assertFalse(client.use_previous_response_id)

    def test_rejects_unknown_client_type(self) -> None:
        with self.assertRaisesRegex(ValueError, "暂不支持"):
            build_model_client(
                {
                    "type": "unknown",
                    "api_key": "key",
                    "api_base": "https://example.test/v1",
                    "model": "example",
                }
            )


if __name__ == "__main__":
    unittest.main()
