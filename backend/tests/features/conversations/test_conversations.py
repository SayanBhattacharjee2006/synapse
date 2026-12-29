import uuid

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.features.conversations.application.enums import SenderEnum
from app.features.conversations.infrastructure.persistence.models import (
    Conversation,
    Message,
)

pytestmark = pytest.mark.integration


@pytest.fixture
async def auth_context(client, db_session):
    """Register a unique test user through the real auth endpoint."""
    email = f"conv-test-{uuid.uuid4().hex}@example.com"
    response = await client.post(
        "/api/v1/auth/register",
        json={
            "email": email,
            "password": "TestPassword123",
            "display_name": "Conversation Test User",
        },
    )
    assert response.status_code == 201
    assert not db_session.in_transaction()
    data = response.json()
    return {
        "user": data,
        "headers": {"Authorization": f"Bearer {data['access_token']}"},
    }


async def _create_conversation(client, headers):
    response = await client.post("/api/v1/conversations", json={}, headers=headers)
    assert response.status_code == 201
    return response.json()


async def test_create_conversation(client, db_session, test_db, auth_context):
    headers = auth_context["headers"]
    user_id = uuid.UUID(auth_context["user"]["id"])

    response = await client.post("/api/v1/conversations", json={}, headers=headers)
    assert response.status_code == 201
    assert not db_session.new and not db_session.dirty and not db_session.deleted

    body = response.json()
    assert uuid.UUID(body["user_id"]) == user_id
    assert body["is_deleted"] is False

    verify_session_factory = async_sessionmaker(test_db, expire_on_commit=False)
    async with verify_session_factory() as verify_session:
        convo = await verify_session.get(Conversation, uuid.UUID(body["id"]))
        assert convo is not None
        assert convo.user_id == user_id
        assert convo.is_deleted is False


async def test_get_all_conversations(client, auth_context):
    unauth_response = await client.get("/api/v1/conversations")
    assert unauth_response.status_code == 401

    headers = auth_context["headers"]
    created = await _create_conversation(client, headers)

    response = await client.get("/api/v1/conversations", headers=headers)
    assert response.status_code == 200

    conversations = response.json()
    assert len(conversations) == 1
    assert conversations[0]["id"] == created["id"]
    assert conversations[0]["user_id"] == auth_context["user"]["id"]


async def test_get_conversatoin_by_id(client, auth_context):
    headers = auth_context["headers"]
    created = await _create_conversation(client, headers)
    conversation_id = created["id"]

    response = await client.get(
        f"/api/v1/conversations/{conversation_id}", headers=headers
    )
    assert response.status_code == 200

    body = response.json()
    assert body["id"] == conversation_id
    assert body["user_id"] == auth_context["user"]["id"]
    assert body["is_deleted"] is False


async def test_delete_conversation(client, db_session, test_db, auth_context):
    headers = auth_context["headers"]
    created = await _create_conversation(client, headers)
    conversation_id = created["id"]

    msg_response = await client.post(
        f"/api/v1/conversations/{conversation_id}/messages",
        json={"content": "to be deleted", "sender": "user"},
        headers=headers,
    )
    assert msg_response.status_code == 201
    message_id = msg_response.json()["id"]

    response = await client.delete(
        f"/api/v1/conversations/{conversation_id}", headers=headers
    )
    assert response.status_code == 204
    assert not db_session.new and not db_session.dirty and not db_session.deleted

    get_response = await client.get(
        f"/api/v1/conversations/{conversation_id}", headers=headers
    )
    assert get_response.status_code == 404

    verify_session_factory = async_sessionmaker(test_db, expire_on_commit=False)
    async with verify_session_factory() as verify_session:
        convo = await verify_session.get(Conversation, uuid.UUID(conversation_id))
        msg = await verify_session.get(Message, uuid.UUID(message_id))
        assert convo is not None and convo.is_deleted is True
        assert msg is not None and msg.is_deleted is True


async def test_update_conversation(client, db_session, test_db, auth_context):
    headers = auth_context["headers"]
    created = await _create_conversation(client, headers)
    conversation_id = created["id"]

    response = await client.patch(
        f"/api/v1/conversations/{conversation_id}",
        json={"title": "new title"},
        headers=headers,
    )
    assert response.status_code == 200
    assert not db_session.new and not db_session.dirty and not db_session.deleted
    assert response.json()["title"] == "new title"

    verify_session_factory = async_sessionmaker(test_db, expire_on_commit=False)
    async with verify_session_factory() as verify_session:
        convo = await verify_session.get(Conversation, uuid.UUID(conversation_id))
        assert convo is not None
        assert convo.title == "new title"


async def test_create_message(client, db_session, test_db, auth_context):
    headers = auth_context["headers"]
    created = await _create_conversation(client, headers)
    conversation_id = created["id"]

    response = await client.post(
        f"/api/v1/conversations/{conversation_id}/messages",
        json={"content": "hello world", "sender": "user"},
        headers=headers,
    )
    assert response.status_code == 201
    assert not db_session.new and not db_session.dirty and not db_session.deleted

    body = response.json()
    assert body["content"] == "hello world"
    assert body["sender"] == "user"
    assert body["conversation_id"] == conversation_id
    assert body["is_deleted"] is False

    verify_session_factory = async_sessionmaker(test_db, expire_on_commit=False)
    async with verify_session_factory() as verify_session:
        msg = await verify_session.get(Message, uuid.UUID(body["id"]))
        assert msg is not None
        assert msg.content == "hello world"
        assert msg.sender == SenderEnum.user
        assert msg.conversation_id == uuid.UUID(conversation_id)
        assert msg.is_deleted is False


async def test_get_messages(client, auth_context):
    headers = auth_context["headers"]
    created = await _create_conversation(client, headers)
    conversation_id = created["id"]

    msg_response = await client.post(
        f"/api/v1/conversations/{conversation_id}/messages",
        json={"content": "hello world", "sender": "user"},
        headers=headers,
    )
    assert msg_response.status_code == 201
    created_msg = msg_response.json()

    response = await client.get(
        f"/api/v1/conversations/{conversation_id}/messages", headers=headers
    )
    assert response.status_code == 200

    messages = response.json()
    assert len(messages) == 1
    assert messages[0]["id"] == created_msg["id"]
    assert messages[0]["content"] == "hello world"
    assert messages[0]["sender"] == "user"


async def test_delete_message(client, db_session, test_db, auth_context):
    headers = auth_context["headers"]
    created = await _create_conversation(client, headers)
    conversation_id = created["id"]

    created_msg = await client.post(
        f"/api/v1/conversations/{conversation_id}/messages",
        json={"content": "hello world", "sender": "user"},
        headers=headers,
    )
    assert created_msg.status_code == 201
    message_id = created_msg.json()["id"]

    response = await client.delete(
        f"/api/v1/conversations/{conversation_id}/messages/{message_id}",
        headers=headers,
    )
    assert response.status_code == 204
    assert not db_session.new and not db_session.dirty and not db_session.deleted

    repeat_response = await client.delete(
        f"/api/v1/conversations/{conversation_id}/messages/{message_id}",
        headers=headers,
    )
    assert repeat_response.status_code == 404

    list_response = await client.get(
        f"/api/v1/conversations/{conversation_id}/messages", headers=headers
    )
    assert list_response.status_code == 200
    assert list_response.json() == []

    verify_session_factory = async_sessionmaker(test_db, expire_on_commit=False)
    async with verify_session_factory() as verify_session:
        msg = await verify_session.get(Message, uuid.UUID(message_id))
        assert msg is not None and msg.is_deleted is True


async def test_get_messages_empty(client, auth_context):
    headers = auth_context["headers"]
    created = await _create_conversation(client, headers)
    conversation_id = created["id"]

    response = await client.get(
        f"/api/v1/conversations/{conversation_id}/messages", headers=headers
    )
    assert response.status_code == 200
    assert response.json() == []
