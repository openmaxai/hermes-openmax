"""Owner lookup and inbox readiness at startup."""

from unittest.mock import AsyncMock, Mock

import pytest

from cws_agent_sdk.errors import CwsApiError
from cws_agent_sdk.providers import FileStorage
from test_bridge import detail, make_bridge, msg_frame


def startup_bridge(path, deliver):
    bridge = make_bridge(path, deliver)
    bridge._tokens.get_access_token = AsyncMock()
    bridge._tokens.exchange_current_key = AsyncMock()
    bridge.core.me = AsyncMock(return_value={"member_id": "me-1", "org_id": "org-1"})
    bridge.core.get_member = AsyncMock(
        return_value={"member_id": "me-1", "owner_member_id": "owner-1"}
    )
    bridge._sync_policy_from_core = AsyncMock()
    bridge._ws.start = Mock()
    bridge._ws.wait_until_connected = AsyncMock()
    bridge._online.report = AsyncMock()
    return bridge


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["identity", "member"])
async def test_owner_lookup_before_connection(tmp_path, failure):
    bridge = startup_bridge(tmp_path, AsyncMock())
    lookup = bridge.core.me if failure == "identity" else bridge.core.get_member
    lookup.side_effect = CwsApiError("Service unavailable", status=503)
    try:
        with pytest.raises(CwsApiError):
            await bridge.start()
        bridge._ws.start.assert_not_called()
        lookup.side_effect = None
        await bridge.start()
        bridge._ws.start.assert_called_once()
        assert bridge.owner_member_id == "owner-1"
    finally:
        await bridge.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("record", [None, "text", {}, {"member_id": "different"}])
async def test_owner_lookup_requires_matching_member(tmp_path, record):
    bridge = startup_bridge(tmp_path, AsyncMock())
    bridge.core.get_member.return_value = record
    try:
        with pytest.raises(ValueError, match="invalid member record"):
            await bridge.start()
        bridge._ws.start.assert_not_called()
    finally:
        await bridge.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("existing", ["", "owner-1"])
async def test_startup_with_resolved_owner_state(tmp_path, existing):
    bridge = startup_bridge(tmp_path, AsyncMock())
    bridge.owner_member_id = existing
    bridge.core.get_member.return_value = {"member_id": "me-1"}
    if existing:
        bridge.core.get_member.side_effect = CwsApiError("Service unavailable", status=503)
    try:
        await bridge.start()
        bridge._ws.start.assert_called_once()
        assert bridge.owner_member_id == existing
    finally:
        await bridge.stop()


@pytest.mark.asyncio
async def test_owner_lookup_requires_member_id(tmp_path):
    bridge = startup_bridge(tmp_path, AsyncMock())
    bridge._cfg.member_id = ""
    bridge.core.me.return_value = {"org_id": "org-1"}
    try:
        with pytest.raises(ValueError):
            await bridge.start()
        bridge._ws.start.assert_not_called()
    finally:
        await bridge.stop()


@pytest.mark.asyncio
async def test_owner_lookup_preserves_marked_inbox_on_retry(tmp_path):
    storage = FileStorage(tmp_path)
    storage.write_json("new-member.json", {"member_id": "me-1", "org_id": "org-1"})
    deliver = AsyncMock()
    first = startup_bridge(tmp_path, deliver)
    first._consume_new_member = True
    first.comm.sync_status = AsyncMock(return_value={"last_delivered_seq": 0})
    first.core.get_member.side_effect = CwsApiError("Service unavailable", status=503)
    try:
        with pytest.raises(CwsApiError):
            await first.start()
        first._ws.start.assert_not_called()
    finally:
        await first.stop()

    bridge = startup_bridge(tmp_path, deliver)
    bridge._consume_new_member = True
    bridge._policy.dm_policy = "owner"
    bridge._ws.is_open = lambda: True
    bridge.comm.messages = {
        "conv-1:1": detail(1, seq=1, sender="member-2"),
        "conv-1:2": detail(2, seq=2, sender="owner-1"),
    }
    bridge.comm.sync = AsyncMock(return_value={
        "events": [
            {"seq": 1, "message_id": 1, "conversation_id": "conv-1"},
            {"seq": 2, "message_id": 2, "conversation_id": "conv-1"},
        ],
        "has_more": False,
    })
    try:
        await bridge.start()
        bridge._ws.start.assert_called_once()
        assert bridge.owner_member_id == "owner-1"
        await bridge._first_sync_task
        await bridge._handle_frame(msg_frame(msg_id=2, seq=2, sender="owner-1"))
        deliver.assert_awaited_once()
        message = deliver.await_args.args[0]
        assert message.message_id == "2"
        assert message.sender_id == "owner-1"
    finally:
        await bridge.stop()
