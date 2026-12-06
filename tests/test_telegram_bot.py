import json
import os
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx


PROJECT_ROOT = Path(__file__).resolve().parents[1]
os.environ["TELEGRAM_BOT_TOKEN"] = "test-telegram-token"
os.environ["OPENWEBUI_API_KEY"] = "test-openwebui-key"
os.environ["OPENWEBUI_BASE_URL"] = "http://open-webui.test"
os.environ["DEFAULT_MODEL"] = ""
os.environ["SESSIONS_FILE"] = str(
    Path(tempfile.gettempdir()) / f"telegram-bridge-test-{uuid.uuid4().hex}.json"
)
sys.path.insert(0, str(PROJECT_ROOT))

import telegram_bot as bridge


class ModelRequestOptionsTests(unittest.TestCase):
    def test_reads_only_configured_tool_and_feature_values(self):
        options = bridge.model_request_options(
            {
                "meta": {
                    "toolIds": ["weather", "", None],
                    "defaultFeatureIds": ["web_search"],
                    "defaultFilterIds": [],
                    "machineId": "machine-1",
                }
            }
        )

        self.assertEqual(
            options,
            {
                "tool_ids": ["weather"],
                "features": {"web_search": True},
                "machine_id": "machine-1",
            },
        )
        self.assertEqual(bridge.model_request_options({"meta": {}}), {})


class ChatHistoryTests(unittest.TestCase):
    def test_keeps_tool_exchange_on_active_branch(self):
        history = {
            "messages": {
                "user-1": {
                    "id": "user-1",
                    "parentId": None,
                    "role": "user",
                    "content": "Search",
                },
                "assistant-1": {
                    "id": "assistant-1",
                    "parentId": "user-1",
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [{"id": "call-1"}],
                },
                "tool-1": {
                    "id": "tool-1",
                    "parentId": "assistant-1",
                    "role": "tool",
                    "tool_call_id": "call-1",
                    "content": "Found",
                },
                "user-2": {
                    "id": "user-2",
                    "parentId": "tool-1",
                    "role": "user",
                    "content": "Summarize",
                },
                "other": {
                    "id": "other",
                    "parentId": None,
                    "role": "user",
                    "content": "Unrelated branch",
                },
            }
        }

        branch = bridge.chat_branch_messages(history, "user-2")

        self.assertEqual(
            [message["role"] for message in branch],
            ["user", "assistant", "tool", "user"],
        )
        self.assertEqual(branch[1]["tool_calls"], [{"id": "call-1"}])
        self.assertEqual(branch[2]["tool_call_id"], "call-1")


class OpenWebUIRequestTests(unittest.IsolatedAsyncioTestCase):
    async def test_environment_model_is_used_when_configured(self):
        with (
            patch.object(
                bridge.owui,
                "list_models",
                new_callable=AsyncMock,
                return_value=[{"id": "configured-model"}],
            ),
            patch.object(bridge, "DEFAULT_MODEL", "configured-model"),
        ):
            model = await bridge.resolve_model()

        self.assertEqual(model.name, "configured-model")
        self.assertEqual(model.source, "env DEFAULT_MODEL")

    async def test_default_model_is_required(self):
        with (
            patch.object(bridge, "DEFAULT_MODEL", ""),
            patch.object(
                bridge.owui, "list_models", new_callable=AsyncMock
            ) as list_models,
        ):
            with self.assertRaisesRegex(RuntimeError, "DEFAULT_MODEL is required"):
                await bridge.resolve_model()

        list_models.assert_not_awaited()

    async def test_completion_uses_saved_chat_and_model_tool_configuration(self):
        client = bridge.OpenWebUI("http://open-webui.test", "test-key")
        await client.aclose()
        history = {
            "history": {
                "messages": {
                    "user-1": {
                        "id": "user-1",
                        "parentId": None,
                        "role": "user",
                        "content": "Search",
                    },
                    "assistant-1": {
                        "id": "assistant-1",
                        "parentId": "user-1",
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [{"id": "call-1"}],
                    },
                    "tool-1": {
                        "id": "tool-1",
                        "parentId": "assistant-1",
                        "role": "tool",
                        "tool_call_id": "call-1",
                        "content": "Found",
                    },
                }
            }
        }
        captured_payload = {}

        def capture_payload(payload, chat_id, assistant_message_id):
            captured_payload.update(payload)
            return payload

        try:
            with (
                patch.object(
                    client,
                    "get_model_record",
                    new_callable=AsyncMock,
                    return_value={
                        "meta": {
                            "toolIds": ["web-search"],
                            "defaultFeatureIds": ["web_search"],
                            "defaultFilterIds": ["filter-1"],
                            "machineId": "machine-1",
                        }
                    },
                ),
                patch.object(
                    client,
                    "get_chat",
                    new_callable=AsyncMock,
                    return_value=history,
                ),
                patch.object(
                    client,
                    "_stream_saved_completion",
                    new=capture_payload,
                ),
            ):
                await client.complete(
                    "chat-1",
                    "configured-model",
                    "Summarize",
                    assistant_message_id="assistant-2",
                    user_message={
                        "id": "user-2",
                        "parentId": "tool-1",
                        "role": "user",
                        "content": "Summarize",
                    },
                    stream=True,
                )
        finally:
            await client.aclose()

        self.assertEqual(captured_payload["chat_id"], "chat-1")
        self.assertEqual(captured_payload["id"], "assistant-2")
        self.assertEqual(captured_payload["user_message"]["id"], "user-2")
        self.assertTrue(captured_payload["session_id"])
        self.assertTrue(captured_payload["stream"])
        self.assertEqual(captured_payload["tool_ids"], ["web-search"])
        self.assertEqual(captured_payload["features"], {"web_search": True})
        self.assertEqual(captured_payload["filter_ids"], ["filter-1"])
        self.assertEqual(captured_payload["machine_id"], "machine-1")
        self.assertNotIn("tools", captured_payload)
        self.assertEqual(
            [message["role"] for message in captured_payload["messages"]],
            ["user", "assistant", "tool", "user"],
        )

    async def test_polls_task_and_reads_the_exact_saved_assistant_message(self):
        state = {"task": 0, "chat": 0}
        submitted_payload = {}

        def handler(request):
            if request.method == "POST" and request.url.path == "/api/chat/completions":
                submitted_payload.update(json.loads(request.content))
                return httpx.Response(200, json={"status": True, "chat_id": "chat-1"})

            if request.url.path == "/api/tasks/chat/chat-1":
                state["task"] += 1
                task_ids = ["task-1"] if state["task"] == 1 else []
                return httpx.Response(200, json={"task_ids": task_ids})

            if request.url.path == "/api/v1/chats/chat-1":
                state["chat"] += 1
                message = {
                    "id": "assistant-1",
                    "role": "assistant",
                    "content": "Hel" if state["chat"] == 1 else "Hello",
                    "done": state["chat"] == 2,
                }
                return httpx.Response(
                    200,
                    json={"chat": {"history": {"messages": {"assistant-1": message}}}},
                )

            return httpx.Response(404)

        client = bridge.OpenWebUI("http://open-webui.test", "test-key")
        await client.aclose()
        client._client = httpx.AsyncClient(
            base_url="http://open-webui.test",
            transport=httpx.MockTransport(handler),
        )
        previous_interval = bridge.CHAT_TASK_POLL_INTERVAL
        bridge.CHAT_TASK_POLL_INTERVAL = 0
        payload = {
            "model": "configured-model",
            "messages": [{"role": "user", "content": "hi"}],
            "chat_id": "chat-1",
            "id": "assistant-1",
            "user_message": {"id": "user-1"},
            "stream": True,
            "session_id": "session-1",
            "tool_ids": ["weather"],
        }

        try:
            chunks = [
                chunk
                async for chunk in client._stream_saved_completion(
                    payload, "chat-1", "assistant-1"
                )
            ]
        finally:
            bridge.CHAT_TASK_POLL_INTERVAL = previous_interval
            await client.aclose()

        self.assertEqual("".join(chunks), "Hello")
        self.assertTrue(submitted_payload["stream"])
        self.assertEqual(submitted_payload["id"], "assistant-1")
        self.assertEqual(submitted_payload["tool_ids"], ["weather"])
        self.assertEqual(state, {"task": 2, "chat": 2})

    async def test_api_error_message_does_not_include_response_body(self):
        request = httpx.Request("GET", "http://open-webui.test/api/chat/completions")
        response = httpx.Response(401, request=request, text="sensitive-response")
        error = httpx.HTTPStatusError("failed", request=request, response=response)

        message = bridge.telegram_error_message(error, "processing your message")

        self.assertIn("401", message)
        self.assertNotIn("sensitive-response", message)


if __name__ == "__main__":
    unittest.main()
