from pydantic import BaseModel, Field
from app.ai.schema import RouterType


class ReferenceEvidenceSchema(BaseModel):
    doc: list[str] = Field(
        default_factory=list,
        description="Document IDs supporting the reference answer.",
    )
    web: list[str] = Field(
        default_factory=list,
        description="Reference web sources.",
    )


class DataSetSchema(BaseModel):
    question: str = Field(
        ...,
        min_length=1,
        description="The question or query asked by the user.",
    )
    expected_route: RouterType = Field(
        ...,
        description="The expected route for this query.",
    )
    reference_answer: str = Field(
        ...,
        min_length=1,
        description="The expected answer.",
    )
    reference_evidence: ReferenceEvidenceSchema | None = Field(
        default=None,
        description="Optional reference evidence.",
    )
