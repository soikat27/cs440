"""Contract checks for intent-based tool routing and retrieval safeguards."""
import unittest

from server.llm.prompt import SYSTEM_INSTRUCTION
from server.llm.tools import SEARCH_KNOWLEDGE_DECLARATION

# Documented routing contract (prompt/tool wording; not a live LLM eval):
# "What are the Math major requirements?" → search_knowledge
# "Is CS 324 open in Fall 2026?" → SQLite
# "What is CS 324 about?" → search_knowledge
# "What is CS 324 about, and is it open?" → Both
# "Hello!" → Neither


class PromptRoutingContractTests(unittest.TestCase):
    def test_prompt_encodes_intent_routing_table(self):
        text = SYSTEM_INSTRUCTION
        self.assertIn("Choose tools by what the student wants", text)
        self.assertIn("SQLite only", text)
        self.assertIn("search_knowledge", text)
        self.assertIn("Greetings and chit-chat → no tools", text)
        self.assertIn("introduction that only shares background", text)
        self.assertIn("do not burn the tool budget", text)
        self.assertIn("needs both meaning and schedule facts", text)
        self.assertIn("Do not call\n  search_knowledge for those alone", text)

    def test_prompt_allows_short_contextual_rewrite_and_bans_seo(self):
        text = SYSTEM_INSTRUCTION
        self.assertIn("rewrite briefly to add conversation context", text)
        self.assertIn("Mathematics minor requirements", text)
        self.assertIn("site:", text)
        self.assertIn("OR/AND", text)

    def test_prompt_requires_search_before_unavailable_and_one_retry(self):
        text = SYSTEM_INSTRUCTION
        self.assertIn(
            "unless you already called\nsearch_knowledge this turn",
            text,
        )
        self.assertIn("retry once with a simpler query", text)

    def test_search_knowledge_tool_matches_routing_and_query_rules(self):
        description = SEARCH_KNOWLEDGE_DECLARATION["description"]
        query_help = SEARCH_KNOWLEDGE_DECLARATION["parameters_json_schema"][
            "properties"
        ]["query"]["description"]
        self.assertIn("what a course is about", description)
        self.assertIn("seats, sections, times", description)
        self.assertIn("site:", description)
        self.assertIn("retry", description)
        self.assertIn("conversation context", description)
        self.assertIn("SEO operators", query_help)


if __name__ == "__main__":
    unittest.main()
