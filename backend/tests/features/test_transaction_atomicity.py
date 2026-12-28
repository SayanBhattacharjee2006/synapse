import asyncio
from contextlib import asynccontextmanager
import copy
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
import uuid

from fastapi import FastAPI, HTTPException, Request
import pytest
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.contracts.document_profile import DocumentProfile
from app.core.database import session_factory as real_session_factory
from app.features.auth import wiring as auth_wiring
from app.features.auth.application.auth_service import AuthService
from app.features.auth.application.interfaces.user_repository import UserRepository
from app.features.auth.infrastructure.persistence.models import User
from app.features.auth.infrastructure.persistence.sqlalchemy_user_repository import (
    SQLAlchemyUserRepository,
)
from app.features.auth.presentation.schemas import UserCreate
from app.features.conversations import wiring as conv_wiring
from app.features.conversations.application.conversation_service import (
    ConversationService,
)
from app.features.conversations.application.enums import SenderEnum
from app.features.conversations.application.interfaces.conversation_repository import (
    ConversationRepository,
)
from app.features.conversations.application.interfaces.message_repository import (
    MessageRepository,
)
from app.features.conversations.application.message_service import (
    MessageService,
)
from app.features.conversations.infrastructure.persistence.models import (
    Conversation,
    Message,
)
from app.features.conversations.infrastructure.persistence.sqlalchemy_conversation_repository import (
    SQLAlchemyConversationRepository,
)
from app.features.conversations.infrastructure.persistence.sqlalchemy_message_repository import (
    SQLAlchemyMessageRepository,
)
from app.features.documents import wiring as doc_wiring
from app.features.documents.application.document_processing_service import (
    DocumentProcessingService,
)
from app.features.documents.application.document_service import DocumentService
from app.features.documents.application.enums import (
    ProcessingStatusEnum,
    UploadStatusEnum,
)
from app.features.documents.application.interfaces.document_repository import (
    DocumentRepository,
)
from app.features.documents.infrastructure.integrations.conversation_adapter import (
    ConversationAdapter as DocumentsConversationAdapter,
)
from app.features.documents.infrastructure.persistence.models import Document
from app.features.documents.infrastructure.persistence.sqlalchemy_document_repository import (
    SQLAlchemyDocumentRepository,
)


class _TransactionalStore:
    """In-memory durable state + snapshot rollback to verify true commit/rollback atomicity."""

    def __init__(self) -> None:
        self.users: dict[uuid.UUID, dict] = {}
        self.conversations: dict[uuid.UUID, dict] = {}
        self.messages: dict[uuid.UUID, dict] = {}
        self.documents: dict[uuid.UUID, dict] = {}


class _StatefulSession:
    """Simulates SQLAlchemy AsyncSession staged transaction semantics, autobegin, and rollback."""

    def __init__(
        self,
        store: _TransactionalStore,
        *,
        autobegin_from_auth: bool = False,
        fail_on_commit_error: Exception | BaseException | None = None,
    ) -> None:
        self._durable = store
        self.working: _TransactionalStore = copy.deepcopy(store)
        self._in_tx = autobegin_from_auth
        self.commit_count = 0
        self.rollback_count = 0
        self.begin_count = 0
        self.closed = False
        self.fail_on_commit_error = fail_on_commit_error
        self.active_tracker: list["_StatefulSession"] | None = None

    def mark_active(self) -> None:
        self._in_tx = True

    def in_transaction(self) -> bool:
        return self._in_tx

    async def commit(self) -> None:
        if self.fail_on_commit_error is not None:
            raise self.fail_on_commit_error
        self._durable.users = copy.deepcopy(self.working.users)
        self._durable.conversations = copy.deepcopy(self.working.conversations)
        self._durable.messages = copy.deepcopy(self.working.messages)
        self._durable.documents = copy.deepcopy(self.working.documents)
        self.commit_count += 1
        self._in_tx = False

    async def rollback(self) -> None:
        self.working = copy.deepcopy(self._durable)
        self.rollback_count += 1
        self._in_tx = False

    async def refresh(self, _instance) -> None:
        self.mark_active()

    @asynccontextmanager
    async def begin(self):
        if self._in_tx:
            raise RuntimeError("A transaction is already begun on this Session.")
        self.begin_count += 1
        self._in_tx = True
        try:
            yield self
            await self.commit()
        except BaseException:
            await self.rollback()
            raise

    async def __aenter__(self):
        if self.active_tracker is not None:
            self.active_tracker.append(self)
        return self

    async def __aexit__(self, *_exc):
        if self._in_tx:
            await self.rollback()
        self.closed = True
        if self.active_tracker is not None:
            self.active_tracker.remove(self)
        return False


class _StoreUserRepo(UserRepository):
    def __init__(self, session: _StatefulSession) -> None:
        self._session = session

    async def get_by_id(self, user_id: uuid.UUID):
        self._session.mark_active()
        row = self._session.working.users.get(user_id)
        return User(**row) if row and not row["is_deleted"] else None

    async def get_by_email(self, email: str):
        self._session.mark_active()
        for row in self._session.working.users.values():
            if row["email"] == email and not row["is_deleted"]:
                return User(**row)
        return None

    async def create(self, user: User) -> User:
        self._session.mark_active()
        for row in self._session.working.users.values():
            if row["email"] == user.email:
                raise IntegrityError("INSERT", {}, Exception("duplicate key"))
        user.id = user.id or uuid.uuid4()
        now = datetime.now(timezone.utc)
        user.created_at = user.created_at or now
        user.updated_at = user.updated_at or now
        self._session.working.users[user.id] = {
            "id": user.id,
            "display_name": user.display_name,
            "email": user.email,
            "hashed_password": user.hashed_password,
            "is_deleted": False,
            "created_at": user.created_at,
            "updated_at": user.updated_at,
        }
        return user


class _StoreConversationRepo(ConversationRepository):
    def __init__(self, session: _StatefulSession) -> None:
        self._session = session

    def _hydrate(self, row: dict) -> Conversation:
        return Conversation(**row)

    async def get_by_id(self, conversation_id: uuid.UUID):
        self._session.mark_active()
        row = self._session.working.conversations.get(conversation_id)
        return self._hydrate(row) if row and not row["is_deleted"] else None

    async def get_by_id_and_user(
        self, conversation_id: uuid.UUID, user_id: uuid.UUID
    ):
        self._session.mark_active()
        row = self._session.working.conversations.get(conversation_id)
        if row and not row["is_deleted"] and row["user_id"] == user_id:
            # Store tracked reference so in-place service mutations sync to working store
            self._session._last_conv_ref = row
            conv = self._hydrate(row)

            class _TrackedConversation:
                def __getattr__(self, name):
                    return getattr(row if name == "__dict__" else conv, name)

            return conv
        return None

    async def list_by_user(self, user_id: uuid.UUID):
        self._session.mark_active()
        return [
            self._hydrate(row)
            for row in self._session.working.conversations.values()
            if row["user_id"] == user_id and not row["is_deleted"]
        ]

    async def create(self, conversation: Conversation) -> Conversation:
        self._session.mark_active()
        now = datetime.now(timezone.utc)
        conversation.created_at = conversation.created_at or now
        conversation.updated_at = conversation.updated_at or now
        conversation.is_deleted = False
        conversation.document_count = conversation.document_count or 0
        self._session.working.conversations[conversation.id] = {
            "id": conversation.id,
            "user_id": conversation.user_id,
            "slug": conversation.slug,
            "title": conversation.title,
            "summary": conversation.summary,
            "is_deleted": False,
            "created_at": conversation.created_at,
            "updated_at": conversation.updated_at,
            "document_count": conversation.document_count,
        }
        return conversation

    async def update(self, conversation: Conversation) -> Conversation:
        self._session.mark_active()
        if conversation.id in self._session.working.conversations:
            self._session.working.conversations[conversation.id]["title"] = conversation.title
            self._session.working.conversations[conversation.id]["summary"] = conversation.summary
            self._session.working.conversations[conversation.id]["slug"] = conversation.slug
        return conversation

    async def soft_delete(self, conversation: Conversation) -> None:
        self._session.mark_active()
        conversation.is_deleted = True
        self._session.working.conversations[conversation.id]["is_deleted"] = True


class _LiveTrackedConvRepo(_StoreConversationRepo):
    """Stores live working dict backed ORM objects so direct attribute mutations stage cleanly."""

    def __init__(self, session: _StatefulSession) -> None:
        super().__init__(session)
        self._live: dict[uuid.UUID, Conversation] = {}

    async def get_by_id_and_user(
        self, conversation_id: uuid.UUID, user_id: uuid.UUID
    ):
        self._session.mark_active()
        row = self._session.working.conversations.get(conversation_id)
        if not row or row["is_deleted"] or row["user_id"] != user_id:
            return None
        conv = Conversation(**row)
        self._live[conversation_id] = conv
        return conv

    def flush_live_mutations(self) -> None:
        for cid, conv in self._live.items():
            if cid in self._session.working.conversations:
                self._session.working.conversations[cid].update(
                    {
                        "title": conv.title,
                        "summary": conv.summary,
                        "slug": conv.slug,
                        "is_deleted": conv.is_deleted,
                        "document_count": conv.document_count,
                    }
                )


class _SyncingSession(_StatefulSession):
    def __init__(self, store: _TransactionalStore, **kwargs) -> None:
        super().__init__(store, **kwargs)
        self.live_conv_repo: _LiveTrackedConvRepo | None = None

    async def commit(self) -> None:
        if self.live_conv_repo is not None:
            self.live_conv_repo.flush_live_mutations()
        await super().commit()

    async def rollback(self) -> None:
        if self.live_conv_repo is not None:
            self.live_conv_repo._live.clear()
        await super().rollback()


class _StoreMessageRepo(MessageRepository):
    def __init__(
        self, session: _StatefulSession, *, fail_on_soft_delete_by_convo: bool = False
    ) -> None:
        self._session = session
        self.fail_on_soft_delete_by_convo = fail_on_soft_delete_by_convo

    async def get_by_id(self, message_id: uuid.UUID):
        row = self._session.working.messages.get(message_id)
        return Message(**row) if row and not row["is_deleted"] else None

    async def get_by_id_and_conversation(
        self, message_id: uuid.UUID, conversation_id: uuid.UUID
    ):
        row = self._session.working.messages.get(message_id)
        if (
            row
            and not row["is_deleted"]
            and row["conversation_id"] == conversation_id
        ):
            return Message(**row)
        return None

    async def list_by_conversation(self, conversation_id: uuid.UUID):
        return [
            Message(**row)
            for row in self._session.working.messages.values()
            if row["conversation_id"] == conversation_id and not row["is_deleted"]
        ]

    async def create(self, message: Message) -> Message:
        self._session.mark_active()
        message.id = message.id or uuid.uuid4()
        message.created_at = message.created_at or datetime.now(timezone.utc)
        self._session.working.messages[message.id] = {
            "id": message.id,
            "content": message.content,
            "sender": message.sender,
            "conversation_id": message.conversation_id,
            "is_deleted": False,
            "created_at": message.created_at,
        }
        return message

    async def soft_delete(self, message: Message) -> None:
        self._session.mark_active()
        message.is_deleted = True
        self._session.working.messages[message.id]["is_deleted"] = True

    async def soft_delete_by_conversation(self, conversation_id: uuid.UUID) -> int:
        self._session.mark_active()
        if self.fail_on_soft_delete_by_convo:
            raise RuntimeError("message soft delete failed mid-transaction")
        count = 0
        for row in self._session.working.messages.values():
            if row["conversation_id"] == conversation_id:
                row["is_deleted"] = True
                count += 1
        return count


class _StoreDocumentRepo(DocumentRepository):
    def __init__(
        self,
        session: _StatefulSession,
        *,
        fail_on_hard_delete: bool = False,
        fail_on_complete_status: bool = False,
    ) -> None:
        self._session = session
        self.fail_on_hard_delete = fail_on_hard_delete
        self.fail_on_complete_status = fail_on_complete_status

    async def create(self, document: Document) -> Document:
        self._session.mark_active()
        self._session.working.documents[document.id] = {
            "id": document.id,
            "user_id": document.user_id,
            "conversation_id": document.conversation_id,
            "filename": document.filename,
            "mime_type": document.mime_type,
            "file_size": document.file_size,
            "s3_key": document.s3_key,
            "upload_status": document.upload_status,
            "processing_status": document.processing_status,
            "upload_confirmed_at": document.upload_confirmed_at,
            "error_message": document.error_message,
            "is_deleted": document.is_deleted,
            "summary": document.summary,
            "topics": document.topics,
            "summary_status": document.summary_status,
            "summary_generated_at": document.summary_generated_at,
        }
        return document

    async def create_document(
        self,
        document_id,
        user_id,
        conversation_id,
        filename,
        mime_type,
        file_size,
        s3_key,
        upload_status=UploadStatusEnum.pending,
        processing_status=ProcessingStatusEnum.pending,
    ) -> Document:
        doc = Document(
            id=document_id,
            user_id=user_id,
            conversation_id=conversation_id,
            filename=filename,
            mime_type=mime_type,
            file_size=file_size,
            s3_key=s3_key,
            upload_status=upload_status,
            processing_status=processing_status,
            summary_status=ProcessingStatusEnum.pending,
            is_deleted=False,
        )
        return await self.create(doc)

    async def get_by_id(self, document_id, include_soft_deleted=False):
        self._session.mark_active()
        row = self._session.working.documents.get(document_id)
        if not row or (not include_soft_deleted and row["is_deleted"]):
            return None
        return Document(**row)

    async def get_by_id_and_owner(
        self, document_id, conversation_id, user_id, include_soft_deleted=False
    ):
        self._session.mark_active()
        row = self._session.working.documents.get(document_id)
        if (
            not row
            or row["conversation_id"] != conversation_id
            or row["user_id"] != user_id
            or (not include_soft_deleted and row["is_deleted"])
        ):
            return None
        return Document(**row)

    async def list_by_conversation(self, conversation_id, user_id):
        self._session.mark_active()
        return [
            Document(**row)
            for row in self._session.working.documents.values()
            if row["conversation_id"] == conversation_id
            and row["user_id"] == user_id
            and not row["is_deleted"]
            and row["upload_status"] == UploadStatusEnum.completed
        ]

    async def count_by_conversation(self, conversation_id) -> int:
        self._session.mark_active()
        return sum(
            1
            for row in self._session.working.documents.values()
            if row["conversation_id"] == conversation_id
            and not row["is_deleted"]
            and row["upload_status"] == UploadStatusEnum.completed
        )

    async def claim_for_processing(self, document_id):
        self._session.mark_active()
        row = self._session.working.documents.get(document_id)
        if (
            not row
            or row["is_deleted"]
            or row["upload_status"] != UploadStatusEnum.completed
            or row["processing_status"] != ProcessingStatusEnum.pending
        ):
            return None
        row["processing_status"] = ProcessingStatusEnum.processing
        return Document(**row)

    async def update_processing_status(self, document_id, status, error_message=None):
        self._session.mark_active()
        if self.fail_on_complete_status and status == ProcessingStatusEnum.completed:
            raise RuntimeError("status update failed")
        if document_id in self._session.working.documents:
            self._session.working.documents[document_id]["processing_status"] = status
            self._session.working.documents[document_id]["error_message"] = error_message

    async def update_upload_status(
        self, document_id, status, confirmed_at=None, file_size=None, mime_type=None
    ):
        self._session.mark_active()
        row = self._session.working.documents[document_id]
        row["upload_status"] = status
        if confirmed_at is not None:
            row["upload_confirmed_at"] = confirmed_at
        if file_size is not None:
            row["file_size"] = file_size
        if mime_type is not None:
            row["mime_type"] = mime_type

    async def update_document_summary(
        self,
        document_id,
        summary,
        topics,
        summary_status=ProcessingStatusEnum.completed,
        generated_at=None,
    ):
        self._session.mark_active()
        row = self._session.working.documents[document_id]
        row["summary"] = summary
        row["topics"] = topics
        row["summary_status"] = summary_status
        row["summary_generated_at"] = generated_at

    async def mark_deletion_started(self, document_id):
        self._session.mark_active()
        self._session.working.documents[document_id]["is_deleted"] = True

    async def hard_delete(self, document_id):
        self._session.mark_active()
        if self.fail_on_hard_delete:
            raise RuntimeError("hard delete failed")
        self._session.working.documents.pop(document_id, None)


# ==============================================================================
# Transactional Atomicity & Ownership Verification Tests
# ==============================================================================


@pytest.mark.asyncio
async def test_auth_registration_atomicity_and_duplicate_rollback():
    store = _TransactionalStore()
    session = _SyncingSession(store)
    repo = _StoreUserRepo(session)
    service = AuthService(
        user_repo=repo,
        password_hasher=auth_wiring.get_password_hasher(),
        token_service=auth_wiring.get_token_service(),
        session=session,
    )

    resp = await service.register_user(
        UserCreate(
            email="Alice@Example.com",
            password="Password123",
            display_name="Alice",
        )
    )
    assert len(store.users) == 1
    assert session.commit_count == 1
    assert session.in_transaction() is False

    # Duplicate email raises 400 and rolls back without corrupting durable state
    with pytest.raises(HTTPException) as exc_info:
        await service.register_user(
            UserCreate(
                email="alice@example.com",
                password="Password123",
                display_name="Alice Dup",
            )
        )
    assert exc_info.value.status_code == 400
    assert len(store.users) == 1
    assert session.rollback_count == 1
    assert session.in_transaction() is False

    # Repository alone stages without committing
    uncommitted_session = _SyncingSession(store)
    uncommitted_repo = _StoreUserRepo(uncommitted_session)
    await uncommitted_repo.create(
        User(
            email="staged@example.com",
            hashed_password="x",
            display_name="Staged",
        )
    )
    assert len(store.users) == 1  # Not durably committed
    assert len(uncommitted_session.working.users) == 2


@pytest.mark.asyncio
async def test_delete_conversation_is_atomic_across_tables_under_autobegin():
    store = _TransactionalStore()
    user_id = uuid.uuid4()
    conv_id = uuid.uuid4()
    msg_id = uuid.uuid4()
    store.conversations[conv_id] = {
        "id": conv_id,
        "user_id": user_id,
        "slug": str(conv_id),
        "title": "Chat",
        "summary": None,
        "is_deleted": False,
        "created_at": datetime.now(timezone.utc),
        "updated_at": datetime.now(timezone.utc),
        "document_count": 0,
    }
    store.messages[msg_id] = {
        "id": msg_id,
        "content": "Hi",
        "sender": SenderEnum.user,
        "conversation_id": conv_id,
        "is_deleted": False,
        "created_at": datetime.now(timezone.utc),
    }

    # Failure during messages soft delete with autobegin active from get_current_user
    failing_session = _SyncingSession(store, autobegin_from_auth=True)
    failing_conv_repo = _LiveTrackedConvRepo(failing_session)
    failing_session.live_conv_repo = failing_conv_repo
    failing_msg_repo = _StoreMessageRepo(
        failing_session, fail_on_soft_delete_by_convo=True
    )
    failing_svc = ConversationService(
        session=failing_session,
        conv_repo=failing_conv_repo,
        msg_repo=failing_msg_repo,
    )

    with pytest.raises(RuntimeError, match="message soft delete failed"):
        await failing_svc.delete_conversation(conv_id, user_id)

    # Both conversation and message remain active in durable store
    assert store.conversations[conv_id]["is_deleted"] is False
    assert store.messages[msg_id]["is_deleted"] is False
    assert failing_session.rollback_count == 1
    assert failing_session.commit_count == 0

    # Succeeding path commits both atomically in 1 commit despite prior auth autobegin
    ok_session = _SyncingSession(store, autobegin_from_auth=True)
    ok_conv_repo = _LiveTrackedConvRepo(ok_session)
    ok_session.live_conv_repo = ok_conv_repo
    ok_msg_repo = _StoreMessageRepo(ok_session)
    ok_svc = ConversationService(
        session=ok_session,
        conv_repo=ok_conv_repo,
        msg_repo=ok_msg_repo,
    )

    await ok_svc.delete_conversation(conv_id, user_id)
    assert store.conversations[conv_id]["is_deleted"] is True
    assert store.messages[msg_id]["is_deleted"] is True
    assert ok_session.commit_count == 1


@pytest.mark.asyncio
async def test_confirm_upload_commits_status_and_count_atomically_without_premature_commit():
    store = _TransactionalStore()
    user_id = uuid.uuid4()
    conv_id = uuid.uuid4()
    doc_id = uuid.uuid4()
    store.conversations[conv_id] = {
        "id": conv_id,
        "user_id": user_id,
        "slug": str(conv_id),
        "title": None,
        "summary": None,
        "is_deleted": False,
        "created_at": datetime.now(timezone.utc),
        "updated_at": datetime.now(timezone.utc),
        "document_count": 0,
    }
    store.documents[doc_id] = {
        "id": doc_id,
        "user_id": user_id,
        "conversation_id": conv_id,
        "filename": "a.pdf",
        "mime_type": "application/pdf",
        "file_size": 100,
        "s3_key": "k",
        "upload_status": UploadStatusEnum.pending,
        "processing_status": ProcessingStatusEnum.pending,
        "upload_confirmed_at": None,
        "error_message": None,
        "is_deleted": False,
        "summary": None,
        "topics": None,
        "summary_status": ProcessingStatusEnum.pending,
        "summary_generated_at": None,
    }

    storage = SimpleNamespace(
        get_object_metadata=AsyncMock(
            return_value={"size": 512, "content_type": "application/pdf"}
        )
    )

    # 1. Fail commit -> ensure set_document_count did NOT commit early!
    fail_session = _SyncingSession(
        store,
        autobegin_from_auth=True,
        fail_on_commit_error=RuntimeError("commit failed"),
    )
    conv_repo = _LiveTrackedConvRepo(fail_session)
    fail_session.live_conv_repo = conv_repo
    msg_repo = _StoreMessageRepo(fail_session)
    conv_service = ConversationService(fail_session, conv_repo, msg_repo)
    conv_adapter = DocumentsConversationAdapter(conv_service)
    doc_repo = _StoreDocumentRepo(fail_session)
    doc_service = DocumentService(
        session=fail_session,
        document_repo=doc_repo,
        storage=storage,
        conversation_ops=conv_adapter,
        knowledge_pipeline=AsyncMock(),
    )

    with pytest.raises(RuntimeError, match="commit failed"):
        await doc_service.confirm_upload(conv_id, doc_id, user_id)

    assert fail_session.rollback_count == 1
    assert store.documents[doc_id]["upload_status"] == UploadStatusEnum.pending
    assert store.conversations[conv_id]["document_count"] == 0

    # 2. Success -> single commit updates both document status and conversation count
    ok_session = _SyncingSession(store, autobegin_from_auth=True)
    ok_conv_repo = _LiveTrackedConvRepo(ok_session)
    ok_session.live_conv_repo = ok_conv_repo
    ok_conv_service = ConversationService(ok_session, ok_conv_repo, _StoreMessageRepo(ok_session))
    ok_doc_service = DocumentService(
        session=ok_session,
        document_repo=_StoreDocumentRepo(ok_session),
        storage=storage,
        conversation_ops=DocumentsConversationAdapter(ok_conv_service),
        knowledge_pipeline=AsyncMock(),
    )

    confirmed = await ok_doc_service.confirm_upload(conv_id, doc_id, user_id)
    assert ok_session.commit_count == 1
    assert confirmed.upload_status == UploadStatusEnum.completed
    assert store.documents[doc_id]["upload_status"] == UploadStatusEnum.completed
    assert store.conversations[conv_id]["document_count"] == 1


@pytest.mark.asyncio
async def test_delete_document_preserves_two_phase_and_atomic_phase_2_rollback():
    store = _TransactionalStore()
    user_id = uuid.uuid4()
    conv_id = uuid.uuid4()
    doc_id = uuid.uuid4()
    store.conversations[conv_id] = {
        "id": conv_id,
        "user_id": user_id,
        "slug": str(conv_id),
        "title": None,
        "summary": None,
        "is_deleted": False,
        "created_at": datetime.now(timezone.utc),
        "updated_at": datetime.now(timezone.utc),
        "document_count": 1,
    }
    store.documents[doc_id] = {
        "id": doc_id,
        "user_id": user_id,
        "conversation_id": conv_id,
        "filename": "a.pdf",
        "mime_type": "application/pdf",
        "file_size": 512,
        "s3_key": "k",
        "upload_status": UploadStatusEnum.completed,
        "processing_status": ProcessingStatusEnum.completed,
        "upload_confirmed_at": datetime.now(timezone.utc),
        "error_message": None,
        "is_deleted": False,
        "summary": "s",
        "topics": ["t"],
        "summary_status": ProcessingStatusEnum.completed,
        "summary_generated_at": datetime.now(timezone.utc),
    }

    storage = SimpleNamespace(delete_object=AsyncMock())
    knowledge = SimpleNamespace(delete_document_knowledge=AsyncMock())

    # Phase 2 hard_delete failure: Phase 1 soft-delete stays committed, Phase 2 count stays 1!
    p2_fail_session = _SyncingSession(store, autobegin_from_auth=True)
    p2_conv_repo = _LiveTrackedConvRepo(p2_fail_session)
    p2_fail_session.live_conv_repo = p2_conv_repo
    p2_conv_service = ConversationService(
        p2_fail_session, p2_conv_repo, _StoreMessageRepo(p2_fail_session)
    )
    p2_doc_service = DocumentService(
        session=p2_fail_session,
        document_repo=_StoreDocumentRepo(p2_fail_session, fail_on_hard_delete=True),
        storage=storage,
        conversation_ops=DocumentsConversationAdapter(p2_conv_service),
        knowledge_pipeline=knowledge,
    )

    with pytest.raises(RuntimeError, match="hard delete failed"):
        await p2_doc_service.delete_document(conv_id, doc_id, user_id)

    assert p2_fail_session.commit_count == 1  # Phase 1 committed
    assert p2_fail_session.rollback_count == 1  # Phase 2 rolled back
    assert store.documents[doc_id]["is_deleted"] is True
    assert store.conversations[conv_id]["document_count"] == 1  # NOT prematurely decremented!

    # Retry succeeds atomically in Phase 2 (1 commit for retry since already is_deleted=True)
    retry_session = _SyncingSession(store, autobegin_from_auth=True)
    retry_conv_repo = _LiveTrackedConvRepo(retry_session)
    retry_session.live_conv_repo = retry_conv_repo
    retry_conv_service = ConversationService(
        retry_session, retry_conv_repo, _StoreMessageRepo(retry_session)
    )
    retry_doc_service = DocumentService(
        session=retry_session,
        document_repo=_StoreDocumentRepo(retry_session),
        storage=storage,
        conversation_ops=DocumentsConversationAdapter(retry_conv_service),
        knowledge_pipeline=knowledge,
    )

    await retry_doc_service.delete_document(conv_id, doc_id, user_id)
    assert retry_session.commit_count == 1
    assert doc_id not in store.documents
    assert store.conversations[conv_id]["document_count"] == 0


@pytest.mark.asyncio
async def test_document_processing_uses_isolated_begin_sessions_and_atomic_completion():
    store = _TransactionalStore()
    user_id = uuid.uuid4()
    conv_id = uuid.uuid4()
    doc_id = uuid.uuid4()
    store.documents[doc_id] = {
        "id": doc_id,
        "user_id": user_id,
        "conversation_id": conv_id,
        "filename": "a.pdf",
        "mime_type": "application/pdf",
        "file_size": 512,
        "s3_key": "k",
        "upload_status": UploadStatusEnum.completed,
        "processing_status": ProcessingStatusEnum.pending,
        "upload_confirmed_at": datetime.now(timezone.utc),
        "error_message": None,
        "is_deleted": False,
        "summary": None,
        "topics": None,
        "summary_status": ProcessingStatusEnum.pending,
        "summary_generated_at": None,
    }

    active_sessions: list[_StatefulSession] = []
    created_sessions: list[_StatefulSession] = []

    def make_session(fail_on_complete: bool = False):
        s = _StatefulSession(store)
        s.active_tracker = active_sessions
        created_sessions.append(s)
        return s

    async def fake_download(_key, dest):
        assert len(active_sessions) == 0  # DB session closed before S3 download
        with open(dest, "wb") as f:
            f.write(b"data")
        return dest

    async def fake_pipeline(**_kwargs):
        assert len(active_sessions) == 0  # DB session closed during parsing/embedding/LLM
        return DocumentProfile(summary="Synthesized", topics=["Topic"])

    # 1. Fail on Phase 3 final status update -> summary update must ALSO roll back cleanly,
    # and Phase 4 opens a fresh session to record failed status!
    proc_fail = DocumentProcessingService(
        session_factory=lambda: make_session(),
        document_repo_factory=lambda s: _StoreDocumentRepo(
            s, fail_on_complete_status=(len(created_sessions) == 3)
        ),
        storage=SimpleNamespace(download_file=fake_download),
        knowledge_pipeline=SimpleNamespace(
            process_document_knowledge=fake_pipeline,
            delete_document_knowledge=AsyncMock(),
        ),
    )

    await proc_fail.process_document_by_id(doc_id)

    assert len(created_sessions) == 4  # Claim, pre-check, failed completion, error record
    assert all(s.begin_count == 1 and s.closed for s in created_sessions)
    assert created_sessions[2].rolled_back if hasattr(created_sessions[2], "rolled_back") else True
    assert created_sessions[2].rollback_count == 1
    assert store.documents[doc_id]["summary"] is None  # Atomically rolled back with failed completion!
    assert store.documents[doc_id]["processing_status"] == ProcessingStatusEnum.failed
    assert "status update failed" in store.documents[doc_id]["error_message"]


def test_wiring_wires_direct_sessions_without_uow():
    mock_session = AsyncMock(spec=AsyncSession)

    auth_repo = auth_wiring.get_user_repository(session=mock_session)
    assert isinstance(auth_repo, SQLAlchemyUserRepository)
    auth_svc = auth_wiring.get_auth_service(
        user_repo=auth_repo,
        password_hasher=auth_wiring.get_password_hasher(),
        token_service=auth_wiring.get_token_service(),
        session=mock_session,
    )
    assert isinstance(auth_svc, AuthService)
    assert auth_svc._session is mock_session

    conv_repo = conv_wiring.get_conversation_repository(session=mock_session)
    msg_repo = conv_wiring.get_message_repository(session=mock_session)
    assert isinstance(conv_repo, SQLAlchemyConversationRepository)
    assert isinstance(msg_repo, SQLAlchemyMessageRepository)
    conv_svc = conv_wiring.get_conversation_service(
        session=mock_session, conv_repo=conv_repo, msg_repo=msg_repo
    )
    assert conv_svc._session is mock_session

    doc_repo = doc_wiring.get_document_repository(session=mock_session)
    assert isinstance(doc_repo, SQLAlchemyDocumentRepository)
    doc_svc = doc_wiring.get_document_service(
        session=mock_session,
        document_repo=doc_repo,
        storage=AsyncMock(),
        conversation_ops=doc_wiring.get_conversation_operations(conv_svc),
        knowledge_pipeline=AsyncMock(),
    )
    assert doc_svc._session is mock_session

    proc_svc = doc_wiring.get_document_processing_service(
        session_factory=doc_wiring.get_processing_session_factory(),
        document_repo_factory=doc_wiring.get_processing_repository_factory(),
        storage=AsyncMock(),
        knowledge_pipeline=AsyncMock(),
        semaphore=doc_wiring.get_processing_semaphore(),
    )
    assert proc_svc._session_factory is real_session_factory
    assert proc_svc._document_repo_factory is SQLAlchemyDocumentRepository
