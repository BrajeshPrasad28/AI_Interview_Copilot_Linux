import unittest
from unittest.mock import MagicMock, patch

from ai_engine import InterviewAIEngine


class TestAIProviderFailover(unittest.TestCase):
    def setUp(self):
        self.engine = InterviewAIEngine(gemini_key="", groq_key="")

    def test_search_first_gemini_failure_falls_back_to_groq(self):
        self.engine.client = object()
        self.engine.groq_client = object()
        self.engine.google_search_enabled = True
        answer = {"success": True, "answer": "Groq response", "provider": "Groq"}

        with patch.object(self.engine, "_call_gemini_chat", return_value=None) as gemini, \
             patch.object(self.engine, "_call_groq_chat", return_value=answer) as groq:
            result = self.engine.ask_question("Explain this query.")

        gemini.assert_called_once()
        groq.assert_called_once()
        self.assertEqual(result["answer"], "Groq response")
        self.assertEqual(result["provider"], "Groq")

    def test_non_search_groq_failure_is_not_repeated_after_gemini_failure(self):
        self.engine.client = object()
        self.engine.groq_client = object()
        self.engine.google_search_enabled = False

        with patch.object(self.engine, "_call_groq_chat", return_value=None) as groq, \
             patch.object(self.engine, "_call_gemini_chat", return_value=None) as gemini:
            result = self.engine.ask_question("Explain this query.")

        groq.assert_called_once()
        gemini.assert_called_once()
        self.assertFalse(result["success"])

    def test_preflight_falls_back_to_groq_without_mutating_history(self):
        groq_client = MagicMock()
        groq_response = MagicMock()
        groq_response.choices = [MagicMock(message=MagicMock(content="OK"))]
        groq_client.chat.completions.create.return_value = groq_response
        gemini_client = MagicMock()
        gemini_client.models.generate_content.side_effect = RuntimeError("Gemini quota exceeded")
        self.engine.client = gemini_client
        self.engine.groq_client = groq_client
        self.engine.google_search_enabled = True
        self.engine.conversation_history = [{"role": "user", "content": "previous"}]
        previous_history = list(self.engine.conversation_history)

        self.assertIsNone(self.engine.check_availability())

        expected_gemini_attempts = 1 + sum(
            model != self.engine.gemini_primary_model
            for model in self.engine.gemini_fallback_models
        )
        self.assertEqual(gemini_client.models.generate_content.call_count, expected_gemini_attempts)
        groq_client.chat.completions.create.assert_called_once()
        self.assertEqual(self.engine.conversation_history, previous_history)


if __name__ == "__main__":
    unittest.main()
