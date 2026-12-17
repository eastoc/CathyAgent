from __future__ import annotations

import asyncio
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from cathy.contracts import ModelRequest, ModelResponse  # noqa: E402
from cathy.llm import LLMClient  # noqa: E402
from cathy.model_clients import (  # noqa: E402
    OpenAIResponsesClient,
    astream_model_response,
    generate_model_response,
)


class LLMClientTest(unittest.TestCase):
    def test_llm_import_uses_responses(self) -> None:
        self.assertIs(LLMClient, OpenAIResponsesClient)

    def test_chat_only_client_is_never_called(self) -> None:
        client = Mock(spec=["chat"])
        with self.assertRaisesRegex(TypeError, "generate"):
            generate_model_response(client, [], stage="test")
        client.chat.assert_not_called()

    def test_astream_helper_synthesizes_events_for_non_streaming_client(self) -> None:
        class AsyncOnlyClient:
            model = "async-only"

            async def agenerate(self, _request: ModelRequest) -> ModelResponse:
                return ModelResponse(text="完整响应")

        async def collect():
            return [
                event
                async for event in astream_model_response(
                    AsyncOnlyClient(),
                    [{"role": "user", "content": "hi"}],
                    stage="test",
                )
            ]

        events = asyncio.run(collect())

        self.assertEqual(
            [event.type for event in events],
            ["response_started", "text_delta", "response_completed"],
        )
        self.assertEqual(events[1].text, "完整响应")
        self.assertEqual(events[-1].response, ModelResponse(text="完整响应"))


if __name__ == "__main__":
    unittest.main()
