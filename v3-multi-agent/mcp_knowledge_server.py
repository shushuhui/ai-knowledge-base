"""本地知识库 MCP Server。

通过 JSON-RPC 2.0 over stdio 暴露三个工具：

- ``search_articles``：按关键词搜索文章标题与摘要。
- ``get_article``：按文章 ID 获取完整 JSON。
- ``knowledge_stats``：返回文章总数、来源分布与热门标签。

仅使用 Python 标准库，stdout 只输出 JSON-RPC 消息，日志一律写入 stderr。
"""

from __future__ import annotations

import json
import logging
import sys
from collections import Counter
from collections.abc import Mapping
from pathlib import Path
from typing import Any

logger = logging.getLogger("knowledge_mcp")

DEFAULT_PROTOCOL_VERSION = "2024-11-05"
SERVER_NAME = "knowledge-base-mcp"
SERVER_VERSION = "0.1.0"
MAX_SEARCH_LIMIT = 50
MAX_TOP_TAGS = 10

_PARSE_ERROR = -32700
_INVALID_REQUEST = -32600
_METHOD_NOT_FOUND = -32601
_INVALID_PARAMS = -32602
_INTERNAL_ERROR = -32603

_TOOLS: tuple[dict[str, Any], ...] = (
    {
        "name": "search_articles",
        "description": "按关键词搜索知识库文章的标题和摘要，返回最相关的文章。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "keyword": {
                    "type": "string",
                    "description": "搜索关键词，支持中英文子串匹配。",
                },
                "limit": {
                    "type": "integer",
                    "description": "最多返回条数，默认 5，最大 50。",
                    "minimum": 1,
                    "maximum": MAX_SEARCH_LIMIT,
                    "default": 5,
                },
            },
            "required": ["keyword"],
            "additionalProperties": False,
        },
    },
    {
        "name": "get_article",
        "description": "按文章 ID 获取知识库中的完整文章 JSON。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "article_id": {
                    "type": "string",
                    "description": "文章 ID，例如 gh-676672661 或 hn-50151390。",
                }
            },
            "required": ["article_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "knowledge_stats",
        "description": "返回知识库统计：文章总数、来源分布和热门标签。",
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
)


class RpcError(Exception):
    """JSON-RPC 请求处理错误。

    Attributes:
        code: JSON-RPC 错误码。
    """

    def __init__(self, code: int, message: str) -> None:
        """初始化 RPC 错误。

        Args:
            code: JSON-RPC 错误码。
            message: 错误描述。
        """
        super().__init__(message)
        self.code = code


class KnowledgeBase:
    """读取并搜索 ``knowledge/articles/`` 下的文章 JSON。"""

    def __init__(self, articles_dir: Path) -> None:
        """初始化知识库。

        Args:
            articles_dir: 文章 JSON 目录。
        """
        self._articles_dir = articles_dir
        self._articles: list[dict[str, Any]] = []
        self._by_id: dict[str, dict[str, Any]] = {}
        self._signature: tuple[tuple[str, int, int], ...] | None = None

    def _directory_signature(self) -> tuple[tuple[str, int, int], ...]:
        """计算文章目录的轻量指纹，用于缓存失效判断。

        Returns:
            ``(文件名, mtime_ns, size)`` 元组序列；目录不存在时为空。
        """
        if not self._articles_dir.exists():
            return ()
        try:
            paths = sorted(self._articles_dir.glob("*.json"))
        except OSError:
            return ()
        signature: list[tuple[str, int, int]] = []
        for path in paths:
            try:
                stat = path.stat()
            except OSError:
                continue
            signature.append((path.name, stat.st_mtime_ns, stat.st_size))
        return tuple(signature)

    def _ensure_loaded(self) -> None:
        """按需加载文章，目录变化时自动刷新缓存。"""
        signature = self._directory_signature()
        if signature == self._signature:
            return
        articles: list[dict[str, Any]] = []
        by_id: dict[str, dict[str, Any]] = {}
        for path in sorted(self._articles_dir.glob("*.json")):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                logger.warning("跳过无法解析的文章 %s: %s", path.name, exc)
                continue
            if not isinstance(data, dict):
                logger.warning("跳过非对象文章 %s", path.name)
                continue
            article_id = data.get("id")
            if not isinstance(article_id, str) or not article_id:
                logger.warning("跳过缺少 id 的文章 %s", path.name)
                continue
            if article_id in by_id:
                logger.warning("跳过重复 ID %s 的文章 %s", article_id, path.name)
                continue
            by_id[article_id] = data
            articles.append(data)
        self._articles = articles
        self._by_id = by_id
        self._signature = signature
        logger.info("已加载 %d 篇文章：%s", len(articles), self._articles_dir)

    def search(self, keyword: str, limit: int) -> dict[str, Any]:
        """按关键词搜索标题和摘要。

        Args:
            keyword: 搜索关键词。
            limit: 最多返回条数。

        Returns:
            包含关键词、命中总数和文章摘要的字典。

        Raises:
            ValueError: 关键词为空或 limit 非法。
        """
        normalized = keyword.strip()
        if not normalized:
            raise ValueError("keyword 不能为空")
        if limit < 1:
            raise ValueError("limit 必须大于 0")
        limit = min(limit, MAX_SEARCH_LIMIT)
        self._ensure_loaded()
        terms = [term for term in normalized.casefold().split() if term]
        phrase = normalized.casefold()
        scored: list[tuple[int, dict[str, Any]]] = []
        for article in self._articles:
            title = str(article.get("title") or "").casefold()
            summary = str(article.get("summary") or "").casefold()
            haystack = f"{title}\n{summary}"
            if not all(term in haystack for term in terms):
                continue
            score = 0
            for term in terms:
                if term in title:
                    score += 3
                if term in summary:
                    score += 1
            if phrase in title:
                score += 5
            if phrase in summary:
                score += 3
            scored.append((score, article))
        scored.sort(
            key=lambda pair: (
                -pair[0],
                str(pair[1].get("title") or "").casefold(),
                str(pair[1].get("id") or ""),
            )
        )
        items = [self._article_summary(article) for _, article in scored[:limit]]
        return {
            "keyword": normalized,
            "count": len(scored),
            "articles": items,
        }

    def get_article(self, article_id: str) -> dict[str, Any] | None:
        """按 ID 获取完整文章。

        Args:
            article_id: 文章 ID。

        Returns:
            文章字典；不存在时返回 ``None``。
        """
        self._ensure_loaded()
        return self._by_id.get(article_id)

    def stats(self) -> dict[str, Any]:
        """返回知识库统计信息。

        Returns:
            包含总数、来源分布和热门标签的字典。
        """
        self._ensure_loaded()
        sources: Counter[str] = Counter()
        tags: Counter[str] = Counter()
        for article in self._articles:
            source = article.get("source")
            sources[str(source) if source else "unknown"] += 1
            raw_tags = article.get("tags")
            if isinstance(raw_tags, list):
                tags.update(str(tag) for tag in raw_tags if isinstance(tag, str))
        return {
            "total_articles": len(self._articles),
            "sources": dict(sources.most_common()),
            "top_tags": [
                {"tag": tag, "count": count}
                for tag, count in tags.most_common(MAX_TOP_TAGS)
            ],
        }

    @staticmethod
    def _article_summary(article: Mapping[str, Any]) -> dict[str, Any]:
        """提取搜索结果中的精简文章字段。

        Args:
            article: 完整文章字典。

        Returns:
            用于搜索结果的字段子集。
        """
        keys = (
            "id",
            "title",
            "source",
            "summary",
            "tags",
            "score",
            "status",
            "source_url",
        )
        summary = {key: article[key] for key in keys if key in article}
        if not isinstance(summary.get("tags"), list):
            summary["tags"] = []
        return summary


class JsonRpcServer:
    """处理 MCP JSON-RPC 2.0 over stdio 请求。"""

    def __init__(self, knowledge_base: KnowledgeBase) -> None:
        """初始化服务器。

        Args:
            knowledge_base: 知识库实例。
        """
        self._knowledge_base = knowledge_base
        self._running = True

    def serve(self) -> None:
        """从 stdin 逐行读取 JSON-RPC 消息并写入 stdout。"""
        for raw_line in sys.stdin:
            if not self._running:
                break
            line = raw_line.strip()
            if not line:
                continue
            try:
                payload = json.loads(line)
            except json.JSONDecodeError as exc:
                logger.warning("JSON 解析失败: %s", exc)
                self._send_error(None, _PARSE_ERROR, "Parse error")
                continue
            if isinstance(payload, list):
                self._send_error(
                    None, _INVALID_REQUEST, "Batch requests are not supported"
                )
                continue
            self._handle_message(payload)

    def _handle_message(self, message: Any) -> None:
        """处理单条 JSON-RPC 消息。

        Args:
            message: 已解析的消息对象。
        """
        if not isinstance(message, dict):
            self._send_error(None, _INVALID_REQUEST, "Invalid Request")
            return
        method = message.get("method")
        message_id = message.get("id")
        has_id = "id" in message
        params = message.get("params")
        if not isinstance(method, str):
            if has_id:
                self._send_error(message_id, _INVALID_REQUEST, "Invalid Request")
            return
        if not has_id:
            self._handle_notification(method)
            return
        try:
            result = self._dispatch(method, params)
        except RpcError as exc:
            self._send_error(message_id, exc.code, str(exc))
        except Exception:
            logger.exception("处理 %s 请求失败", method)
            self._send_error(message_id, _INTERNAL_ERROR, "Internal error")
        else:
            self._send_result(message_id, result)

    def _handle_notification(self, method: str) -> None:
        """处理无需响应的通知。

        Args:
            method: 通知方法名。
        """
        logger.debug("收到通知: %s", method)
        if method == "exit":
            self._running = False

    def _dispatch(self, method: str, params: Any) -> Any:
        """分发 JSON-RPC 方法。

        Args:
            method: 方法名。
            params: 请求参数。

        Returns:
            方法执行结果。

        Raises:
            RpcError: 方法不存在或参数非法。
        """
        if method == "initialize":
            return self._initialize(params)
        if method == "ping":
            return {}
        if method == "tools/list":
            return {"tools": list(_TOOLS)}
        if method == "tools/call":
            return self._call_tool(params)
        if method == "shutdown":
            self._running = False
            return {}
        raise RpcError(_METHOD_NOT_FOUND, f"Method not found: {method}")

    @staticmethod
    def _initialize(params: Any) -> dict[str, Any]:
        """处理 initialize 握手。

        Args:
            params: 客户端参数。

        Returns:
            MCP 初始化结果。

        Raises:
            RpcError: params 不是对象。
        """
        if params is not None and not isinstance(params, Mapping):
            raise RpcError(_INVALID_PARAMS, "initialize params 必须是对象")
        requested = params.get("protocolVersion") if params else None
        protocol_version = (
            requested
            if isinstance(requested, str) and requested
            else DEFAULT_PROTOCOL_VERSION
        )
        return {
            "protocolVersion": protocol_version,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            "instructions": "搜索本地 AI 知识库文章；使用 tools/list 查看工具。",
        }

    def _call_tool(self, params: Any) -> dict[str, Any]:
        """处理 tools/call 请求。

        Args:
            params: 包含 tool 名称与 arguments 的对象。

        Returns:
            MCP 工具调用结果。

        Raises:
            RpcError: 参数非法或工具不存在。
        """
        if not isinstance(params, Mapping):
            raise RpcError(_INVALID_PARAMS, "tools/call params 必须是对象")
        name = params.get("name")
        arguments = params.get("arguments", {})
        if arguments is None:
            arguments = {}
        if not isinstance(name, str) or not name:
            raise RpcError(_INVALID_PARAMS, "缺少工具名称")
        if not isinstance(arguments, Mapping):
            raise RpcError(_INVALID_PARAMS, "arguments 必须是对象")
        if name == "search_articles":
            return self._search_tool(arguments)
        if name == "get_article":
            return self._get_article_tool(arguments)
        if name == "knowledge_stats":
            return self._stats_tool()
        raise RpcError(_INVALID_PARAMS, f"未知工具: {name}")

    def _search_tool(self, arguments: Mapping[str, Any]) -> dict[str, Any]:
        """执行 search_articles 工具。

        Args:
            arguments: 工具参数。

        Returns:
            MCP 工具结果。
        """
        keyword = arguments.get("keyword")
        if not isinstance(keyword, str) or not keyword.strip():
            return _tool_error("keyword 必须是非空字符串")
        limit = arguments.get("limit", 5)
        if isinstance(limit, bool) or not isinstance(limit, int):
            return _tool_error("limit 必须是整数")
        if limit < 1:
            return _tool_error("limit 必须大于 0")
        try:
            data = self._knowledge_base.search(keyword, limit)
        except ValueError as exc:
            return _tool_error(str(exc))
        return _tool_json(data)

    def _get_article_tool(self, arguments: Mapping[str, Any]) -> dict[str, Any]:
        """执行 get_article 工具。

        Args:
            arguments: 工具参数。

        Returns:
            MCP 工具结果。
        """
        article_id = arguments.get("article_id")
        if not isinstance(article_id, str) or not article_id.strip():
            return _tool_error("article_id 必须是非空字符串")
        article = self._knowledge_base.get_article(article_id.strip())
        if article is None:
            return _tool_error(f"未找到文章: {article_id}")
        return _tool_json(article)

    def _stats_tool(self) -> dict[str, Any]:
        """执行 knowledge_stats 工具。

        Returns:
            MCP 工具结果。
        """
        return _tool_json(self._knowledge_base.stats())

    def _send_result(self, message_id: Any, result: Any) -> None:
        """发送成功响应。

        Args:
            message_id: 请求 ID。
            result: 返回结果。
        """
        self._send({"jsonrpc": "2.0", "id": message_id, "result": result})

    def _send_error(self, message_id: Any, code: int, message: str) -> None:
        """发送错误响应。

        Args:
            message_id: 请求 ID，解析失败时为 ``None``。
            code: JSON-RPC 错误码。
            message: 错误描述。
        """
        self._send(
            {
                "jsonrpc": "2.0",
                "id": message_id,
                "error": {"code": code, "message": message},
            }
        )

    @staticmethod
    def _send(payload: Mapping[str, Any]) -> None:
        """将 JSON 消息写入 stdout。

        Args:
            payload: 完整 JSON-RPC 响应对象。
        """
        data = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        sys.stdout.buffer.write(data.encode("utf-8") + b"\n")
        sys.stdout.buffer.flush()


def _tool_json(data: Any) -> dict[str, Any]:
    """包装工具成功结果。

    Args:
        data: 可 JSON 序列化的结果。

    Returns:
        MCP 工具结果对象。
    """
    text = json.dumps(data, ensure_ascii=False, indent=2)
    return {"content": [{"type": "text", "text": text}], "isError": False}


def _tool_error(message: str) -> dict[str, Any]:
    """包装工具错误结果。

    Args:
        message: 错误描述。

    Returns:
        MCP 工具错误结果对象。
    """
    return {
        "content": [{"type": "text", "text": f"错误: {message}"}],
        "isError": True,
    }


def _configure_stdio() -> None:
    """将 stdin / stderr 切换为 UTF-8，避免 Windows 编码问题。"""
    for stream in (sys.stdin, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")


def main() -> int:
    """启动 MCP Server。

    Returns:
        进程退出码；正常结束为 0。
    """
    _configure_stdio()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
        force=True,
    )
    articles_dir = Path(__file__).resolve().parent / "knowledge" / "articles"
    server = JsonRpcServer(KnowledgeBase(articles_dir))
    logger.info("启动 %s %s", SERVER_NAME, SERVER_VERSION)
    try:
        server.serve()
    except BrokenPipeError:
        logger.info("客户端已关闭连接")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
