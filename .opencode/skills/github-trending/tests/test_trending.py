"""github-trending 脚本的单元测试。

默认 pytest 只收集仓库根 ``tests/``，本文件需显式指定路径运行：

    python -m unittest discover -s .opencode/skills/github-trending/tests -v
"""

from __future__ import annotations

import importlib.util
import io
import json
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import httpx
from jsonschema.exceptions import ValidationError

_MODULE_PATH = (
    Path(__file__).resolve().parent.parent / "scripts" / "trending.py"
)
_SPEC = importlib.util.spec_from_file_location("github_trending", _MODULE_PATH)
assert _SPEC is not None and _SPEC.loader is not None
trending = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = trending
_SPEC.loader.exec_module(trending)

_TRENDING_HTML = """
<div>
  <article class="Box-row">
    <h2 class="h3 lh-condensed">
      <a href="/langgenius/dify">langgenius / dify</a>
    </h2>
    <p class="col-9 color-fg-muted my-1 pr-4">
      Production-ready platform for <em>agentic</em> workflow development.
    </p>
    <span itemprop="programmingLanguage">TypeScript</span>
    <a href="/langgenius/dify/stargazers">
      <svg></svg>
      12,345
    </a>
  </article>
  <article class="Box-row">
    <h2><a href="/foo/bar">foo / bar</a></h2>
    <p class="col-9">A plain tool.</p>
    <a href="/foo/bar/stargazers">9</a>
  </article>
  <article class="NotTrending">
    <h2><a href="/skip/me">skip / me</a></h2>
  </article>
</div>
"""

_REPO_HTML = """
<div class="topics">
  <a class="topic-tag" href="/topics/AI">AI</a>
  <a class="topic-tag" href="/topics/ai-agents">ai-agents</a>
  <a class="topic-tag" href="/topics/ai">ai</a>
  <a href="/topics">Topics</a>
</div>
"""


class ParseStarsTest(unittest.TestCase):
    def test_commas_and_suffixes(self) -> None:
        self.assertEqual(trending.parse_stars(" 12,345 "), 12345)
        self.assertEqual(trending.parse_stars("1.2k"), 1200)
        self.assertEqual(trending.parse_stars("2m"), 2_000_000)

    def test_invalid_returns_zero(self) -> None:
        self.assertEqual(trending.parse_stars(""), 0)
        self.assertEqual(trending.parse_stars("n/a"), 0)


class ParseTrendingTest(unittest.TestCase):
    def test_extracts_fields(self) -> None:
        items = trending.parse_trending(_TRENDING_HTML)
        self.assertEqual(
            [item["name"] for item in items], ["langgenius/dify", "foo/bar"]
        )
        first = items[0]
        self.assertEqual(first["url"], "https://github.com/langgenius/dify")
        self.assertEqual(first["stars"], 12345)
        self.assertEqual(
            first["description"],
            "Production-ready platform for agentic workflow development.",
        )

    def test_respects_limit(self) -> None:
        items = trending.parse_trending(_TRENDING_HTML, limit=1)
        self.assertEqual(len(items), 1)

    def test_empty_html(self) -> None:
        self.assertEqual(trending.parse_trending(""), [])


class ParseTopicsTest(unittest.TestCase):
    def test_dedupes_and_lowercases(self) -> None:
        self.assertEqual(
            trending.parse_topics(_REPO_HTML), ["ai", "ai-agents"]
        )

    def test_no_topics(self) -> None:
        self.assertEqual(trending.parse_topics("<html></html>"), [])


class HasAiTopicTest(unittest.TestCase):
    def test_matches(self) -> None:
        self.assertTrue(trending.has_ai_topic(["ai-agents"]))
        self.assertTrue(trending.has_ai_topic(["llm"]))
        self.assertTrue(trending.has_ai_topic(["ml"]))
        self.assertTrue(trending.has_ai_topic(["agent"]))

    def test_does_not_match_substrings(self) -> None:
        self.assertFalse(trending.has_ai_topic(["html"]))
        self.assertFalse(trending.has_ai_topic(["machine-learning"]))
        self.assertFalse(trending.has_ai_topic([]))


class ValidateOutputTest(unittest.TestCase):
    def test_accepts_valid(self) -> None:
        trending.validate_output(
            [
                {
                    "name": "langgenius/dify",
                    "url": "https://github.com/langgenius/dify",
                    "stars": 1,
                    "topics": ["ai"],
                    "description": "",
                }
            ]
        )

    def test_rejects_missing_field(self) -> None:
        with self.assertRaises(ValidationError):
            trending.validate_output([{"name": "langgenius/dify"}])


class BuildOutputTest(unittest.TestCase):
    def test_network_failure_returns_empty(self) -> None:
        async def boom() -> list[dict]:
            raise httpx.ConnectError("unreachable")

        with mock.patch.object(trending, "collect", boom):
            self.assertEqual(trending.build_output(), [])

    def test_invalid_result_returns_empty(self) -> None:
        async def bad() -> list[dict]:
            return [{"name": "x/y"}]

        with mock.patch.object(trending, "collect", bad):
            self.assertEqual(trending.build_output(), [])


class MainTest(unittest.TestCase):
    def test_prints_json_array(self) -> None:
        item = {
            "name": "langgenius/dify",
            "url": "https://github.com/langgenius/dify",
            "stars": 1,
            "topics": ["ai"],
            "description": "",
        }
        buffer = io.StringIO()
        with mock.patch.object(trending, "build_output", return_value=[item]):
            with redirect_stdout(buffer):
                code = trending.main()
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(buffer.getvalue()), [item])


if __name__ == "__main__":
    unittest.main()
