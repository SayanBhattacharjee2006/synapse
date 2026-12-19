from app.core.config import settings
from langchain_openai import ChatOpenAI

from app.ai.schema import EvaluatorResponseSchema
from app.ai.rag.summarization.schemas import IntermediateSummary
from app.contracts.document_profile import DocumentProfile

# Normal conversational LLM
llm = ChatOpenAI(
    api_key=settings.OPENAI_API_KEY,
    model="gpt-6-luna",
    streaming=True,
    use_responses_api=True,
)


# Non-streaming LLM for structured outputs
structured_llm = ChatOpenAI(
    api_key=settings.OPENAI_API_KEY,
    model="gpt-6-luna",
    streaming=False,
    use_responses_api=True,
)


# Router
router_llm = structured_llm.with_structured_output(EvaluatorResponseSchema)


# Document mapper
mapper_llm = structured_llm.with_structured_output(IntermediateSummary)


# Intermediate reducer
intermediate_reducer_llm = mapper_llm


# Final reducer
final_reducer_llm = structured_llm.with_structured_output(DocumentProfile)
