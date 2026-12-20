"""Contract tests for the private harness and Pydantic AI internals kit_ext depends on.

If a harness or Pydantic AI upgrade changes any of these, this file fails first, pointing at
the helper to revisit (CTO memo 001, "Private harness internals we'd depend on").
"""

from __future__ import annotations

import dataclasses
import inspect
import os
import unittest

os.environ.setdefault("ANTHROPIC_API_KEY", "test-key-not-used")


class HarnessInternals(unittest.TestCase):
    def test_runner_private_members(self) -> None:
        from temporal_agent_kit.agent_workflow import AgentWorkflowRunner, _WorkflowStatus

        for name in (
            "_validate_send_agent_message",
            "_handle_send_agent_message",
            "_validate_tool_approval",
            "_handle_tool_approval",
            "_resolve_and_publish",
            "_pub",
        ):
            self.assertTrue(callable(getattr(AgentWorkflowRunner, name, None)), name)
        for name in (
            "join_turn",
            "reserve_turn_number",
            "enqueue_message",
            "pending_approval_entries",
            "pending_callbacks",
            "active_subagents",
            "approval_entry",
            "remove_subagent",
            "set_approval_policy",
        ):
            self.assertTrue(callable(getattr(_WorkflowStatus, name, None)), name)
        init = inspect.getsource(_WorkflowStatus.__init__)
        self.assertIn("self._current_turn", init)
        self.assertIn("_agent_id", inspect.getsource(AgentWorkflowRunner.__init__))
        self.assertIn("self._joining", inspect.getsource(AgentWorkflowRunner.__init__))

    def test_admission_replica_matches_harness(self) -> None:
        """kit_ext.admit_message replicates AgentWorkflowRunner._admit; the original must
        still mint ids, title the workflow, and publish MessageAccepted the way the replica assumes."""
        from temporal_agent_kit.agent_workflow import AgentWorkflowRunner, _Admission

        src = inspect.getsource(AgentWorkflowRunner._admit)
        for needle in (
            "message_id = str(workflow.uuid4())",
            "self._status.join_turn()",
            "self._status.reserve_turn_number()",
            "self._status.enqueue_message(",
            "MessageDisposition.JOINED",
            "MessageDisposition.QUEUED",
            "MessageDisposition.OPENED",
            "MessageAccepted(",
            "TITLE_MEMO",
        ):
            self.assertIn(needle, src)
        self.assertEqual(
            [f.name for f in dataclasses.fields(_Admission)],
            ["message", "turn_id", "turn_number", "message_id"],
        )

    def test_update_registration_names(self) -> None:
        from temporal_agent_kit.agent_protocol import SEND_AGENT_MESSAGE_UPDATE

        self.assertEqual(SEND_AGENT_MESSAGE_UPDATE, "send_agent_message")

    def test_workflow_stream_private_members(self) -> None:
        from temporalio.contrib.workflow_streams import WorkflowStream

        self.assertTrue(callable(getattr(WorkflowStream, "_on_offset", None)))
        self.assertIn("self._base_offset", inspect.getsource(WorkflowStream.__init__))

    def test_observer_private_members(self) -> None:
        from temporal_agent_kit.ai_sdks.pydantic_ai import PydanticAIStreamObserver

        src = inspect.getsource(PydanticAIStreamObserver.__init__)
        for attr in ("self._context", "self._model", "self._model_interaction_id", "self._stack", "self._publisher"):
            self.assertIn(attr, src)
        self.assertTrue(callable(getattr(PydanticAIStreamObserver, "_emit_tool_requested", None)))

    def test_batched_observer_enter_publishes_interaction_started_with_id(self) -> None:
        import asyncio
        from contextlib import asynccontextmanager
        from unittest import mock

        from temporal_agent_kit.agent_protocol import ModelInteractionEnded, ModelInteractionStarted
        from temporal_agent_kit.agent_workflow import AgentWorkflowRunner

        from simple_chat_agent.agent.kit_ext import BatchedStreamObserver

        published: list[object] = []

        class _FakePublisher:
            def publish(self, event: object) -> None:
                published.append(event)

        @asynccontextmanager
        async def _fake_publisher(_context: object, **_kwargs: object):
            yield _FakePublisher()

        async def run() -> None:
            with mock.patch.object(AgentWorkflowRunner, "publisher_from_activity", side_effect=_fake_publisher):
                obs = BatchedStreamObserver(object(), model="gemini-4-hydrogen")  # type: ignore[arg-type]
                async with obs:
                    pass
                self.assertEqual(len(published), 2)
                started, ended = published
                self.assertIsInstance(started, ModelInteractionStarted)
                self.assertIsInstance(ended, ModelInteractionEnded)
                self.assertEqual(started.model, "gemini-4-hydrogen")
                self.assertEqual(started.model_interaction_id, obs._model_interaction_id)
                self.assertEqual(ended.model_interaction_id, obs._model_interaction_id)

        asyncio.run(run())

    def test_adapter_helpers_exist(self) -> None:
        """per_run_toolset reuses the harness adapter's private schema and runner helpers."""
        from temporal_agent_kit.ai_sdks import pydantic_ai as h

        self.assertTrue(callable(getattr(h, "_tool_schema", None)))
        self.assertTrue(callable(getattr(h, "_runner_from_ctx", None)))

    def test_tool_output_published_as_model_text(self) -> None:
        """tool_end carries str(result) (kit_ext._install_tool_output_text), at both call sites."""
        from pydantic import BaseModel
        from temporal_agent_kit import agent_workflow

        import simple_chat_agent.agent.kit_ext  # noqa: F401 - installs the text output

        class Result(BaseModel):
            path: str

            def __str__(self) -> str:
                return f"Created {self.path}."

        self.assertEqual(agent_workflow._tool_output_json("write_file", Result(path="a.py")), "Created a.py.")
        for defn in (agent_workflow.tool_defn, agent_workflow.activity_tool_defn):
            self.assertIn("_tool_output_json(tool_name, result)", inspect.getsource(defn))


class PydanticAIInternals(unittest.TestCase):
    def test_usage_extract_keeps_tokens_and_reasoning(self) -> None:
        """Pydantic AI 2.71 keeps genai-prices' reasoning tokens (the fix kit_ext carried for
        Pydantic AI 2.14 to 2.53 is gone); agent_telemetry.usage_from_response reads them."""
        from pydantic_ai.usage import RequestUsage

        usage = RequestUsage.extract(
            {
                "model": "gpt-5.4-mini",
                "usage": {
                    "input_tokens": 8,
                    "input_tokens_details": {"cached_tokens": 3},
                    "output_tokens": 6,
                    "output_tokens_details": {"reasoning_tokens": 2},
                    "total_tokens": 14,
                },
            },
            provider="openai",
            provider_url="https://api.openai.com/v1/",
            provider_fallback="openai",
            api_flavor="responses",
        )
        self.assertEqual(
            (usage.input_tokens, usage.output_tokens, usage.cache_read_tokens, usage.output_reasoning_tokens),
            (8, 6, 3, 2),
        )

    def test_temporal_agent_event_handler_property(self) -> None:
        from pydantic_ai.durable_exec.temporal import TemporalAgent

        self.assertIsInstance(inspect.getattr_static(TemporalAgent, "event_stream_handler"), property)
        self.assertIn(
            "_call_event_stream_handler_activity", inspect.getsource(TemporalAgent.event_stream_handler.fget)
        )

    def test_runtime_toolset_opt_out_key(self) -> None:
        from pydantic_ai.durable_exec.temporal import _agent

        self.assertIn("tool_config_key='temporal'", inspect.getsource(_agent))

    def test_google_gemini_4_uses_v1beta_and_thinking_level(self) -> None:
        from unittest import mock

        from pydantic_ai.models import ModelRequestParameters

        from simple_chat_agent.agent.contracts import ModelChoice
        from simple_chat_agent.agent.model_registry import _build, settings_for

        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": "test-key-not-used"}):
            for model_id in ("gemini-4-hydrogen", "gemini-4-neon"):
                m = _build("google", model_id)
                self.assertEqual(m.client._api_client._http_options.api_version, "v1beta")
                s = settings_for(ModelChoice(provider="google", model=model_id, effort="medium"), session_id="s1")
                self.assertEqual(s["max_tokens"], 65_536)
                self.assertEqual(s["thinking"], "medium")
                translated = m._translate_thinking(s, ModelRequestParameters(thinking="medium"))
                self.assertEqual(translated["include_thoughts"], True)
                self.assertEqual(translated["thinking_level"], "MEDIUM")


class CloseWithNote(unittest.TestCase):
    def test_closes_tool_calls_and_alternates(self) -> None:
        from pydantic_ai.messages import (
            ModelRequest,
            ModelResponse,
            TextPart,
            ToolCallPart,
            ToolReturnPart,
            UserPromptPart,
        )

        from simple_chat_agent.agent.kit_ext import close_with_note

        history = [
            ModelRequest(parts=[UserPromptPart("do it")]),
            ModelResponse(parts=[TextPart("ok"), ToolCallPart("write_file", {"path": "a"}, tool_call_id="t1")]),
        ]
        out = close_with_note(history, tool_note="stopped", user_note="I stopped")
        self.assertIsInstance(out[-1], ModelRequest)
        kinds = [type(p) for p in out[-1].parts]
        self.assertEqual(kinds, [ToolReturnPart, UserPromptPart])
        self.assertEqual(out[-1].parts[0].tool_call_id, "t1")

        pending = [ModelRequest(parts=[UserPromptPart("do it")])]
        out = close_with_note(pending, tool_note="x", user_note="I stopped")
        self.assertEqual(len(out), 1)
        self.assertEqual([p.content for p in out[0].parts], ["do it", "I stopped"])



class ToolFailureText(unittest.TestCase):
    def test_activity_failure_reaches_the_model_as_its_reason(self) -> None:
        # P5 (P3 deferred): "notes/c.txt does not exist.", not "Activity task failed".
        from temporalio.api.enums.v1 import RetryState
        from temporalio.exceptions import ActivityError, ApplicationError

        from simple_chat_agent.agent.kit_ext import tool_failure_text

        cause = ApplicationError("notes/c.txt does not exist.", type="Workspace_not_found", non_retryable=True)
        err = ActivityError(
            "Activity task failed", scheduled_event_id=1, started_event_id=2, identity="w",
            activity_type="read_file", activity_id="1", retry_state=RetryState.RETRY_STATE_NON_RETRYABLE_FAILURE,
        )
        err.__cause__ = cause
        self.assertEqual(tool_failure_text(err), "notes/c.txt does not exist.")
        self.assertEqual(tool_failure_text(cause), "notes/c.txt does not exist.")
        self.assertEqual(tool_failure_text(ValueError("bad args")), "bad args")


if __name__ == "__main__":
    unittest.main()
