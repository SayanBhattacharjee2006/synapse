import json
from unittest.mock import AsyncMock, MagicMock
import uuid

import pytest
from langchain_core.messages import AIMessage, AIMessageChunk

from app.features.chat.application.chat_service import ChatService
from app.features.chat.application.interfaces.conversation_operations import (
    ConversationOperations,
)
from app.features.chat.application.models import (
    ChatEvent,
    ConversationContext,
    extract_text,
)
from app.features.chat.infrastructure.ai.langgraph_chat_engine import (
    LangGraphChatEngine,
)
from app.features.chat.presentation.streaming import (
    format_sse_event,
    format_sse_stream,
)


# ============================================================================
# B. SSE Formatter Unit Tests (12 required cases)
# ============================================================================


def test_sse_01_string_token():
    ev = ChatEvent(event_type="tokens", data="Hello ")
    assert format_sse_event(ev) == "data: Hello \n\n"

    # Multiline token keeps SSE lines intact
    multiline = ChatEvent(event_type="tokens", data="Hello\nWorld")
    assert format_sse_event(multiline) == "data: Hello\ndata: World\n\n"


def test_sse_02_dict_token_payload():
    ev = ChatEvent(event_type="tokens", data={"token": "dict_tok"})
    assert format_sse_event(ev) == "data: dict_tok\n\n"

    ev_nested = ChatEvent(
        event_type="tokens",
        data={"chunk": {"content": [{"type": "text", "text": "nested"}]}},
    )
    assert format_sse_event(ev_nested) == "data: nested\n\n"


def test_sse_03_list_of_text_blocks():
    ev = ChatEvent(
        event_type="tokens",
        data=[
            {"type": "text", "text": "Hello ", "index": 1},
            {"type": "output_text", "text": "world!"},
        ],
    )
    assert format_sse_event(ev) == "data: Hello world!\n\n"


def test_sse_04_langchain_ai_message_and_chunk():
    msg = AIMessage(content=[{"type": "text", "text": "Message text"}])
    chunk = AIMessageChunk(
        content=[
            {"type": "reasoning", "summary": [], "content": [{"type": "text", "text": "secret"}]},
            {"type": "text", "text": "Chunk text"},
        ]
    )
    assert format_sse_event(ChatEvent(event_type="tokens", data=msg)) == "data: Message text\n\n"
    assert format_sse_event(ChatEvent(event_type="tokens", data=chunk)) == "data: Chunk text\n\n"


def test_sse_05_responses_api_text_delta():
    ev = ChatEvent(
        event_type="tokens",
        data=[{"type": "response.output_text.delta", "delta": "delta_text"}],
    )
    assert format_sse_event(ev) == "data: delta_text\n\n"

    ev_plain = ChatEvent(
        event_type="tokens",
        data={"type": "text_delta", "delta": "td"},
    )
    assert format_sse_event(ev_plain) == "data: td\n\n"


def test_sse_06_reasoning_only_content_not_emitted():
    ev = ChatEvent(
        event_type="tokens",
        data=[
            {
                "id": "rs_123",
                "type": "reasoning",
                "summary": [],
                "content": [{"type": "text", "text": "internal chain of thought"}],
                "encrypted_content": "abc",
            }
        ],
    )
    assert extract_text(ev.data) == ""
    assert format_sse_event(ev) == ""


def test_sse_07_tool_call_content_not_emitted():
    ev_list = ChatEvent(
        event_type="tokens",
        data=[{"type": "tool_call", "name": "search", "args": {"q": "hi"}}],
    )
    ev_func = ChatEvent(
        event_type="tokens",
        data={"type": "function_call", "name": "fn", "content": "ignored"},
    )
    assert format_sse_event(ev_list) == ""
    assert format_sse_event(ev_func) == ""


def test_sse_08_empty_token_payload():
    for empty_data in ("", [], {}, None, [{"type": "text", "text": ""}]):
        assert format_sse_event(ChatEvent(event_type="tokens", data=empty_data)) == ""


def test_sse_09_status_event():
    ev = ChatEvent(
        event_type="status",
        data={"status": "generating", "message": "Generating answer..."},
    )
    assert format_sse_event(ev) == (
        'event: status\ndata: {"status": "generating", "message": "Generating answer..."}\n\n'
    )


def test_sse_10_retrieval_event():
    ev = ChatEvent(
        event_type="retrieval_found",
        data={"retrieved_doc_names": ["spec.pdf"]},
    )
    assert format_sse_event(ev) == (
        'event: retrieval_found\ndata: {"retrieved_doc_names": ["spec.pdf"]}\n\n'
    )


def test_sse_11_error_event():
    ev = ChatEvent(
        event_type="error",
        data={"status": "error", "message": "Something went wrong"},
    )
    assert format_sse_event(ev) == (
        'event: error\ndata: {"status": "error", "message": "Something went wrong"}\n\n'
    )


def test_sse_12_done_event():
    ev = ChatEvent(event_type="done", data="[DONE]")
    assert format_sse_event(ev) == "data: [DONE]\n\n"


# ============================================================================
# C. SSE Integration Test (LangGraphChatEngine -> ChatService -> format_sse_stream)
# ============================================================================


class _FakeConversationOps(ConversationOperations):
    def __init__(self, ctx: ConversationContext) -> None:
        self._ctx = ctx
        self.updated_metadata: dict | None = None

    async def get_chat_context(
        self, conversation_id: uuid.UUID, user_id: uuid.UUID
    ) -> ConversationContext:
        return self._ctx

    async def update_generated_metadata(
        self,
        conversation_id: uuid.UUID,
        user_id: uuid.UUID,
        title: str | None = None,
        summary: str | None = None,
        slug: str | None = None,
    ) -> None:
        self.updated_metadata = {"title": title, "summary": summary, "slug": slug}


@pytest.mark.asyncio
async def test_sse_pipeline_end_to_end_with_responses_api_content_blocks():
    conv_id = uuid.uuid4()
    user_id = uuid.uuid4()

    mock_graph = MagicMock()

    async def fake_astream_events(inputs, config, version):
        yield {
            "event": "on_chain_start",
            "metadata": {"langgraph_node": "evaluator"},
        }
        yield {
            "event": "on_chain_end",
            "metadata": {"langgraph_node": "retreiver"},
            "data": {
                "output": {
                    "retrieval_found": True,
                    "retrieved_document_names": ["architecture.pdf"],
                }
            },
        }
        yield {
            "event": "on_chain_start",
            "metadata": {"langgraph_node": "llm"},
        }
        # Reasoning block (must not emit token)
        yield {
            "event": "on_chat_model_stream",
            "metadata": {"langgraph_node": "llm"},
            "data": {
                "chunk": AIMessageChunk(
                    content=[
                        {
                            "type": "reasoning",
                            "summary": [],
                            "content": [{"type": "text", "text": "private thought"}],
                        }
                    ]
                )
            },
        }
        # Tool call block (must not emit token)
        yield {
            "event": "on_chat_model_stream",
            "metadata": {"langgraph_node": "llm"},
            "data": {
                "chunk": AIMessageChunk(
                    content=[{"type": "tool_call", "name": "lookup", "args": {}}]
                )
            },
        }
        # Empty metadata chunk (must not emit token)
        yield {
            "event": "on_chat_model_stream",
            "metadata": {"langgraph_node": "llm"},
            "data": {
                "chunk": AIMessageChunk(
                    content=[{"type": "text", "text": "", "phase": "final_answer"}]
                )
            },
        }
        # Actual token chunks as Responses API list blocks
        yield {
            "event": "on_chat_model_stream",
            "metadata": {"langgraph_node": "llm"},
            "data": {
                "chunk": AIMessageChunk(
                    content=[{"type": "text", "text": "Hello ", "index": 1}]
                )
            },
        }
        yield {
            "event": "on_chat_model_stream",
            "metadata": {"langgraph_node": "llm"},
            "data": {
                "chunk": AIMessageChunk(
                    content=[{"type": "text", "text": "Synapse!", "index": 1}]
                )
            },
        }

    mock_graph.astream_events = fake_astream_events

    mock_llm = AsyncMock()
    mock_llm.ainvoke.return_value = AIMessage(
        content=[
            {"type": "reasoning", "summary": [], "content": []},
            {"type": "text", "text": "Architecture Overview"},
        ]
    )

    engine = LangGraphChatEngine(graph=mock_graph, llm=mock_llm)
    ops = _FakeConversationOps(
        ConversationContext(
            conversation_id=conv_id,
            user_id=user_id,
            title=None,
            document_count=1,
            has_uploaded_documents=True,
        )
    )
    service = ChatService(chat_engine=engine, conversation_ops=ops)

    sse_frames = [
        frame
        async for frame in format_sse_stream(
            service.stream_chat(conv_id, user_id, "Explain architecture")
        )
    ]

    assert sse_frames == [
        'event: status\ndata: {"status": "routing", "message": "Understanding your question..."}\n\n',
        'event: status\ndata: {"status": "generating", "message": "Generating answer..."}\n\n',
        "data: Hello \n\n",
        "data: Synapse!\n\n",
        'event: title\ndata: {"title": "Architecture Overview"}\n\n',
        'event: retrieval_found\ndata: {"retrieved_doc_names": ["architecture.pdf"]}\n\n',
        "data: [DONE]\n\n",
    ]
    assert ops.updated_metadata == {
        "title": "Architecture Overview",
        "summary": None,
        "slug": "architecture-overview",
    }
