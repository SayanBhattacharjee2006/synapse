from pydantic_settings import BaseSettings, SettingsConfigDict
from pydantic import Field, PostgresDsn, field_validator, model_validator

class Settings(BaseSettings):
  
    # Database
    DATABASE_URL:PostgresDsn
    DATABASE_URL_UNPOOLED : PostgresDsn | None = None

    # LangSmith (optional for application startup; read by LangChain/LangSmith via environment)
    LANGCHAIN_TRACING_V2: bool = False
    LANGCHAIN_ENDPOINT: str | None = None
    LANGCHAIN_API_KEY: str | None = None
    LANGCHAIN_PROJECT: str | None = None

    # LLM
    OPENAI_API_KEY: str

    # App
    APP_ENV: str
    TEST_DATABASE_URL: PostgresDsn | None = None
    CORS_ALLOWED_ORIGINS: str = "http://localhost:5173"

    SECRET_KEY:str | None = None
    ALGORITHM:str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES:int = 30

    #vector store
    QDRANT_URL:str
    QDRANT_API_KEY: str | None = None
    QDRANT_DOCUMENTS_COLLECTION:str
    QDRANT_DOCUMENT_SUMMARY_COLLECTION:str

    # S3 bucket keys 
    AWS_ACCESS_KEY_ID: str
    AWS_SECRET_ACCESS_KEY: str
    AWS_REGION: str
    AWS_S3_BUCKET_NAME: str
    MAX_FILE_SIZE: int

    # RAG
    
    RAG_CHUNK_SIZE:int
    RAG_OVERLAP:int

    # Taviily
    TAVILY_API_KEY:str

    SUMMARY_CHUNK_GROUPING_THRESHOLD:int
    INTERMEDIATE_SUMMARY_THRESOLD:int
    MAX_SUMMARY_REDUCTION_ROUNDS: int = 15
    MAX_REDUCER_INPUT_TOKENS: int = 12000
    MAX_CONCURRENT_DOCUMENT_PROCESSING: int = Field(default=1, ge=1)
    MAX_CONCURRENT_SUMMARIZATION_CALLS: int = Field(default=3, ge=1)

    @field_validator(
        "MAX_CONCURRENT_DOCUMENT_PROCESSING",
        "MAX_CONCURRENT_SUMMARIZATION_CALLS",
        mode="before",
    )
    @classmethod
    def validate_concurrency_not_bool(cls, value, info):
        if isinstance(value, bool):
            raise ValueError(
                f"{info.field_name} must be a positive integer, not a boolean"
            )
        return value

    SENTRY_DSN: str | None = None
    SENTRY_ENVIRONMENT: str = "development"

    EVAL_CONVO_ID: str | None = None
    
    @model_validator(mode="after")
    def validate_auth_settings(self):
        if self.SECRET_KEY:
            return self

        if self.APP_ENV.lower() in {"production", "prod"}:
            raise ValueError("SECRET_KEY must be set in production")

        self.SECRET_KEY = "dev-only-insecure-secret-key-change-me"
        return self


    def get_cors_allowed_origins(self) -> list[str]:
        return [
            origin.strip().rstrip("/")
            for origin in self.CORS_ALLOWED_ORIGINS.split(",")
            if origin.strip()
        ]

    model_config = SettingsConfigDict(
        env_file="../.env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

settings = Settings()
