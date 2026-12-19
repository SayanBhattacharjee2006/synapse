from langchain_core.messages import HumanMessage
from app.features.chat.chat_eval.schema import EvaluationResult


async def run_evaluation(
    question: str,
    conversation_id: str,
    checkpoint_thread_id: str,
    has_uploaded_documents: bool,
    graph,
) -> EvaluationResult:

    config = {
        "configurable": {
            "thread_id": checkpoint_thread_id,
        }
    }

    response = await graph.ainvoke(
        {
            "messages": [HumanMessage(content=question)],
            "conversation_id": str(conversation_id),
            "has_uploaded_documents": has_uploaded_documents,
            "document_retrieval_executed": False,
        },
        config=config,
    )

    answer_message = response["messages"][-1]
    answer_text = answer_message.text

    if not answer_text.strip():
        content = answer_message.content

        block_types = (
            [
                block.get("type", "unknown")
                for block in content
                if isinstance(block, dict)
            ]
            if isinstance(content, list)
            else []
        )

        raise ValueError(
            f"Graph returned no textual answer. " f"Content block types: {block_types}"
        )

    return EvaluationResult(
        router=response["router"],
        retrieved_context=response.get("retrieved_context"),
        web_context=response.get("web_context"),
        answer=answer_text,
        document_retrieval_executed=response.get(
            "document_retrieval_executed",
            False,
        ),
    )
