"""ConversationRepository on every backend: tenant-scoped conversations, messages appended as a whole (ADR 0007)."""
import pytest

from app.storage.errors import NotFound


def _conversation(backend, tenant="a"):
    return backend.repos.conversations.create(backend.user(tenant), tenant_id=tenant)


@pytest.mark.offline
def test_a_new_conversation_belongs_to_its_user_and_is_empty(backend):
    user = backend.user("a")
    created = backend.repos.conversations.create(user, tenant_id="a")
    assert (created.tenant_id, created.user_id, created.document_id) == ("a", user, None)
    assert backend.repos.conversations.get(created.conversation_id, tenant_id="a") == created
    assert backend.repos.conversations.list_messages(created.conversation_id, tenant_id="a") == []


@pytest.mark.offline
def test_an_unknown_user_gets_no_conversation(backend):
    with pytest.raises(NotFound):
        backend.repos.conversations.create("nessuno", tenant_id="a")
    assert backend.sql("SELECT id FROM conversations") == []


@pytest.mark.offline
def test_messages_of_a_foreign_conversation_are_neither_read_nor_written(backend):
    conversations = backend.repos.conversations
    mine = _conversation(backend).conversation_id
    conversations.add_messages(mine, [("user", "riservato")], tenant_id="a")
    assert conversations.get(mine, tenant_id="b") is None and conversations.list_messages(mine, tenant_id="b") == []
    for target in (mine, "mai-esistita"):
        with pytest.raises(NotFound):
            conversations.add_messages(target, [("user", "intruso")], tenant_id="b")
    assert [m.content for m in conversations.list_messages(mine, tenant_id="a")] == ["riservato"]


@pytest.mark.offline
@pytest.mark.parametrize("bad", [[], "testo", [("user",)], [("", "x")], [("user", "ok"), ("assistant", None)],
                                 [("user", "ok"), "assistant"]])
def test_one_bad_message_saves_none(backend, bad):
    conversation = _conversation(backend).conversation_id
    with pytest.raises(ValueError):
        backend.repos.conversations.add_messages(conversation, bad, tenant_id="a")
    assert backend.repos.conversations.list_messages(conversation, tenant_id="a") == []


@pytest.mark.offline
def test_equal_timestamps_keep_insertion_order(backend):
    conversations = backend.repos.conversations
    conversation = _conversation(backend).conversation_id
    stored = conversations.add_messages(conversation, [("user", "z"), ("assistant", "a")], tenant_id="a")
    conversations.add_messages(conversation, [("user", "m")], tenant_id="a")
    found = conversations.list_messages(conversation, tenant_id="a")
    assert [m.content for m in found] == ["z", "a", "m"] and found[:2] == stored
    assert len({m.created_at for m in found}) == 1 and len({m.message_id for m in found}) == 3


@pytest.mark.offline
def test_nul_and_unicode_in_a_message_round_trip(backend):
    conversation = _conversation(backend).conversation_id
    backend.repos.conversations.add_messages(conversation, [("assistant", "città\x00fine"), ("user", "")], tenant_id="a")
    assert [m.content for m in backend.repos.conversations.list_messages(conversation, tenant_id="a")] == [
        "città\x00fine", ""]
