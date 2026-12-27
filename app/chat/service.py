import asyncio
import logging
import re
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import aclosing
from dataclasses import dataclass, field

from pydantic import BaseModel

from app.api.schemas import (
    ChatTurn,
    DoneEvent,
    ErrorEvent,
    ProductCard,
    RetrievedEvent,
    RetrievedProducts,
    TokenEvent,
)
from app.catalog.repository import CatalogRepository
from app.chat.greeting import is_greeting
from app.core.config import Settings
from app.core.errors import LLMUnavailableError
from app.core.tracing import set_output, set_retrieved_documents, span
from app.llm.prompts import (
    DECLINES,
    GREETINGS,
    NO_MATCH_ANSWERS,
    generation_system,
    generation_user_prompt,
    render_product_context,
)
from app.retrieval.base import ScoredVariant

logger = logging.getLogger(__name__)


@dataclass
class ChatResult:
    answer: str
    products: list[ScoredVariant] = field(default_factory=list)


@dataclass
class _Retrieval:
    """What the stages before generation decided for one turn. A
    ``static_answer`` ends the turn there; without one, ``candidates`` go to
    the Generator."""

    locale: str
    static_answer: str | None = None
    candidates: list[ScoredVariant] = field(default_factory=list)
    greeting: bool = False


def _history_messages(history: list[ChatTurn] | None) -> list[dict[str, str]]:
    """Prior turns as plain chat messages for the Generator (system, *history,
    user). Validated by ChatRequest; the server keeps no copy — stateless
    multi-turn, option (a) of the conversation design doc."""
    return [{"role": turn.role, "content": turn.content} for turn in history or []]


def _word_deltas(text: str) -> Iterator[str]:
    """Split a static answer into word-sized chunks (each keeps its trailing
    whitespace, so the pieces rejoin to the exact original). Lets the streaming
    path type out a template answer the same way the Generator streams tokens —
    still zero LLM calls."""
    return iter(re.findall(r"\S+\s*", text))


class ChatService:
    """One chat turn: resolve Site -> Judge -> Retriever -> Generator.

    Declines and no-match answers are static templates in the Site locale —
    off-topic traffic never reaches retrieval or generation."""

    def __init__(self, judge, retriever, llm, repository: CatalogRepository, settings: Settings):
        self._judge = judge
        self._retriever = retriever
        self._llm = llm
        self._repository = repository
        self._settings = settings

    async def handle(
        self, site_id: int, query: str, history: list[ChatTurn] | None = None
    ) -> ChatResult:
        with span("chat", "CHAIN", input_value=query) as chat_span:
            chat_span.set_attribute("site_id", site_id)
            result = await self._handle_inner(site_id, query, history)
            set_output(chat_span, result.answer)
            return result

    async def _run_until_generation(self, site_id: int, query: str) -> _Retrieval:
        """Site -> greeting -> Judge -> Retriever: the stages the blocking and
        the streaming path share."""
        site = self._repository.site_for(site_id)  # UnknownSiteError -> 404

        if is_greeting(query):
            logger.info("greeting fast-path", extra={"site_id": site_id})
            return _Retrieval(site.locale, static_answer=GREETINGS[site.locale], greeting=True)

        # TO_EXPLAIN — the Judge (and the Retriever below) sees ONLY the current
        # query, never `history`; both were built for one self-contained query.
        # So a fragment follow-up like "what about the wet one?" can be
        # mis-declined here (no product angle visible) or mis-retrieved below
        # (no referent to search for) even though the Generator gets the
        # transcript. The designed evolution is a query-rewrite/coreference step
        # BEFORE this pipeline that makes the turn self-contained (design doc
        # § Multi-turn); the transcript itself is client-resent and trusted —
        # the stateless-history (option a) trade-off vs a server-side
        # conversation store (option b). See docs/specs/conversation/
        # 2026-07-11-conversational-improvements-design.md § Multi-turn & follow-ups.
        if not await self._timed("judge", self._judge.is_on_topic(query)):
            logger.info("judge declined query", extra={"site_id": site_id})
            return _Retrieval(site.locale, static_answer=DECLINES[site.locale])

        candidates = await self._retrieve(site_id, query)
        if not candidates:
            logger.info("no Variants matched", extra={"site_id": site_id})
            return _Retrieval(site.locale, static_answer=NO_MATCH_ANSWERS[site.locale])
        return _Retrieval(site.locale, candidates=candidates)

    async def _retrieve(self, site_id: int, query: str) -> list[ScoredVariant]:
        with span("retrieve", "RETRIEVER", input_value=query) as retrieve_span:
            candidates = await self._timed(
                "retrieve", self._retriever.retrieve(site_id, query, self._settings.top_k)
            )
            set_retrieved_documents(
                retrieve_span,
                [(c.variant.variant_id, c.variant.product_name, c.score) for c in candidates],
            )
        return candidates

    async def _handle_inner(
        self, site_id: int, query: str, history: list[ChatTurn] | None = None
    ) -> ChatResult:
        turn = await self._run_until_generation(site_id, query)
        if turn.static_answer is not None:
            return ChatResult(answer=turn.static_answer)

        # TO_EXPLAIN — the safetynet is strong structurally (Internal Fields
        # cannot leak, Sites are hard-partitioned) but thin behaviourally: once
        # generation runs its answer is returned verbatim. Nothing verifies it
        # stayed grounded in these cards, invented no product/price, kept the
        # Site locale, or leaked no system prompt; grounding is prompt-only. The
        # input side now has a first mitigation — the query is fenced in
        # <query> tags and the system prompt asserts an instruction hierarchy
        # (see the TO_EXPLAIN in app/llm/prompts.py) — but resent `history`
        # turns are passed through unfenced, and there is still no moderation
        # and no pet-health disclaimer. Options: a post-generation verifier
        # (grounding/leak/locale check, applied here and before the streaming
        # `done`) and/or an injection classifier before the prompt. See
        # docs/specs/conversation/2026-07-11-conversational-improvements-design.md § Safetynet.
        request = self._generation_request(turn, query, history)
        answer = await self._timed("generate", self._llm.chat(**request))
        return ChatResult(answer=answer, products=turn.candidates)

    async def handle_stream(
        self, site_id: int, query: str, history: list[ChatTurn] | None = None
    ) -> AsyncIterator[BaseModel]:
        """Streaming twin of handle(): same stages before generation, but yields
        validated SSE event models instead of one ChatResult.
        Raises only before the first event — after that, failures become a
        terminal ErrorEvent because HTTP 200 is already on the wire."""
        with span("chat", "CHAIN", input_value=query) as chat_span:
            chat_span.set_attribute("site_id", site_id)
            turn = await self._run_until_generation(site_id, query)
            if turn.static_answer is not None:
                if turn.greeting:
                    async for event in self._type_out(turn.static_answer):
                        yield event
                set_output(chat_span, turn.static_answer)
                yield DoneEvent(answer=turn.static_answer)
                return

            cards = [ProductCard.from_scored(c) for c in turn.candidates]
            yield RetrievedEvent(
                retrieved_products=RetrievedProducts(products=cards, count=len(cards))
            )

            request = self._generation_request(turn, query, history)
            parts: list[str] = []
            started = time.perf_counter()
            try:
                deltas = self._llm.chat_stream(**request)
                async with aclosing(deltas):
                    async for delta in deltas:
                        parts.append(delta)
                        yield TokenEvent(delta=delta)
            except LLMUnavailableError:
                logger.warning("generation failed mid-stream", extra={"site_id": site_id})
                set_output(chat_span, "".join(parts))
                yield ErrorEvent(
                    detail="The answer could not be completed — "
                    "the language model became unavailable."
                )
                return
            finally:
                logger.info(
                    "stage complete",
                    extra={
                        "stage": "generate",
                        "duration_ms": round((time.perf_counter() - started) * 1000),
                    },
                )
            answer = "".join(parts)
            set_output(chat_span, answer)
            yield DoneEvent(answer=answer)

    def _generation_request(
        self, turn: _Retrieval, query: str, history: list[ChatTurn] | None
    ) -> dict:
        context = render_product_context(turn.candidates, self._settings.context_chars_per_product)
        return {
            "model": self._settings.chat_model,
            "system": generation_system(turn.locale),
            "user": generation_user_prompt(query, context),
            "temperature": self._settings.temperature,
            "history": _history_messages(history),
        }

    async def _type_out(self, answer: str) -> AsyncIterator[TokenEvent]:
        pace = self._settings.greeting_stream_delay_seconds
        for i, delta in enumerate(_word_deltas(answer)):
            if i and pace:
                await asyncio.sleep(pace)  # visible typing cadence
            yield TokenEvent(delta=delta)

    async def _timed(self, stage: str, coro):
        started = time.perf_counter()
        try:
            return await coro
        finally:
            logger.info(
                "stage complete",
                extra={
                    "stage": stage,
                    "duration_ms": round((time.perf_counter() - started) * 1000),
                },
            )
