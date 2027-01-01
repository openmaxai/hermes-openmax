"""Exercise outbound mention lookups and final requests against a fake BFF."""

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

from cws_agent_sdk import mentions
from cws_agent_sdk.bridge import CwsBridge
from cws_agent_sdk.config import CwsConfig
from cws_agent_sdk.http import CwsHttpClient
from cws_agent_sdk.providers import FileStorage
from cws_agent_sdk.services import CommService
from hermes_openmax import _standalone_send
from hermes_openmax.tools import handle_comm

DETAIL = "/api/v1/conversations/topic"
ROSTER = "/api/v1/conversations/group/members"


def mention(member_id):
    return [{"type": "member", "member_id": member_id}]


class FakeBff:
    def __init__(self):
        self.reads = []
        self.sends = []
        self.intercept = None
        self.conversation_id = "topic"
        self.conversation = {"type": "GROUP", "parent_conversation_id": "group"}
        self.config = CwsConfig("https://fake.invalid", "wss://fake.invalid", "test-key")

    async def handle(self, request):
        assert request.url.host == "fake.invalid"
        path = request.url.path
        detail = f"/api/v1/conversations/{self.conversation_id}"
        if request.method == "GET":
            self.reads.append(path)
            if self.intercept:
                await self.intercept(path)
            if path == detail:
                data = self.conversation
            elif path == ROSTER:
                data = [
                    {"display_name": name, "member_id": member}
                    for name, member in (
                        ("张三", "zhang"), ("Ann", "ann"), ("Alice", "alice"),
                        ("Alice Wong", "wong"),
                    )
                ]
            else:
                pytest.fail(f"Unexpected read {path}")
        else:
            assert path == f"{detail}/messages"
            self.sends.append(json.loads(request.content))
            data = {"id": "out", "conversation_id": self.conversation_id}
        return httpx.Response(200, json={"data": data, "request_id": "test"})

    def http(self):
        async def token():
            return "test-token"

        return CwsHttpClient(
            self.config, SimpleNamespace(get_access_token=token),
            http=httpx.AsyncClient(transport=httpx.MockTransport(self.handle)),
        )


@pytest.fixture
async def fixture():
    fake = FakeBff()
    client = fake.http()
    try:
        yield fake, CommService(client)
    finally:
        await client.aclose()


async def test_plain_text_skips_roster(fixture):
    fake, comm = fixture
    await comm.send_text("topic", "hello")
    assert fake.reads == []
    assert len(fake.sends) == 1
    body = fake.sends[0].copy()
    assert body.pop("client_msg_id")
    assert body == {
        "type": "AGENT_TEXT", "priority": 3,
        "content": {"content_type": "text", "body": {"text": "hello"}, "attachments": []},
    }


@pytest.mark.parametrize("conversation_id", ["group", "topic"])
async def test_group_roster_and_name_boundaries(fixture, conversation_id):
    fake, comm = fixture
    fake.conversation_id = conversation_id
    if conversation_id == "group":
        fake.conversation = {"type": "GROUP"}
    for text, member in [
        ("@张三 看一下", "zhang"), ("@Anna", None), ("@ann.chen", None), ("@Ann_x", None),
        ("@Ann.", "ann"), ("@Ann-", "ann"), ("@Ann，", "ann"), ("@alice wong", "wong"),
    ]:
        await comm.send_text(conversation_id, text)
        assert fake.sends[-1].get("mentions") == (mention(member) if member else None), text
    assert fake.reads == [f"/api/v1/conversations/{conversation_id}", ROSTER]
    assert fake.sends[-1]["content"]["body"]["text"] == "@Alice Wong"


@pytest.mark.parametrize("parent", [None, "group"], ids=["direct", "topic"])
async def test_dm_skips_roster(fixture, parent):
    fake, comm = fixture
    fake.conversation = {"type": "DM"}
    if parent:
        fake.conversation["parent_conversation_id"] = parent

    await comm.send_text("topic", "@张三")
    assert fake.reads == [DETAIL]
    assert len(fake.sends) == 1
    await comm.send_text("topic", "@张三")
    assert fake.reads == [DETAIL]
    assert [body["content"]["body"]["text"] for body in fake.sends] == ["@张三", "@张三"]
    assert all("mentions" not in body for body in fake.sends)


@pytest.mark.parametrize("path", [DETAIL, ROSTER])
async def test_recovers_after_failed_lookup(fixture, monkeypatch, path):
    fake, comm = fixture
    now = 10
    monkeypatch.setattr(mentions, "time", SimpleNamespace(monotonic=lambda: now))

    async def fail(actual):
        if actual == path:
            raise ConnectionError("unavailable")

    fake.intercept = fail
    await comm.send_text("topic", "@张三")
    assert len(fake.sends) == 1
    assert "mentions" not in fake.sends[0]
    assert fake.sends[0]["content"]["body"]["text"] == "@张三"
    fake.intercept = None
    now += 4.99
    await comm.send_text("topic", "@张三")
    assert "mentions" not in fake.sends[-1]
    now += 0.01
    await comm.send_text("topic", "@张三")
    assert fake.sends[-1]["mentions"] == mention("zhang")


@pytest.mark.parametrize("path", [DETAIL, ROSTER])
async def test_deadline_preserves_late_roster(fixture, monkeypatch, path):
    fake, comm = fixture
    reached = asyncio.Event()
    release = asyncio.Event()
    finished = asyncio.Event()
    wait = asyncio.wait

    async def hold(actual):
        if actual == path:
            reached.set()
            await release.wait()

    async def advance_deadline(tasks, *, timeout):
        assert timeout == 3
        await asyncio.wait_for(reached.wait(), timeout=1)
        for task in tasks:
            task.add_done_callback(lambda _: finished.set())
        return await wait(tasks, timeout=0)

    monkeypatch.setattr(mentions, "asyncio", SimpleNamespace(
        create_task=asyncio.create_task, shield=asyncio.shield, wait=advance_deadline,
    ))
    fake.intercept = hold
    await asyncio.wait_for(comm.send_text("topic", "@张三"), timeout=1)
    assert len(fake.sends) == 1
    assert "mentions" not in fake.sends[0]
    assert fake.sends[0]["content"]["body"]["text"] == "@张三"
    release.set()
    await asyncio.wait_for(finished.wait(), timeout=1)
    await comm.send_text("topic", "@张三")
    assert fake.sends[-1]["mentions"] == mention("zhang")


async def test_stale_roster_on_failure(fixture, monkeypatch):
    fake, comm = fixture
    now = 10
    monkeypatch.setattr(mentions, "time", SimpleNamespace(monotonic=lambda: now))
    await comm.send_text("topic", "@张三")
    now += 60

    async def fail(_):
        raise ConnectionError("unavailable")

    fake.intercept = fail
    await comm.send_text("topic", "@张三")
    assert fake.sends[-1]["mentions"] == mention("zhang")
    fake.intercept = None
    now += 5
    await comm.send_text("topic", "@张三")
    assert fake.reads == [DETAIL, ROSTER, ROSTER, ROSTER]


async def test_bridge_reply_emits_mentions(fixture, tmp_path, monkeypatch):
    fake, comm = fixture
    bridge = CwsBridge(fake.config, storage=FileStorage(tmp_path), on_message=lambda _: None)
    bridge.comm = comm

    async def noop(*_args):
        pass

    monkeypatch.setattr(bridge, "send_typing", noop)
    try:
        await bridge.send("topic", "@张三", reply_to="parent")
    finally:
        await bridge._http.aclose()
        await bridge._tokens.aclose()
    assert len(fake.sends) == 1
    assert fake.sends[0]["mentions"] == mention("zhang")
    assert fake.sends[0]["parent_id"] == "parent"


def patch_rest(monkeypatch, tmp_path, fake):
    from cws_agent_sdk import http, token
    from hermes_openmax import tools

    class FakeAdapter:
        _last_instance = None

    async def close():
        pass

    import sys

    monkeypatch.setitem(sys.modules, "hermes_openmax.adapter", SimpleNamespace(CwsAdapter=FakeAdapter))
    monkeypatch.setattr(CwsConfig, "from_env", lambda: fake.config)
    monkeypatch.setattr(http, "CwsHttpClient", lambda *_: fake.http())
    monkeypatch.setattr(token, "TokenManager", lambda *_a, **_kw: SimpleNamespace(aclose=close))
    monkeypatch.setattr(tools, "_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))


def test_workspace_tool_emits_mentions(monkeypatch, tmp_path):
    fake = FakeBff()
    patch_rest(monkeypatch, tmp_path, fake)
    result = handle_comm({"action": "send", "conversation_id": "topic", "text": "@张三"})
    assert json.loads(result) == {"sent": True, "message_id": "out"}
    assert len(fake.sends) == 1
    assert fake.sends[0]["mentions"] == mention("zhang")


async def test_standalone_cron_emits_mentions(monkeypatch, tmp_path):
    fake = FakeBff()
    patch_rest(monkeypatch, tmp_path, fake)
    result = await _standalone_send(None, "topic", "@张三")
    assert result == {"success": True, "message_id": "out"}
    assert len(fake.sends) == 1
    assert fake.sends[0]["mentions"] == mention("zhang")
