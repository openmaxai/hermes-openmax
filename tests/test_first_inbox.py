"""First connection replay, identity checks, and durable deduplication."""

import asyncio
import os
import subprocess
import sys
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from cws_agent_sdk import bridge as bridge_module
from cws_agent_sdk.errors import CwsApiError
from cws_agent_sdk.providers import FileStorage
from cws_agent_sdk.services import CommService
from test_bridge import detail, make_bridge, msg_frame


@pytest.fixture
def retry_delay(monkeypatch):
    class BridgeAsyncio:
        def __getattr__(self, name):
            return getattr(asyncio, name)

    async def yield_for_retry(seconds):
        if 1 <= seconds <= 30:
            await asyncio.sleep(0)
        else:
            await asyncio.sleep(seconds)

    facade = BridgeAsyncio()
    facade.sleep = AsyncMock(side_effect=yield_for_retry)
    monkeypatch.setattr(bridge_module, "asyncio", facade)
    return facade.sleep


def inbox_event(seq):
    return {"seq": seq, "message_id": seq, "conversation_id": "conv-1"}


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_at", [1, 2])
async def test_marked_backlog_retries_and_resumes_after_restart(tmp_path, fail_at, retry_delay):
    storage = FileStorage(tmp_path)
    storage.write_json("sync_seq.json", {"inbox_started": True})
    received = []
    failed = asyncio.Event()
    completed = asyncio.Event()

    async def deliver(message):
        seq = int(message.message_id)
        received.append(seq)
        if seq == fail_at and not failed.is_set():
            failed.set()
            raise RuntimeError("temporary delivery failure")
        if seq == 2:
            completed.set()

    bridge = make_bridge(tmp_path, deliver)
    bridge._running = True
    bridge._ws.is_open = lambda: True
    bridge.comm.messages = {f"conv-1:{i}": detail(i, seq=i) for i in (1, 2)}

    async def sync(since_seq, *_args):
        return {"events": [inbox_event(i) for i in (1, 2) if i > since_seq]}

    bridge.comm.sync = AsyncMock(side_effect=sync)
    try:
        bridge._start_first_sync()
        await asyncio.wait_for(failed.wait(), 1)
        await asyncio.wait_for(completed.wait(), 3)
        await bridge._first_sync_task
        assert received == ([1, 1, 2] if fail_at == 1 else [1, 2, 2])
        assert storage.read_json("sync_seq.json") == {"seq": 2, "inbox_started": True}
    finally:
        await bridge.stop()

    restarted = make_bridge(tmp_path, AsyncMock())
    restarted.comm.sync = AsyncMock(side_effect=sync)
    try:
        await restarted._initialize_or_sync()
        assert restarted.comm.sync.await_args.args[0] == 2
        restarted._on_message.assert_not_awaited()
    finally:
        await restarted.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["status", "dedup", "cursor", "delete"])
async def test_failed_marker_start_keeps_marker_and_never_connects(tmp_path, failure):
    storage = FileStorage(tmp_path)
    marker = {"member_id": "me-1", "org_id": "org-1"}
    storage.write_json("new-member.json", marker)
    storage.write_json("sync_seq.json", {"seq": 99})
    storage.write_json("dedup.json", ["conv-1:old"])
    bridge = make_bridge(tmp_path, AsyncMock())
    bridge._consume_new_member = True
    bridge._tokens.exchange_current_key = AsyncMock()
    bridge._tokens.get_access_token = AsyncMock()
    bridge.core.me = AsyncMock(return_value=marker)
    bridge.comm.sync_status = AsyncMock(return_value={"last_delivered_seq": 0})
    bridge._ws.start = Mock()
    bridge._ws.wait_until_connected = AsyncMock()
    bridge._online.report = AsyncMock()
    bridge._sync_owner_from_core = AsyncMock()
    bridge._sync_policy_from_core = AsyncMock()
    error = OSError("temporary startup failure")
    write_json = bridge._storage.write_json
    delete = bridge._storage.delete

    def save(key, value):
        if key == {"dedup": "dedup.json", "cursor": "sync_seq.json"}.get(failure):
            raise error
        write_json(key, value)

    bridge._storage.write_json = save
    if failure == "status":
        bridge.comm.sync_status.side_effect = error
    if failure == "delete":
        bridge._storage.delete = Mock(side_effect=error)
    try:
        with pytest.raises(OSError, match="temporary startup failure"):
            await bridge.start()
        bridge._ws.start.assert_not_called()
        assert storage.read_json("new-member.json") == marker

        bridge._storage.write_json = write_json
        bridge._storage.delete = delete
        bridge.comm.sync_status.side_effect = None
        await bridge.start()
        bridge._ws.start.assert_called_once()
        assert storage.read_json("new-member.json") is None
        assert storage.read_json("sync_seq.json") == {"inbox_started": True}
        assert storage.read_json("dedup.json") == []
    finally:
        await bridge.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("member_id, delivered", [("different", 0), ("me-1", 1)])
async def test_marker_does_not_reset_another_or_previously_delivered_inbox(tmp_path, member_id, delivered):
    storage = FileStorage(tmp_path)
    storage.write_json("new-member.json", {"member_id": member_id, "org_id": "org-1"})
    storage.write_json("sync_seq.json", {"seq": 9})
    bridge = make_bridge(tmp_path, AsyncMock())
    bridge._tokens.exchange_current_key = AsyncMock()
    bridge.core.me = AsyncMock(return_value={"member_id": "me-1", "org_id": "org-1"})
    bridge.comm.sync_status = AsyncMock(return_value={"last_delivered_seq": delivered})
    try:
        await bridge._prepare_new_inbox()
        assert storage.read_json("sync_seq.json") == {"seq": 9}
        assert (storage.read_json("new-member.json") is None) == (member_id == "me-1")
        assert bridge.comm.sync_status.await_count == int(member_id == "me-1")
    finally:
        await bridge.stop()


@pytest.mark.asyncio
async def test_crash_with_zero_cursor_keeps_realtime_dedup_on_disk(tmp_path):
    storage = FileStorage(tmp_path)
    storage.write_json("sync_seq.json", {"inbox_started": True})
    code = """
import asyncio
import os
import signal
import sys
from pathlib import Path
from unittest.mock import AsyncMock
from test_bridge import detail, make_bridge, msg_frame

async def main():
    deliver = AsyncMock()
    bridge = make_bridge(Path(sys.argv[1]), deliver)
    await bridge._sync_missed_unlocked(initial=True)
    for seq in range(1, 4):
        bridge.comm.messages[f"conv-1:{seq}"] = detail(seq, seq=seq)
        await bridge._handle_frame(msg_frame(seq, seq=seq))
    assert deliver.await_count == 3
    assert bridge._sync_seq == 0
    os.kill(os.getpid(), signal.SIGKILL)

asyncio.run(main())
"""
    env = dict(os.environ, PYTHONPATH=os.path.dirname(__file__))
    killed = subprocess.run([sys.executable, "-c", code, str(tmp_path)], env=env, timeout=10)
    assert killed.returncode == -9

    restarted = make_bridge(tmp_path, AsyncMock())
    restarted.comm.sync = AsyncMock(return_value={"events": [inbox_event(i) for i in (1, 2, 3)]})
    try:
        await restarted._sync_missed_unlocked(initial=True)
        assert restarted.comm.sync.await_args.args[0] == 0
        assert restarted._sync_seq == 3
        restarted._on_message.assert_not_awaited()
    finally:
        await restarted.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("pending", [False, True])
async def test_empty_marked_inbox_catches_up_after_restart_or_reconnect(tmp_path, pending):
    storage = FileStorage(tmp_path)
    storage.write_json("sync_seq.json", {"inbox_started": True})
    bridge = make_bridge(tmp_path, AsyncMock())
    bridge._running = True
    bridge._ws.is_open = lambda: True
    bridge._sync_owner_from_core = AsyncMock()
    bridge._sync_policy_from_core = AsyncMock()
    bridge.comm.messages["conv-1:1"] = detail(1, seq=1)
    try:
        bridge._start_first_sync()
        await bridge._first_sync_task
        assert bridge._sync_seq == 0
        if pending:
            bridge._on_message.side_effect = CwsApiError("interrupted", status=503)
            with pytest.raises(CwsApiError):
                await bridge._handle_frame(msg_frame(1, seq=1))
            assert bridge._sync_seq == 0
            await bridge.stop()
            bridge = make_bridge(tmp_path, AsyncMock())
            bridge._running = True
            bridge._ws.is_open = lambda: True
            bridge.comm.messages["conv-1:1"] = detail(1, seq=1)
        bridge.comm.sync = AsyncMock(return_value={"events": [inbox_event(1)]})
        if pending:
            bridge._start_first_sync()
        else:
            await bridge._on_reconnected()
        await bridge._first_sync_task
        assert bridge.comm.sync.await_args.args[0] == 0
        bridge._on_message.assert_awaited_once()
    finally:
        await bridge.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("expires_at", [0, 9999999999])
async def test_marker_reauthenticates_with_current_key(tmp_path, expires_at):
    import httpx

    storage = FileStorage(tmp_path)
    storage.write_json("tokens.json", {
        "org_id": "org-1", "access_token": "old", "refresh_token": "old-refresh",
        "access_expires_at": expires_at,
    })
    marker = {"org_id": "org-1", "member_id": "new-member"}
    storage.write_json("new-member.json", marker)
    bridge = make_bridge(tmp_path, AsyncMock())
    calls = []

    async def respond(request):
        calls.append((request.url.path, request.headers["authorization"]))
        data = {
            "/auth/agent/token": {"access_token": "fresh", "refresh_token": "fresh-refresh"},
            "/api/v1/me": marker,
            "/api/v1/sync/status": {"last_delivered_seq": 0},
        }
        return httpx.Response(200, json={"data": data[request.url.path]})

    await bridge._tokens._http.aclose()
    await bridge._http._http.aclose()
    bridge._tokens._http = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    bridge._http._http = bridge._tokens._http
    from cws_agent_sdk.services import CommService
    bridge.comm = CommService(bridge._http)
    try:
        await bridge._prepare_new_inbox()
        assert calls == [
            ("/auth/agent/token", "Bearer cwsk_x"),
            ("/api/v1/me", "Bearer fresh"),
            ("/api/v1/sync/status", "Bearer fresh"),
        ]
        assert storage.read_json("sync_seq.json") == {"inbox_started": True}
    finally:
        await bridge.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["disconnect", "stop"])
async def test_cancelled_initial_sync_makes_no_retry(tmp_path, action, retry_delay):
    FileStorage(tmp_path).write_json("sync_seq.json", {"inbox_started": True})
    bridge = make_bridge(tmp_path, AsyncMock())
    bridge._running = True
    bridge._ws.is_open = lambda: True
    bridge.comm.sync = AsyncMock(side_effect=CwsApiError("temporary", status=503))
    try:
        bridge._start_first_sync()
        task = bridge._first_sync_task
        await asyncio.sleep(0)
        retry_delay.assert_awaited_once_with(1.0)
        assert bridge.comm.sync.await_count == 1
        if action == "disconnect":
            bridge._cancel_first_sync()
        else:
            await bridge.stop()
        await asyncio.gather(task, return_exceptions=True)
        assert task.done() and task.cancelled()
        assert bridge.comm.sync.await_count == 1
    finally:
        await bridge.stop()


@pytest.mark.asyncio
async def test_first_inbox_pages_past_2000_messages(tmp_path):
    FileStorage(tmp_path).write_json("sync_seq.json", {"inbox_started": True})
    deliver = AsyncMock()
    bridge = make_bridge(tmp_path, deliver)
    bridge.comm.messages = {f"conv-1:{i}": detail(i, seq=i) for i in range(1, 2002)}

    async def sync(cursor, _device_id):
        end = min(cursor + 100, 2001)
        return {
            "events": [inbox_event(i) for i in range(cursor + 1, end + 1)],
            "has_more": end < 2001,
            "next_cursor": str(end),
        }

    bridge.comm.sync = AsyncMock(side_effect=sync)
    try:
        await bridge._sync_missed_unlocked(initial=True)
        assert bridge.comm.sync.await_args.args[0] == 2000
        assert deliver.await_count == 2001
        assert bridge._sync_seq == 2001
    finally:
        await bridge.stop()


@pytest.mark.asyncio
async def test_unmarked_empty_cursor_does_not_replay_old_messages(tmp_path):
    deliver = AsyncMock()
    bridge = make_bridge(tmp_path, deliver)
    bridge.comm.sync = AsyncMock(return_value={"events": [inbox_event(1)]})
    bridge.comm.messages["conv-1:2"] = detail(2, seq=2)
    try:
        await bridge._initialize_or_sync()
        assert bridge._sync_seq == 1
        deliver.assert_not_awaited()
        await bridge._handle_frame(msg_frame(2, seq=2))
        assert deliver.await_args.args[0].message_id == "2"
    finally:
        await bridge.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [403, 404])
async def test_first_catchup_skips_unavailable_message(tmp_path, status):
    storage = FileStorage(tmp_path)
    storage.write_json("sync_seq.json", {"inbox_started": True})
    bridge = make_bridge(tmp_path, AsyncMock())
    bridge._running = True
    bridge._ws.is_open = lambda: True

    detail_requests = []

    def respond(request):
        message_id = request.url.path.rsplit("/", 1)[-1]
        detail_requests.append(message_id)
        if message_id == "1":
            return httpx.Response(status, json={"detail": "unavailable"})
        assert message_id == "2"
        return httpx.Response(200, json={"data": detail(2, seq=2)})

    await bridge._http._http.aclose()
    bridge._http._http = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    bridge.core.get_member = AsyncMock(return_value={"display_name": "Owner"})
    bridge.comm.get_message = CommService(bridge._http).get_message
    bridge.comm.sync = AsyncMock(return_value={"events": [inbox_event(1), inbox_event(2)]})
    try:
        bridge._tokens.get_access_token = AsyncMock(return_value="test")
        bridge._start_first_sync()
        await asyncio.wait_for(bridge._first_sync_task, 0.5)
        bridge.comm.sync.assert_awaited_once()
        assert detail_requests == ["1", "2"]
        assert bridge._on_message.await_args.args[0].message_id == "2"
        bridge._on_message.assert_awaited_once()
        assert bridge.comm.sync_acks == [1, 2]
        assert storage.read_json("sync_seq.json")["seq"] == 2
    finally:
        await bridge.stop()


@pytest.mark.asyncio
async def test_unfinished_first_catchup_resumes_after_reconnect_at_positive_cursor(tmp_path, retry_delay):
    storage = FileStorage(tmp_path)
    storage.write_json("sync_seq.json", {"inbox_started": True})
    delivered = []
    failed = asyncio.Event()

    async def deliver(message):
        seq = int(message.message_id)
        delivered.append(seq)
        if seq == 2 and delivered.count(2) < 3:
            failed.set()
            raise RuntimeError("temporary delivery failure")

    bridge = make_bridge(tmp_path, deliver)
    bridge._running = True
    bridge._ws.is_open = lambda: True
    bridge._sync_owner_from_core = AsyncMock()
    bridge._sync_policy_from_core = AsyncMock()
    bridge.comm.messages = {f"conv-1:{i}": detail(i, seq=i) for i in (1, 2)}

    async def sync(cursor, _device_id):
        return {"events": [inbox_event(i) for i in (1, 2) if i > cursor]}

    bridge.comm.sync = AsyncMock(side_effect=sync)
    first_retry = asyncio.Event()
    yield_for_retry = retry_delay.side_effect

    async def wait_for_first_retry(seconds):
        if seconds == 1.0 and not first_retry.is_set():
            await first_retry.wait()
        else:
            await yield_for_retry(seconds)

    retry_delay.side_effect = wait_for_first_retry
    try:
        bridge._start_first_sync()
        await asyncio.wait_for(failed.wait(), 1)
        assert storage.read_json("sync_seq.json")["seq"] == 1
        bridge._cancel_first_sync()
        first_retry.set()
        await bridge._on_reconnected()
        await asyncio.wait_for(bridge._first_sync_task, 3)
        assert delivered == [1, 2, 2, 2]
        assert [call.args[0] for call in bridge.comm.sync.await_args_list] == [0, 1, 1]
    finally:
        await bridge.stop()


@pytest.mark.asyncio
async def test_stop_saves_dedup_before_waiting_for_socket(tmp_path):
    storage = FileStorage(tmp_path)
    storage.write_json("sync_seq.json", {"seq": 1})
    bridge = make_bridge(tmp_path, AsyncMock())
    bridge._running = True
    bridge.comm.messages["conv-1:2"] = detail(2, seq=2)
    await bridge._handle_frame(msg_frame(2, seq=2))
    assert storage.read_json("dedup.json") is None
    socket_close_entered = asyncio.Event()
    socket_close_release = asyncio.Event()

    async def close_socket():
        socket_close_entered.set()
        await socket_close_release.wait()

    bridge._ws.stop = close_socket
    stopped = asyncio.create_task(bridge.stop())
    try:
        await asyncio.wait_for(socket_close_entered.wait(), 1)
        assert storage.read_json("dedup.json") == ["conv-1:2"]
    finally:
        socket_close_release.set()
        await stopped


@pytest.mark.asyncio
async def test_first_catchup_retries_temporary_message_lookup_before_advancing(tmp_path, retry_delay):
    storage = FileStorage(tmp_path)
    storage.write_json("sync_seq.json", {"inbox_started": True})
    bridge = make_bridge(tmp_path, AsyncMock())
    bridge._running = True
    bridge._ws.is_open = lambda: True
    failed_lookup = asyncio.Event()
    recovered_cursor = []

    async def lookup(_conversation_id, message_id):
        if message_id == 1:
            if not failed_lookup.is_set():
                failed_lookup.set()
                raise CwsApiError("temporarily unavailable", status=503)
            recovered_cursor.append(storage.read_json("sync_seq.json").get("seq", 0))
        return detail(message_id, seq=message_id)

    async def sync(cursor, _device_id):
        return {"events": [inbox_event(seq) for seq in (1, 2) if seq > cursor]}

    bridge.comm.get_message = AsyncMock(side_effect=lookup)
    bridge.comm.sync = AsyncMock(side_effect=sync)
    first_retry = asyncio.Event()
    yield_for_retry = retry_delay.side_effect

    async def wait_for_first_retry(seconds):
        if seconds == 1.0 and not first_retry.is_set():
            await first_retry.wait()
        else:
            await yield_for_retry(seconds)

    retry_delay.side_effect = wait_for_first_retry
    try:
        bridge._start_first_sync()
        await asyncio.wait_for(failed_lookup.wait(), 1)
        bridge._on_message.assert_not_awaited()
        assert storage.read_json("sync_seq.json").get("seq", 0) == 0
        assert bridge.comm.sync_acks == []

        first_retry.set()
        await asyncio.wait_for(bridge._first_sync_task, 3)
        assert recovered_cursor == [0]
        assert [call.args[0].message_id for call in bridge._on_message.await_args_list] == ["1", "2"]
        assert [call.args[0] for call in bridge.comm.sync.await_args_list] == [0, 0]
        assert bridge.comm.sync_acks == [1, 2]
        assert storage.read_json("sync_seq.json")["seq"] == 2
    finally:
        await bridge.stop()


async def test_first_catchup_retries_temporary_sync_failure_without_reconnect(
    tmp_path, retry_delay,
):

    storage = FileStorage(tmp_path)
    storage.write_json("sync_seq.json", {"inbox_started": True})
    bridge = make_bridge(tmp_path, AsyncMock())
    bridge._running = True
    bridge._ws.is_open = lambda: True
    bridge._ack_reaction = ""
    bridge.comm.messages["conv-1:1"] = detail(1, seq=1)
    bridge.comm.sync = AsyncMock(side_effect=[
        CwsApiError("temporarily unavailable", status=503),
        {"events": [inbox_event(1)], "has_more": False},
    ])

    try:
        bridge._start_first_sync()
        await asyncio.wait_for(bridge._first_sync_task, 1)
        retry_delay.assert_awaited_once_with(1.0)
        assert [call.args[0] for call in bridge.comm.sync.await_args_list] == [0, 0]
        bridge._on_message.assert_awaited_once()
        assert bridge._on_message.await_args.args[0].message_id == "1"
        assert bridge.comm.sync_acks == [1]
    finally:
        await bridge.stop()
