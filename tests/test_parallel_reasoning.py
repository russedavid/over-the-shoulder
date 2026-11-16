import json
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from otsc.code_rendering import draft_document
from otsc.context import ContextStore
from otsc.models import Artifact, Assistance, ConversationResponse, LineAnnotation, NoAnswerUpdate
from otsc.parallel_reasoning import ParallelReasoningProvider, category_provider, completed_preview
from otsc.provider_status import ResponseIncomplete
from otsc.scheduler import Cancellation, Cancelled
from otsc.settings import ModelChoice, Settings


def answer(text, lane="quick"):
    if lane == "quick":
        return Assistance(
            task="Reply",
            summary="",
            conversation=[ConversationResponse(source_id="", action="answer", text=text, artifact_effect="")],
            artifacts=[],
            observed_files=[],
            open_questions=[],
        )
    return Assistance(
        task="Code",
        summary="",
        conversation=[],
        observed_files=[],
        open_questions=[],
        artifacts=[
            Artifact(
                id="code",
                title="Code",
                kind="code",
                content=text,
                language="python",
                path="",
                basis="example",
                source_ids=[],
                annotations=[],
                nodes=[],
                edges=[],
            )
        ],
    )


class Provider:
    choice = ModelChoice(provider="codex", model="synthetic")

    def __init__(self, function):
        self.function = function
        self.token = None

    def generate(self, snapshot, lane, token, progress):
        self.token = token
        return self.function(token, progress)


class ParallelReasoningTests(unittest.TestCase):
    def setUp(self):
        self.snapshot = ContextStore().snapshot()
        self.parent = Cancellation()
        self.messages = []
        self.pool = ThreadPoolExecutor(max_workers=1)
        self.addCleanup(self.pool.shutdown, wait=True)
        self.addCleanup(self.parent.cancel)

    def wait(self, event):
        self.assertTrue(event.wait(2), "Timed out waiting for the coordinated test event")

    def test_first_preferred_text_replaces_fast_before_preferred_finishes_and_ignores_late_fast(self):
        both = threading.Barrier(2)
        fast_visible, release_preferred, preferred_visible, finish = [threading.Event() for _ in range(4)]

        def fast(token, progress):
            both.wait(2)
            progress("Reply draft: fast answer")
            self.wait(preferred_visible)
            # Deliberately ignore cancellation to verify that late events cannot win.
            progress("Reply draft: late fast text")
            return answer("late fast result")

        def preferred(token, progress):
            both.wait(2)
            progress('Draft: {"decision":')
            self.wait(release_preferred)
            progress("Reply draft: m")
            self.wait(finish)
            progress("Reply draft: preferred answer")
            return answer("preferred answer")

        def display(message):
            self.messages.append(message)
            if message == "Reply draft: fast answer":
                fast_visible.set()
            if message == "Reply draft: m":
                preferred_visible.set()

        provider = ParallelReasoningProvider(Provider(fast), Provider(preferred))
        future = self.pool.submit(provider.generate, self.snapshot, "quick", self.parent, display)
        self.wait(fast_visible)
        self.assertEqual(self.messages, ["Reply draft: fast answer"])
        release_preferred.set()
        self.wait(preferred_visible)
        self.assertFalse(future.done())
        self.assertTrue(provider.providers["fast"].token.event.is_set())
        finish.set()
        result = future.result(2)
        self.assertEqual(result.conversation[0].text, "preferred answer")
        self.assertFalse(any("late fast" in m for m in self.messages))

    def test_preferred_can_win_first(self):
        visible = threading.Event()

        def fast(token, progress):
            self.wait(visible)
            progress("Reply draft: fast")
            return answer("fast")

        def preferred(token, progress):
            progress("Reply draft: preferred")
            return answer("preferred")

        def display(message):
            self.messages.append(message)
            visible.set()

        result = ParallelReasoningProvider(Provider(fast), Provider(preferred)).generate(
            self.snapshot, "quick", self.parent, display
        )
        self.assertEqual(result.conversation[0].text, "preferred")
        self.assertTrue(all("fast" not in m for m in self.messages))

    def test_fast_complete_stays_available_if_preferred_fails_before_content(self):
        def preferred(token, progress):
            raise RuntimeError("transport failed")

        result = ParallelReasoningProvider(Provider(lambda t, p: answer("fast complete")), Provider(preferred)).generate(
            self.snapshot, "quick", self.parent, self.messages.append
        )
        self.assertEqual(result.conversation[0].text, "fast complete")
        self.assertEqual(self.messages, ["Reply draft: fast complete"])

    def test_preferred_failure_after_content_preserves_preferred_draft_without_rollback(self):
        fast_visible = threading.Event()

        def preferred(token, progress):
            self.wait(fast_visible)
            progress("Reply draft: preferred partial")
            raise RuntimeError("connection lost")

        def display(message):
            self.messages.append(message)
            fast_visible.set()

        with self.assertRaises(ResponseIncomplete):
            ParallelReasoningProvider(Provider(lambda t, p: answer("fast complete")), Provider(preferred)).generate(
                self.snapshot, "quick", self.parent, display
            )
        self.assertEqual(self.messages[-1], "Reply draft: preferred partial")

    def test_no_change_and_missing_stream_results(self):
        for fast, preferred, expected in [
            (NoAnswerUpdate(reason="same"), answer("preferred"), "preferred"),
            (answer("fast"), NoAnswerUpdate(reason="same"), "fast"),
        ]:
            with self.subTest(expected=expected):
                result = ParallelReasoningProvider(Provider(lambda t, p: fast), Provider(lambda t, p: preferred)).generate(
                    self.snapshot, "quick", self.parent, self.messages.append
                )
                self.assertEqual(result.conversation[0].text, expected)
        result = ParallelReasoningProvider(
            Provider(lambda t, p: NoAnswerUpdate(reason="same")), Provider(lambda t, p: NoAnswerUpdate(reason="same"))
        ).generate(self.snapshot, "quick", self.parent, self.messages.append)
        self.assertIsInstance(result, NoAnswerUpdate)

    def test_parent_cancels_both_requests(self):
        started = threading.Barrier(3)

        def blocked(token, progress):
            started.wait(2)
            token.event.wait(2)
            token.check()

        fast, preferred = Provider(blocked), Provider(blocked)
        future = self.pool.submit(
            ParallelReasoningProvider(fast, preferred).generate, self.snapshot, "quick", self.parent, self.messages.append
        )
        started.wait(2)
        self.parent.cancel()
        with self.assertRaises(Cancelled):
            future.result(2)
        self.assertTrue(fast.token.event.is_set() and preferred.token.event.is_set())

    def test_complete_fast_work_includes_annotations_and_supporting_example(self):
        response = answer("total = 1\n", "deep")
        response.artifacts[0].annotations = [LineAnnotation(line=1, explanation="Initialize total.")]
        response.artifacts.append(
            Artifact(
                id="example",
                title="Example",
                kind="explanation",
                content="Start with total = 1.",
                basis="discussion",
                language="",
                path="",
                source_ids=[],
                annotations=[],
                nodes=[],
                edges=[],
            )
        )
        data = json.loads(completed_preview(response, "deep")[12:])
        document, _ = draft_document(self.snapshot, data, comments=True)
        self.assertTrue(any("Initialize total" in row.text for row in document.rows))
        self.assertTrue(any("Start with total" in row.text for row in document.rows))
        self.assertEqual(data["content"], "total = 1\n")

    def test_work_metadata_does_not_trigger_handoff(self):
        fast_seen, allow_preferred, preferred_seen, finish = [threading.Event() for _ in range(4)]

        def fast(token, progress):
            return answer("fast = 1\n", "deep")

        def preferred(token, progress):
            progress('Work draft: {"content":"","title":"Plan"}')
            progress('Work draft: {"content":"null"}')
            progress('Work draft: {"content":"```","presentation":"code"}')
            progress('Work draft: {"content":"# ","presentation":"text"}')
            self.wait(allow_preferred)
            progress('Work draft: {"content":"m","presentation":"code"}')
            self.wait(finish)
            return answer("preferred = 2\n", "deep")

        def display(message):
            self.messages.append(message)
            content = json.loads(message[12:])["content"]
            if content == "fast = 1\n":
                fast_seen.set()
            if content == "m":
                preferred_seen.set()

        future = self.pool.submit(
            ParallelReasoningProvider(Provider(fast), Provider(preferred)).generate,
            self.snapshot,
            "deep",
            self.parent,
            display,
        )
        self.wait(fast_seen)
        self.assertEqual(len(self.messages), 1)
        allow_preferred.set()
        self.wait(preferred_seen)
        self.assertFalse(future.done())
        finish.set()
        self.assertEqual(future.result(2).artifacts[0].content, "preferred = 2\n")

    def test_factory_isolates_both_transports_and_preserves_fast(self):
        settings = Settings(parallel_reasoning=True,
                            quick=ModelChoice(provider="codex", model="synthetic", reasoning="high", fast_mode=True))
        created = []

        class Base:
            def __init__(self, choice, scope):
                self.choice = choice
                self.scope = scope

            def generate_json(self, *args, **kwargs):
                pass

        def make(choice, credentials, *, transport_scope=""):
            created.append((choice, transport_scope))
            return Base(choice, transport_scope)

        with patch("otsc.providers.provider_for", side_effect=make):
            provider = category_provider(settings, None, "quick")
        self.assertIsInstance(provider, ParallelReasoningProvider)
        self.assertEqual(
            [(x.model, x.reasoning, scope, x.fast_mode) for x, scope in created],
            [("gpt-6.1-terra", "low", "fast", True), ("synthetic", "high", "preferred", True)],
        )
        self.assertEqual(settings.quick.reasoning, "high")

    def test_answer_and_preparation_each_use_one_sol_medium_fast_request(self):
        class Base:
            def __init__(self, choice):
                self.choice = choice

            def generate_json(self, *args, **kwargs):
                pass

        for lane in ("quick", "deep"):
            for preparing in (False, True):
                with self.subTest(lane=lane, preparing=preparing):
                    created = []

                    def make(choice, credentials, *, transport_scope=""):
                        created.append((choice.model, choice.reasoning, choice.service_tier, transport_scope))
                        return Base(choice)

                    with patch("otsc.providers.provider_for", side_effect=make):
                        provider = category_provider(Settings(), None, lane, preparing=preparing)
                    self.assertNotIsInstance(provider, ParallelReasoningProvider)
                    self.assertEqual(created, [("gpt-6.2-sol", "medium", "priority", "")])

    def test_disabled_parallel_mode_and_visuals_make_one_configured_request(self):
        for lane, enabled in (("quick", False), ("deep", False), ("visual", True)):
            with self.subTest(lane=lane):
                with patch("otsc.providers.provider_for", return_value=object()) as factory:
                    provider = category_provider(Settings(parallel_reasoning=enabled), None, lane)
                self.assertNotIsInstance(provider, ParallelReasoningProvider)
                self.assertEqual(factory.call_count, 1)
                self.assertEqual(factory.call_args.kwargs["transport_scope"], "")
                self.assertEqual(factory.call_args.args[0].model, "gpt-6.2-sol")

    def test_combined_deep_routes_visual_planning_to_planner_model_not_heavy_deep_model(self):
        settings = Settings(
            combined_deep=True,
            deep=ModelChoice(provider="codex", model="gpt-6.2-astra", reasoning="xhigh", fast_mode=True),
            planner=ModelChoice(provider="codex", model="gpt-6.2-sol", reasoning="medium", fast_mode=True),
        )
        with patch("otsc.providers.provider_for", return_value=object()) as factory:
            category_provider(settings, None, "visual")
        self.assertEqual(factory.call_count, 1)
        chosen = factory.call_args.args[0]
        self.assertEqual((chosen.model, chosen.reasoning), ("gpt-6.2-sol", "medium"))

    def test_fast_codex_choice_does_not_inherit_a_custom_api_endpoint(self):
        settings = Settings(parallel_reasoning=True, quick=ModelChoice(provider="compatible", model="custom-api",
                                             base_url="https://example.com/v1", reasoning="high"))
        with patch("otsc.providers.provider_for", return_value=object()) as factory:
            category_provider(settings, None, "quick")
        fast, preferred = [call.args[0] for call in factory.call_args_list]
        self.assertEqual((fast.provider, fast.model, fast.base_url, fast.reasoning, fast.fast_mode),
                         ("codex", "gpt-6.1-terra", "", "low", True))
        self.assertEqual(preferred, settings.quick)

    def test_formatting_prefix_does_not_replace_say_but_complete_literal_is_delivered(self):
        from otsc.parallel_reasoning import visible_content

        self.assertFalse(visible_content("Reply draft: **", "quick"))
        self.assertFalse(visible_content('Work draft: {"content":"[","complete":false}', "deep"))
        self.assertTrue(visible_content('Work draft: {"content":"[]","complete":true}', "deep"))
        result = ParallelReasoningProvider(
            Provider(lambda t, p: answer("fast", "deep")),
            Provider(lambda t, p: answer("[]", "deep")),
        ).generate(self.snapshot, "deep", self.parent, self.messages.append)
        self.assertEqual(result.artifacts[0].content, "[]")


class ParallelTransportTests(unittest.TestCase):
    def test_fixed_transport_scopes_are_separate(self):
        from otsc.codex_server import close_servers, server_for
        from otsc.providers import HTTPProvider

        self.addCleanup(close_servers)
        self.assertIsNot(server_for("quick", "fast"), server_for("quick", "preferred"))
        self.assertIsNot(server_for("deep", "fast"), server_for("deep", "preferred"))
        self.assertIs(server_for("quick", "fast"), server_for("quick", "fast"))
        self.assertIs(server_for("quick", "low"), server_for("quick", "fast"))
        self.assertIs(server_for("deep", "medium"), server_for("deep", "preferred"))
        self.assertIs(server_for("quick", "unbounded"), server_for("quick"))
        fast = HTTPProvider(ModelChoice(provider="openai", model="synthetic"), transport_scope="fast")
        preferred = HTTPProvider(ModelChoice(provider="openai", model="synthetic"), transport_scope="preferred")
        self.assertIsNot(fast.context_for("quick"), preferred.context_for("quick"))

    def test_preparation_completes_both_children_without_publishing(self):
        from otsc.preparation import PreparationComplete

        ready = threading.Barrier(2)

        def prepare(token, progress):
            ready.wait(2)
            raise PreparationComplete()

        messages = []
        response = ParallelReasoningProvider(Provider(prepare), Provider(prepare), preparing=True).generate(
            ContextStore().snapshot(), "quick", Cancellation(), messages.append
        )
        self.assertIsInstance(response, NoAnswerUpdate)
        self.assertEqual(messages, [])

    def test_failed_child_context_is_invalidated_before_fallback(self):
        class Failure(Provider):
            invalidated = False

            def invalidate_context(self, snapshot, lane):
                self.invalidated = True

        def fail(token, progress):
            raise ValueError("Incomplete working answer")

        failed = Failure(fail)
        result = ParallelReasoningProvider(Provider(lambda t, p: answer("fast")), failed).generate(
            ContextStore().snapshot(), "quick", Cancellation(), lambda message: None
        )
        self.assertEqual(result.conversation[0].text, "fast")
        self.assertTrue(failed.invalidated)

    def test_empty_preferred_result_cannot_erase_a_visible_fast_answer(self):
        messages = []
        result = ParallelReasoningProvider(
            Provider(lambda t, p: answer("fast")), Provider(lambda t, p: answer(""))
        ).generate(ContextStore().snapshot(), "quick", Cancellation(), messages.append)
        self.assertEqual(result.conversation[0].text, "fast")
        self.assertTrue(all(message == "Reply draft: fast" for message in messages))

    def test_cleanup_failure_does_not_prevent_fast_fallback(self):
        class Failure(Provider):
            def invalidate_context(self, snapshot, lane):
                raise OSError("cleanup failed")

        def fail(token, progress):
            raise ValueError("no answer")

        result = ParallelReasoningProvider(Provider(lambda t, p: answer("fast")), Failure(fail)).generate(
            ContextStore().snapshot(), "quick", Cancellation(), lambda message: None
        )
        self.assertEqual(result.conversation[0].text, "fast")
