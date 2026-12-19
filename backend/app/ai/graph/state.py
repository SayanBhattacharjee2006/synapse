from langgraph.graph import MessagesState
from app.ai.rag.retrieval.schemas import DocumentSummarySchema
from app.ai.schema import RouterType
from typing import List

class GraphState(MessagesState):
    summary: str = ""
    last_summarised_msg_id: str | None = None
    conversation_id: str

    retrieved_context: str = ""
    retrieval_found: bool = False
    retrieved_document_names: List[str] = []

    web_context: str = ""
    web_sources: List[str] = []
    web_found: bool = False

    has_uploaded_documents: bool = False
    router: RouterType = RouterType.NONE

    optimized_rag_query: str = ""
    optimized_web_query: str = ""

    document_summaries: List[DocumentSummarySchema] = []
    document_summary_found: bool = False
    document_summary_names: List[str] = []

    document_aware_web_query: str = ""

    document_retrieval_executed: bool = False

    full_context: str = ""
