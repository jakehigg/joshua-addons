"""Read the content of one reference of a task, through the joshua-ai gateway.

A task names its pages in ``references`` (see ``Manager._admit_references``),
so the brief holds no page text. This module reads one such page for a
worker.

A ``wiki:`` reference is one tool call to the ``files`` server of the
gateway, and a ``document:`` reference one tool call to the ``documents``
server. Each call carries the token the manager already holds
(``JOSHUA_TOKEN_DEVELOPER``), the person of the task in ``X-Joshua-Person``,
the task in ``X-Joshua-Conversation``, and the role ``guest`` in
``X-Joshua-Role``. A reference only reads, so ``guest`` is the least the call
needs. The addon adds no second token.

A ``repo:`` reference makes no call. The task clones that repository on the
disk of the worker, so the answer tells the model to read the file in the
clone.

The reader holds one entry for each pair of a task and a URI. A second read
of one URI in one task makes no second call. No entry is shared between two
tasks, so a page that changed between two tasks is never read from an old
entry. ``clear`` drops the entries of a task that ended, and ``keep`` drops
the entry of each URI that a new reference list no longer holds.

A reference that does not exist gives ``uri not found: <uri>``, and one that
the person may not read gives ``uri refused: <uri>``. A gateway that does not
answer gives a short text too. So a reference that a worker cannot read never
fails the task: the worker asks for a working reference with its question
tool.

Content longer than ``MAX_REFERENCE_CHARS`` is cut, and the answer says that
it is cut and names the characters of the page.

The log names the task, the server, and the scheme, never the token, never
the path, and never the content.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any

from mcp import Client
from mcp.client.streamable_http import streamable_http_client

# The client factory of the MCP transports: it carries the headers of every
# call of one session.
from mcp.shared._httpx_utils import create_mcp_http_client
from mcp_types import CallToolResult

from joshua_developer.config import Settings
from joshua_developer.log import get_logger

logger = get_logger("joshua_developer.references")

# The most characters of one reference that a worker reads. A longer page is
# cut, and the answer says so.
MAX_REFERENCE_CHARS = 50_000
# The seconds one gateway call takes at most, the session included.
TIMEOUT_S = 30.0
# The role of a reference call. The role, and not the person, is the access
# control of the corpus, and a reference only reads.
ROLE = "guest"
# The gateway server, the read tool, and the arguments beside ``path``, for
# each scheme that the gateway reads. ``plain`` gives the body of a document
# with no line numbers.
READERS: dict[str, tuple[str, str, dict[str, Any]]] = {
    "wiki": ("files", "read_file", {}),
    "document": ("documents", "read_document", {"plain": True}),
}
# The scheme of a file of a clone, which needs no call.
CLONE_SCHEME = "repo"
# The status codes of a refusal, and of a path that is not there.
REFUSED_STATUS = frozenset({401, 403})
NOT_FOUND_STATUS = frozenset({404})
# The words of a refusal in the text of an error result. A result that holds
# none of them is a path that is not there.
REFUSED_MARKS = ("refused", "forbidden", "not allowed", "not permitted", "denied")

NOT_FOUND = "uri not found: {uri}"
REFUSED = "uri refused: {uri}"
NOT_READ = "uri not read: {uri}; the gateway did not answer"
NOT_CONFIGURED = "uri not read: {uri}; this addon has no gateway address"
IN_CLONE = (
    "uri in the clone: {uri}. The task clones this repository, so read the file at the "
    "path after the last colon in the clone of that repository, and not with this tool."
)
CUT = "[cut: the reference holds {chars} characters, and this is the first {kept}]"


def call_headers(token: str, person: str, task_id: str) -> dict[str, str]:
    """The headers of one gateway call: the token, the person, the task, the role."""
    return {
        "Authorization": f"Bearer {token}",
        "X-Joshua-Person": person,
        "X-Joshua-Conversation": task_id,
        "X-Joshua-Role": ROLE,
    }


def server_url(gateway_url: str, server: str) -> str:
    """The MCP endpoint of one gateway server, such as ``<gateway>/files``."""
    return f"{gateway_url.rstrip('/')}/{server}"


async def call_gateway(
    url: str, headers: dict[str, str], tool: str, arguments: dict[str, Any]
) -> CallToolResult:
    """One tool call to a gateway server, over MCP streamable HTTP."""
    async with asyncio.timeout(TIMEOUT_S):
        async with create_mcp_http_client(headers=headers) as client:
            async with Client(streamable_http_client(url, http_client=client)) as gateway:
                return await gateway.call_tool(tool, arguments)


def result_text(result: CallToolResult) -> str:
    """The text blocks of a tool result, one after the other."""
    return "\n".join(text for block in result.content if (text := getattr(block, "text", "") or ""))


def capped(text: str) -> str:
    """``text`` to ``MAX_REFERENCE_CHARS``, with the line that says it is cut."""
    if len(text) <= MAX_REFERENCE_CHARS:
        return text
    cut = CUT.format(chars=len(text), kept=MAX_REFERENCE_CHARS)
    return f"{text[:MAX_REFERENCE_CHARS]}\n\n{cut}"


def was_cut(text: str) -> bool:
    """True when ``text`` is an answer that ``capped`` cut.

    ``capped`` keeps a text of ``MAX_REFERENCE_CHARS`` characters or fewer as
    it is, and makes a longer one into that many characters and the line that
    says it is cut.
    """
    return len(text) > MAX_REFERENCE_CHARS


@dataclass(frozen=True)
class Answer:
    """The answer of one read. ``keep`` is false for a failure that can pass."""

    text: str
    keep: bool = True


class References:
    """The content of the references of the tasks that run, in memory."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        # The content of each pair of a task and a URI.
        self._content: dict[tuple[str, str], str] = {}

    async def read(self, task_id: str, person: str, uri: str) -> str:
        """The content of ``uri`` for ``task_id``, from the entry of the task or the gateway.

        ``person`` is the person of the task. The call carries them in
        ``X-Joshua-Person``, so the gateway knows whose reference it reads.
        """
        scheme, _, rest = uri.partition(":")
        if scheme == CLONE_SCHEME:
            return IN_CLONE.format(uri=uri)
        key = (task_id, uri)
        held = self._content.get(key)
        if held is not None:
            return held
        answer = await self._fetch(task_id, person, uri, scheme, rest.strip())
        if answer.keep:
            self._content[key] = answer.text
        return answer.text

    def clear(self, task_id: str) -> None:
        """Drop the entries of ``task_id``: a task that ended holds no content."""
        for key in [held for held in self._content if held[0] == task_id]:
            del self._content[key]

    def keep(self, task_id: str, uris: list[str]) -> None:
        """Drop the entries of ``task_id`` that ``uris`` does not hold.

        A resume gives the task a new reference list. The entry of a URI that
        the new list no longer holds goes, so the task reads only the pages
        that the new list names.
        """
        kept = set(uris)
        for key in [held for held in self._content if held[0] == task_id and held[1] not in kept]:
            del self._content[key]

    async def _fetch(self, task_id: str, person: str, uri: str, scheme: str, path: str) -> Answer:
        """Read one ``wiki:`` or ``document:`` reference from the gateway."""
        reader = READERS.get(scheme)
        if reader is None or not path:
            return Answer(NOT_FOUND.format(uri=uri))
        server, tool, arguments = reader
        if not self.settings.gateway_url or not self.settings.channels_token:
            logger.info(
                {"message": "reference not read: no gateway", "task_id": task_id, "server": server}
            )
            return Answer(NOT_CONFIGURED.format(uri=uri), keep=False)
        where = {"task_id": task_id, "server": server, "scheme": scheme}
        try:
            result = await call_gateway(
                server_url(self.settings.gateway_url, server),
                call_headers(self.settings.channels_token, person, task_id),
                tool,
                {"path": path, **arguments},
            )
        except Exception as exc:
            return self._failed(uri, exc, where)
        if result.is_error:
            return self._error_result(uri, result_text(result), where)
        text = capped(result_text(result))
        logger.info({"message": "reference read", "chars": len(text), **where})
        return Answer(text)

    def _failed(self, uri: str, exc: Exception, where: dict[str, Any]) -> Answer:
        """The answer for a call that raised: the status of the gateway, else no answer."""
        status = getattr(getattr(exc, "response", None), "status_code", None)
        logger.warning(
            {
                "message": "the gateway did not read the reference",
                "status_code": status,
                "error_type": type(exc).__name__,
                **where,
            }
        )
        if status in REFUSED_STATUS:
            return Answer(REFUSED.format(uri=uri))
        if status in NOT_FOUND_STATUS:
            return Answer(NOT_FOUND.format(uri=uri))
        return Answer(NOT_READ.format(uri=uri), keep=False)

    def _error_result(self, uri: str, text: str, where: dict[str, Any]) -> Answer:
        """The answer for an error result of a read tool, from the words of its text."""
        refused = any(mark in text.lower() for mark in REFUSED_MARKS)
        logger.info(
            {
                "message": "the read tool refused" if refused else "the reference is not there",
                **where,
            }
        )
        return Answer((REFUSED if refused else NOT_FOUND).format(uri=uri))
