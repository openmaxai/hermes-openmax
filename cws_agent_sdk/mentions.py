"""Best-effort outbound text mentions using the parent conversation's roster."""

import asyncio
import time

_LOOKUP_TIMEOUT = 3.0
_RETRY_DELAY = 5.0
_ROSTER_TTL = 60.0


def _continues(text: str, end: int) -> bool:
    suffix = text[end : end + 2]
    if not suffix:
        return False
    if suffix[0] in "._-":
        suffix = suffix[1:]
    return bool(suffix) and suffix[0].isalnum()


def _resolve(text: str, members: dict[str, tuple[str, str]]) -> tuple[str, list[dict]]:
    scan = text.lower()
    matched = []
    seen = {}
    for name, member_id in sorted(members.values(), key=lambda member: -len(member[0])):
        token = "@" + name.lower()
        start = 0
        while (at := scan.find(token, start)) >= 0:
            end = at + len(token)
            start = at + 1
            if _continues(scan, end):
                continue
            scan = scan[:at] + " " * len(token) + scan[end:]
            matched.append((at, end, "@" + name))
            seen[member_id] = None
    if not matched:
        return text, []
    # Lowercasing can expand a character (e.g. İ). Map offsets back to the
    # original text so replacements do not eat adjacent characters.
    offsets = {0: 0}
    lower_offset = 0
    for offset, char in enumerate(text, 1):
        lower_offset += len(char.lower())
        offsets[lower_offset] = offset
    for at, end, replacement in sorted(matched, reverse=True):
        if at in offsets and end in offsets:
            text = text[: offsets[at]] + replacement + text[offsets[end] :]
    return text, [{"type": "member", "member_id": member_id} for member_id in seen]


class OutboundMentions:
    def __init__(self, comm):
        self._comm = comm
        self._parents: dict[str, str | None] = {}
        self._rosters: dict[str, tuple[int, float, dict]] = {}
        self._lookups: dict[str, asyncio.Task] = {}
        self._retry_at: dict[str, float] = {}
        self._refreshes: set[asyncio.Task] = set()
        self._request_id = 0

    async def _refresh(self, conversation_id: str) -> None:
        self._request_id += 1
        request_id = self._request_id
        if conversation_id not in self._parents:
            detail = await self._comm.get_conversation(conversation_id)
            self._parents[conversation_id] = (
                None
                if (detail.get("type") or "").lower() == "dm"
                else detail.get("parent_conversation_id") or conversation_id
            )
        parent = self._parents[conversation_id]
        if parent is None:
            return
        previous = self._rosters.get(parent)
        if previous and time.monotonic() - previous[1] < _ROSTER_TTL:
            return
        rows = await self._comm.conversation_members(parent)
        members = {}
        for row in rows:
            name = (row.get("display_name") or "").strip()
            member_id = (row.get("member_id") or "").strip()
            if name and member_id:
                members[name.lower()] = (name, member_id)
        previous = self._rosters.get(parent)
        if previous is None or previous[0] < request_id:
            self._rosters[parent] = (request_id, time.monotonic(), members)

    async def _wait_for_refresh(self, conversation_id: str, key: str) -> None:
        async def refresh():
            try:
                await self._refresh(conversation_id)
            except Exception:
                # Lookup errors leave the previous roster available.
                pass

        task = asyncio.create_task(refresh())
        self._refreshes.add(task)
        task.add_done_callback(self._refreshes.discard)
        try:
            # Leave slow requests running so they can refresh the next send.
            await asyncio.wait({task}, timeout=_LOOKUP_TIMEOUT)
        finally:
            self._retry_at[key] = time.monotonic() + _RETRY_DELAY
            self._lookups.pop(key, None)

    async def resolve(self, conversation_id: str, text: str) -> tuple[str, list[dict]]:
        if not text or "@" not in text:
            return text, []
        try:
            parent = self._parents.get(conversation_id, conversation_id)
            if parent is None:
                return text, []
            roster = self._rosters.get(parent)
            if roster is None or time.monotonic() - roster[1] >= _ROSTER_TTL:
                lookup = self._lookups.get(parent) or self._lookups.get(conversation_id)
                retry_at = max(
                    self._retry_at.get(parent, 0), self._retry_at.get(conversation_id, 0)
                )
                if lookup is None and time.monotonic() >= retry_at:
                    lookup = asyncio.create_task(self._wait_for_refresh(conversation_id, parent))
                    self._lookups[parent] = lookup
                if lookup is not None:
                    await asyncio.shield(lookup)
            roster = self._rosters.get(self._parents.get(conversation_id))
            return _resolve(text, roster[2]) if roster else (text, [])
        except Exception:
            return text, []
