"""Ember-local Mattermost behaviour: ack reaction, webhook filtering, reaction hook, final-answer mention."""
import json
from unittest.mock import AsyncMock

import pytest

from gateway.config import PlatformConfig


def _make_adapter(**extra):
    from plugins.platforms.mattermost.adapter import MattermostAdapter
    adapter = MattermostAdapter(PlatformConfig(
        enabled=True, token="test-token", extra={"url": "https://mm.example.com", **extra}))
    adapter._bot_user_id, adapter._bot_username = "bot_user_id", "hermes-bot"
    adapter.handle_message = AsyncMock()
    adapter._api_post = AsyncMock(return_value={"id": "new_post", "emoji_name": "eyes"})
    adapter._api = AsyncMock(return_value={})
    return adapter


def _posted(post_id="post_1", *, props=None, channel_type="D", message="hello"):
    post = {"id": post_id, "user_id": "user_1", "channel_id": "chan_1", "message": message}
    if props is not None:
        post["props"] = props
    return {"event": "posted", "data": {"post": json.dumps(post), "channel_type": channel_type,
                                        "sender_name": "@alice"}}


def _reaction(event="reaction_added", user_id="user_1", emoji="white_check_mark"):
    reaction = {"user_id": user_id, "post_id": "post_1", "emoji_name": emoji, "channel_id": "chan_1",
                "create_at": 123}
    return {"event": event, "data": {"reaction": json.dumps(reaction)}}


@pytest.mark.asyncio
async def test_webhook_post_is_ignored():
    adapter = _make_adapter(ack_emoji="eyes")
    await adapter._handle_ws_event(_posted(props={"from_webhook": "true"}))
    adapter.handle_message.assert_not_called()
    adapter._api_post.assert_not_called()


@pytest.mark.asyncio
async def test_ack_reaction_added_to_inbound_post():
    adapter = _make_adapter(ack_emoji="eyes")
    await adapter._handle_ws_event(_posted())
    adapter._api_post.assert_any_await(
        "reactions", {"user_id": "bot_user_id", "post_id": "post_1", "emoji_name": "eyes"})
    adapter.handle_message.assert_awaited_once()
    assert adapter._last_inbound_by_chat["chan_1"] == "post_1"


@pytest.mark.asyncio
async def test_no_ack_when_unset(monkeypatch):
    monkeypatch.delenv("MATTERMOST_ACK_EMOJI", raising=False)
    adapter = _make_adapter()
    await adapter._handle_ws_event(_posted())
    adapter._api_post.assert_not_called()
    adapter.handle_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_channel_posts_get_silence_note_dms_do_not():
    adapter = _make_adapter()
    await adapter._handle_ws_event(_posted(channel_type="O", message="@hermes-bot hi"))
    assert "NO_REPLY" in adapter.handle_message.call_args[0][0].channel_prompt
    adapter.handle_message.reset_mock()
    await adapter._handle_ws_event(_posted("post_2"))
    assert "NO_REPLY" not in (adapter.handle_message.call_args[0][0].channel_prompt or "")


@pytest.mark.asyncio
@pytest.mark.parametrize("ws_event,action", [("reaction_added", "added"), ("reaction_removed", "removed")])
async def test_human_reaction_forwarded_to_hook(ws_event, action):
    adapter = _make_adapter()
    handler = AsyncMock()
    adapter.set_reaction_handler(handler)
    await adapter._handle_ws_event(_reaction(ws_event))
    payload = handler.call_args[0][0]
    assert payload["event_name"] == f"reaction:{action}"
    assert (payload["reaction"], payload["post_id"], payload["channel_id"]) == (
        "white_check_mark", "post_1", "chan_1")
    adapter.handle_message.assert_not_called()


@pytest.mark.asyncio
async def test_bot_own_reaction_not_forwarded():
    adapter = _make_adapter()
    handler = AsyncMock()
    adapter.set_reaction_handler(handler)
    await adapter._handle_ws_event(_reaction(user_id="bot_user_id", emoji="eyes"))
    handler.assert_not_called()


@pytest.mark.asyncio
async def test_final_answer_mentions_notify_user(monkeypatch):
    monkeypatch.setenv("MATTERMOST_NOTIFY_FINAL", "james")
    adapter = _make_adapter()
    await adapter.send("chan_1", "done", metadata={"notify": True})
    payload = adapter._api_post.call_args[0][1]
    assert payload["message"].startswith("@james  ")
    assert "props" not in payload  # mentions enabled so it actually pings


@pytest.mark.asyncio
async def test_non_final_send_keeps_mentions_disabled(monkeypatch):
    monkeypatch.setenv("MATTERMOST_NOTIFY_FINAL", "james")
    adapter = _make_adapter()
    await adapter.send("chan_1", "progress")
    payload = adapter._api_post.call_args[0][1]
    assert not payload["message"].startswith("@james")
    assert payload["props"] == {"disable_mentions": True}


@pytest.mark.asyncio
async def test_typing_carries_thread_parent():
    adapter = _make_adapter()
    await adapter.send_typing("chan_1", metadata={"thread_id": "root_9"})
    adapter._api_post.assert_awaited_with(
        "users/bot_user_id/typing", {"channel_id": "chan_1", "parent_id": "root_9"})


@pytest.mark.asyncio
async def test_add_reaction_replaces_previous_and_remove_uses_v4_route():
    adapter = _make_adapter()
    adapter._last_inbound_by_chat["chan_1"] = "post_1"
    adapter._reacted_emoji_by_post["post_1"] = "eyes"
    adapter._api_post = AsyncMock(return_value={"emoji_name": "tada"})
    assert (await adapter.add_reaction("chan_1", "tada"))["success"]
    adapter._api.assert_awaited_with("DELETE", "users/bot_user_id/posts/post_1/reactions/eyes")
    assert (await adapter.remove_reaction("chan_1"))["success"]
    adapter._api.assert_awaited_with("DELETE", "users/bot_user_id/posts/post_1/reactions/tada")
