"""Regression coverage at the Hermes adapter and CWS transport boundaries."""

import asyncio
import importlib.util
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from cws_agent_sdk.access_policy import AccessPolicyConfig
from cws_agent_sdk.bridge import CwsBridge
from cws_agent_sdk.codec import FRAME_SYSTEM, Frame
from cws_agent_sdk.config import CwsConfig
from cws_agent_sdk.errors import CwsApiError
from cws_agent_sdk.http import CwsHttpClient
from cws_agent_sdk.providers import FileStorage
from cws_agent_sdk.token import TokenManager, accept_invitation, register_agent
from cws_agent_sdk.types import InboundMessage
from cws_agent_sdk.ws import CwsWsClient
import cws_agent_sdk.ws as ws_module
from test_startup_owner import startup_bridge


def config():
    return CwsConfig("https://bff.test", "wss://comm.test", "test-key", member_id="agent")


@pytest.fixture
def adapter(monkeypatch, tmp_path):
    if importlib.util.find_spec("gateway") is not None:
        from hermes_openmax.adapter import CwsAdapter
    else:
        # Run adapter boundary assertions in standalone CI using Hermes's
        # message constructor defaults and the subset of source fields we use.
        class BasePlatformAdapter:
            def __init__(self, config, platform):
                self.platform = platform

            def build_source(self, **values):
                return SimpleNamespace(platform=self.platform, **values)

        class MessageEvent(SimpleNamespace):
            def __init__(self, **values):
                values.setdefault("metadata", {})
                super().__init__(**values)

        base = ModuleType("gateway.platforms.base")
        base.BasePlatformAdapter = BasePlatformAdapter
        base.MessageEvent = MessageEvent
        base.MessageType = SimpleNamespace(TEXT="text")
        base.SendResult = SimpleNamespace
        gateway_config = ModuleType("gateway.config")
        gateway_config.Platform = str
        monkeypatch.setitem(sys.modules, "gateway.platforms.base", base)
        monkeypatch.setitem(sys.modules, "gateway.config", gateway_config)
        path = Path(__file__).resolve().parents[1] / "hermes_openmax" / "adapter.py"
        spec = importlib.util.spec_from_file_location("hermes_openmax._adapter_test", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        CwsAdapter = module.CwsAdapter

    adapter = CwsAdapter(SimpleNamespace())
    adapter.handle_message = AsyncMock()
    adapter._bridge = CwsBridge(
        config(),
        on_message=adapter._on_inbound,
        storage=FileStorage(tmp_path),
        policy=AccessPolicyConfig(
            group_configs={"group": {"mode": "mention", "allow_from": ["sender"]}},
            self_display_name="Helper",
        ),
    )
    adapter._bridge.comm.get_message = AsyncMock()
    return adapter


def incoming(conversation_type):
    return InboundMessage(
        "123", "group", "org", "@Helper hello",
        sender_id="sender", sender_type="human", conversation_type=conversation_type,
        reply_to_message_id="122",
        metadata={"reply_to_text": "quoted", "group_context": "context"},
        media=[{"path": "/tmp/example.png", "type": "image"}],
    )


async def test_adapter_retries_connection_after_owner_lookup_failure(
    adapter, monkeypatch, tmp_path
):
    await adapter._bridge.stop()
    first = startup_bridge(tmp_path, adapter._on_inbound)
    second = startup_bridge(tmp_path, adapter._on_inbound)
    error = CwsApiError("Service unavailable", status=503)
    first.core.get_member.side_effect = error
    first.stop = AsyncMock(wraps=first.stop)
    bridges = iter((first, second))
    monkeypatch.setenv("CWS_BFF_URL", "https://bff.test")
    monkeypatch.setenv("CWS_WS_URL", "wss://comm.test")
    monkeypatch.setenv("CWS_API_KEY", "test-key")
    monkeypatch.setitem(
        adapter.connect.__func__.__globals__, "CwsBridge",
        lambda *_args, **_kwargs: next(bridges),
    )
    monkeypatch.setattr(adapter, "_build_orientation", AsyncMock())
    try:
        with pytest.raises(CwsApiError) as raised:
            await adapter.connect()
        assert raised.value is error
        first._ws.start.assert_not_called()
        first.stop.assert_awaited_once()
        assert adapter._bridge is None
        assert await adapter.connect(is_reconnect=True)
        assert adapter._bridge is second
        second._ws.start.assert_called_once()
        assert second.owner_member_id == "owner-1"
    finally:
        await adapter.disconnect()
        await second.stop()


@pytest.mark.parametrize("conversation_type", ["dm", "group"])
async def test_event_passes_native_metadata_gate(conversation_type, adapter):
    # Rejects leaking SDK metadata while preserving dedicated host fields.
    await adapter._on_inbound(incoming(conversation_type))
    event = adapter.handle_message.await_args.args[0]
    assert not event.metadata
    assert event.reply_to_message_id == "122"
    assert event.reply_to_text == "quoted"
    assert event.channel_context == "context"
    assert event.media_urls == ["/tmp/example.png"]
    assert event.source.user_id == ("sender" if conversation_type == "dm" else None)
    assert event.source.role_authorized == (conversation_type == "group")


async def test_cached_roles_follow_current_policy(adapter):
    # Rejects a cached authorization result and any API read on a cache hit.
    await adapter._on_inbound(incoming("group"))
    event = adapter.handle_message.await_args.args[0]
    assert await adapter.reauthorize_native_roles(event.source) is True
    adapter._bridge._policy.group_configs["group"]["allow_from"] = ["another-member"]
    assert await adapter.reauthorize_native_roles(event.source) is not True
    adapter._bridge._policy = None
    assert await adapter.reauthorize_native_roles(event.source) is not True
    adapter._bridge.comm.get_message.assert_not_awaited()


@pytest.mark.parametrize(
    ("sender", "allowed"), [("sender", True), ("other", False), ("", False)]
)
async def test_restored_roles_read_message_and_recheck_sender(sender, allowed, adapter):
    # Rejects unconditional permission, missing identity, or ignoring recovery.
    adapter._bridge.comm.get_message.return_value = {
        "message": {
            "id": "123", "conversation_id": "group", "sender_id": sender,
            "sender_type": "HUMAN", "mentions": [{"member_id": "agent"}],
        },
        "content": {"body": {"text": "hello"}},
    }
    source = adapter.build_source(
        chat_id="group", chat_type="group", message_id="123", role_authorized=True,
    )
    assert await adapter.reauthorize_native_roles(source) is allowed
    adapter._bridge.comm.get_message.assert_awaited_once_with("group", "123")


@pytest.mark.parametrize("status", [None, 404, 503])
async def test_restored_roles_fail_closed(status, caplog, adapter):
    # Lookup failures deny without copying the transport exception into logs.
    error_text = "sensitive content from the remote response"
    request = httpx.Request("GET", "https://bff.test/messages")
    adapter._bridge.comm.get_message.side_effect = (
        httpx.ReadTimeout(error_text, request=request) if status is None
        else httpx.HTTPStatusError(error_text, request=request, response=httpx.Response(status))
    )
    source = adapter.build_source(chat_id="group", chat_type="group", message_id="123")
    assert await adapter.reauthorize_native_roles(source) is not True
    assert "message lookup failed" in caplog.text
    assert error_text not in caplog.text


@pytest.mark.parametrize("configured", [("ID", "SECRET"), (), ("ID",), ("SECRET",)])
async def test_access_headers_cover_platform_http_and_websocket(configured, monkeypatch):
    # Checks wire arguments for every platform request entry point.
    headers = {"CF-Access-Client-Id": "test-id", "CF-Access-Client-Secret": "test-secret"}
    for suffix, value in (("ID", "test-id"), ("SECRET", "test-secret")):
        name = f"COCO_CF_ACCESS_CLIENT_{suffix}"
        if suffix in configured:
            monkeypatch.setenv(name, value)
        else:
            monkeypatch.delenv(name, raising=False)
    expected = headers if len(configured) == 2 else {}
    seen = []

    def handle(request):
        assert {name: request.headers[name] for name in headers if name in request.headers} == expected
        seen.append(request.url.path)
        return httpx.Response(200, json={"data": {
            "access_token": "jwt", "refresh_token": "refresh", "ticket": "ticket",
        }})

    client_class = httpx.AsyncClient
    transport = httpx.MockTransport(handle)
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: client_class(transport=transport, **kwargs))
    cfg = CwsConfig.from_env({"CWS_BFF_URL": "https://bff.test"})
    assert not cfg.extra_headers  # An explicit environment is isolated.
    cfg = config()
    tokens = TokenManager(cfg)
    http = CwsHttpClient(cfg, tokens)
    await register_agent(cfg.bff_url)
    await accept_invitation(cfg.bff_url, "jwt", "inv", "invite")
    await http.get("/api/v1/me")
    tokens.invalidate()
    await http.get_page("/api/v1/conversations")
    await tokens.get_ws_ticket()
    assert set(seen) == {
        "/auth/register/agent", "/api/v1/invitations/inv/accept", "/auth/agent/token",
        "/auth/refresh", "/auth/ws-ticket", "/api/v1/me", "/api/v1/conversations",
    }
    await http.aclose()
    await tokens.aclose()

    async def ticket():
        return "ticket"

    ws = CwsWsClient(cfg, ticket_provider=ticket, on_frame=AsyncMock())
    handshake = []

    class Connection:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            ws._stopping = True

        async def __aiter__(self):
            for frame in ():
                yield frame

    def connect(url, **kwargs):
        handshake.append(kwargs.get(ws_module._HEADER_OPTION))
        ws._stopping = True
        return Connection()

    monkeypatch.setattr(ws_module, "connect", connect)
    await asyncio.wait_for(ws._run(), timeout=2)
    assert handshake == [expected]


@pytest.mark.parametrize("server_available", [True, False])
async def test_reconnect_reads_server_policy_without_reporting_stale_settings(
    server_available, tmp_path,
):
    # Rejects the old reconnect PUT and stale local policy during missed-message replay.

    bridge = CwsBridge(config(), on_message=AsyncMock(), storage=FileStorage(tmp_path))
    bridge._policy.dm_policy = "open"
    bridge._policy.group_configs = {"stale": {"mode": "silent"}}
    bridge._group_mode_overrides = {"stale": "silent"}
    bridge._sync_owner_from_core = AsyncMock()
    bridge._report_policy = AsyncMock()
    snapshot = {
        "dm_policy": "owner", "dm_allowlist": [], "group_scope": "allowlist",
        "group_allowlist": ["current"], "groups": [
            {"conversation_id": "current", "mode": "smart", "allow_from": ["sender"]},
        ], "updated_at": 1,
    }
    bridge._http.get = AsyncMock(return_value=snapshot)
    if not server_available:
        bridge._http.get.side_effect = httpx.ReadTimeout("offline")

    async def replay():
        assert bridge._policy.dm_policy == ("owner" if server_available else "open")
        assert bridge._group_mode_overrides == (
            {"current": "smart"} if server_available else {"stale": "silent"}
        )

    bridge._sync_missed = AsyncMock(side_effect=replay)
    await bridge._on_reconnected()
    bridge._http.get.assert_awaited_once_with("/api/v1/agents/agent/policy")
    bridge._report_policy.assert_not_awaited()
    bridge._sync_missed.assert_awaited_once()


@pytest.mark.parametrize("updated_at", [{}, {"updated_at": 0}, {"updated_at": -1}])
@pytest.mark.parametrize("group_source", ["empty", "groups", "allowlist"])
async def test_reconnect_preserves_local_policy_without_a_server_record(
    updated_at, group_source, tmp_path,
):
    # A synthesized default never replaces local policy. Seed only without
    # any server-side group state.
    bridge = CwsBridge(config(), on_message=AsyncMock(), storage=FileStorage(tmp_path))
    bridge._policy.dm_policy = "open"
    bridge._policy.group_policy = "open"
    bridge._policy.group_configs = {"local": {"mode": "smart", "allow_from": ["sender"]}}
    bridge._group_mode_overrides = {"local": "smart"}
    bridge._sync_owner_from_core = AsyncMock()
    bridge._sync_missed = AsyncMock()
    bridge._report_policy = AsyncMock()
    bridge._http.get = AsyncMock(return_value={
        "dm_policy": "owner",
        "group_scope": "allowlist",
        "groups": [
            {"conversation_id": "server", "mode": "mention", "allow_from": ["*"]},
        ] if group_source == "groups" else [],
        "group_allowlist": ["server"] if group_source == "allowlist" else [],
        **updated_at,
    })

    await bridge._on_reconnected()

    assert bridge._policy.dm_policy == "open"
    assert bridge._policy.group_policy == "open"
    assert bridge._policy.group_configs == {"local": {"mode": "smart", "allow_from": ["sender"]}}
    assert bridge._group_mode_overrides == {"local": "smart"}
    assert bridge._report_policy.await_count == (1 if group_source == "empty" else 0)


@pytest.mark.parametrize("event", ["message.recalled", "message.updated"])
async def test_group_notices_recheck_sender_without_requiring_a_mention(adapter, event):
    # A notice can pass without a mention, but a later allowFrom change still denies it.
    bridge = adapter._bridge
    bridge._conversation_info = AsyncMock(return_value={"type": "group"})
    bridge.comm.get_message.return_value = {"content": {"body": {"text": "Updated"}}}
    await bridge._handle_frame(Frame(FRAME_SYSTEM, {
        "event": event, "conversation_id": "group",
        "data": {"message_id": "123", "sender_id": "sender"},
    }))
    source = adapter.handle_message.await_args.args[0].source
    assert await adapter.reauthorize_native_roles(source) is True
    bridge._policy.group_configs["group"]["allow_from"] = ["another-member"]
    assert await adapter.reauthorize_native_roles(source) is False
    bridge._policy.group_policy = "disabled"
    bridge._policy.group_configs["group"]["allow_from"] = ["sender"]
    assert await adapter.reauthorize_native_roles(source) is False


async def test_uncached_group_notice_cannot_be_restored_from_message_api(adapter, caplog):
    # The synthetic ID has no message row and must never be sent to get_message.
    source = adapter.build_source(
        chat_id="group", chat_type="group", message_id="sys:recall:group:123",
    )
    assert await adapter.reauthorize_native_roles(source) is False
    adapter._bridge.comm.get_message.assert_not_awaited()
    assert "cached message unavailable" in caplog.text


async def test_cached_roles_deny_a_group_that_became_silent(adapter):
    # The access decision observes silent groups, but Hermes must never run a turn.
    await adapter._on_inbound(incoming("group"))
    source = adapter.handle_message.await_args.args[0].source
    adapter._bridge._policy.group_configs["group"]["mode"] = "silent"
    assert await adapter.reauthorize_native_roles(source) is False


@pytest.mark.parametrize("message_id, conversation_id", [("456", "group"), ("123", "other")])
async def test_restored_roles_deny_mismatched_message(adapter, message_id, conversation_id):
    # A valid sender and mention cannot authorize a different message or conversation.
    adapter._bridge.comm.get_message.return_value = {
        "message": {
            "id": message_id, "conversation_id": conversation_id,
            "sender_id": "sender", "sender_type": "human", "mentions": ["agent"],
        },
    }
    source = adapter.build_source(chat_id="group", chat_type="group", message_id="123")
    assert await adapter.reauthorize_native_roles(source) is False


async def test_policy_snapshot_cannot_overwrite_a_concurrent_config_event(adapter):
    # A config event persisted during the GET wins over the in-flight snapshot.
    bridge = adapter._bridge
    bridge._report_policy = AsyncMock()

    async def get_snapshot(_path):
        await bridge._handle_frame(Frame(FRAME_SYSTEM, {
            "event": "agent.config.dm_policy_changed", "data": {"policy": "allowlist"},
        }))
        return {"updated_at": 1, "dm_policy": "owner", "group_scope": "allowlist"}

    bridge._http.get = get_snapshot
    await bridge._sync_policy_from_core()
    assert bridge._policy.dm_policy == "allowlist"
    bridge._report_policy.assert_awaited_once()


async def test_policy_snapshot_uses_allowlist_membership_as_the_group_scope(adapter):
    # Ignore out-of-scope rows and supply defaults for members without a row.
    bridge = adapter._bridge
    bridge._http.get = AsyncMock(return_value={
        "updated_at": 1, "dm_policy": "owner", "group_scope": "allowlist",
        "group_allowlist": ["listed"],
        "groups": [{"conversation_id": "unlisted", "mode": "smart", "allow_from": ["sender"]}],
    })
    await bridge._sync_policy_from_core()
    assert bridge._policy.group_configs == {"listed": {"mode": "mention", "allow_from": ["*"]}}


@pytest.mark.parametrize("invalid_field", ["dm_policy", "group_scope"])
async def test_invalid_policy_snapshot_preserves_local_access(adapter, invalid_field):
    # An invalid enum rejects the whole snapshot, including valid sibling fields.
    bridge = adapter._bridge
    bridge._policy.dm_policy = "open"
    snapshot = {"updated_at": 1, "dm_policy": "owner", "group_scope": "disabled"}
    snapshot[invalid_field] = "invalid"
    bridge._http.get = AsyncMock(return_value=snapshot)
    await bridge._sync_policy_from_core()
    assert bridge._policy.dm_policy == "open"
    assert bridge._policy.group_policy == "allowlist"


async def test_connect_consumes_new_member_marker_and_delivers_existing_message(
    adapter, monkeypatch, tmp_path,
):
    from test_bridge import FakeComm, detail

    from cws_agent_sdk.reporters import OnlineReporter
    from cws_agent_sdk.services import CommService, CoreService

    # The fixture supplies the host boundary. The adapter must construct its
    # own bridge and drive startup against the real on-disk marker.
    original_bridge = adapter._bridge
    await original_bridge.stop()
    adapter._bridge = None
    monkeypatch.setitem(type(adapter).connect.__globals__, "_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(CwsConfig, "from_env", lambda: config())
    monkeypatch.setattr(adapter, "_build_orientation", AsyncMock())

    storage = FileStorage(tmp_path)
    identity = {"org_id": "org", "member_id": "agent"}
    storage.write_json("new-member.json", identity)
    storage.write_json("sync_seq.json", {"seq": 99})
    storage.write_json("dedup.json", ["conv-1:1"])
    fake_comm = FakeComm()
    fake_comm.messages["conv-1:1"] = detail(1, seq=1)

    monkeypatch.setattr(TokenManager, "exchange_current_key", AsyncMock(return_value="test"))
    monkeypatch.setattr(TokenManager, "get_access_token", AsyncMock(return_value="test"))
    monkeypatch.setattr(CoreService, "me", AsyncMock(return_value=identity))
    monkeypatch.setattr(CoreService, "get_member", AsyncMock(return_value={
        "owner_member_id": "user-7", "display_name": "Owner",
    }))
    monkeypatch.setattr(CommService, "sync_status", AsyncMock(return_value={"last_delivered_seq": 0}))
    monkeypatch.setattr(CommService, "get_message", fake_comm.get_message)
    monkeypatch.setattr(CommService, "get_conversation", fake_comm.get_conversation)
    monkeypatch.setattr(CommService, "mark_read", fake_comm.mark_read)
    monkeypatch.setattr(CwsBridge, "_sync_policy_from_core", AsyncMock())
    monkeypatch.setattr(CwsBridge, "_ack_received", AsyncMock())
    monkeypatch.setattr(OnlineReporter, "report", AsyncMock())
    monkeypatch.setattr(CwsWsClient, "start", Mock())
    monkeypatch.setattr(CwsWsClient, "wait_until_connected", AsyncMock())
    monkeypatch.setattr(CwsWsClient, "is_open", lambda self: True)
    sync = AsyncMock(return_value={
        "events": [{"seq": 1, "message_id": 1, "conversation_id": "conv-1"}],
        "next_cursor": "1",
        "has_more": False,
    })
    monkeypatch.setattr(CommService, "sync", sync)
    monkeypatch.setattr(CommService, "sync_ack", AsyncMock())

    try:
        assert await adapter.connect() is True
        await asyncio.wait_for(asyncio.gather(*adapter._bridge._bg_tasks), timeout=2)
        adapter.handle_message.assert_awaited_once()
        assert adapter.handle_message.await_args.args[0].message_id == "1"
        assert storage.read("new-member.json") is None
        assert storage.read_json("sync_seq.json") == {"seq": 1, "inbox_started": True}
        sync.assert_awaited_once_with(0, config().device_id)
    finally:
        await adapter.disconnect()
