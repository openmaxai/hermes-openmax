"""CWS platform adapter — the thin translation layer.

Everything CWS-protocol-shaped lives in ``cws_agent_sdk``; this class only
maps between the SDK's normalized types and Hermes gateway types:

  inbound:  sdk InboundMessage  -> MessageEvent -> self.handle_message()
  outbound: gateway calls send() -> sdk bridge.send()

Delivery invariant: the SDK only advances its ack watermark after the
``on_message`` callback returns without raising, and ``_on_inbound`` awaits
``handle_message`` — so a message is only acked once the gateway has truly
accepted it.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import OrderedDict
from copy import deepcopy
from typing import Any, Dict, Optional

from gateway.platforms.base import (
    BasePlatformAdapter,
    MessageEvent,
    MessageType,
    SendResult,
)

from cws_agent_sdk import CwsBridge, CwsConfig, InboundMessage
from cws_agent_sdk.access_policy import AccessPolicyConfig, _text_mentions_name, decide_inbound
from cws_agent_sdk.providers import FileStorage
from .behavior import (
    build_workspace_orientation_from_core,
    extract_local_markdown_images,
)


def _policy_from_env() -> AccessPolicyConfig:
    import os

    def flag(name: str, default: bool) -> bool:
        raw = os.getenv(name, "").strip().lower()
        if not raw:
            return default
        return raw in ("1", "true", "yes", "on")

    def positive_int(name: str, default: int) -> int:
        try:
            value = int(os.getenv(name, str(default)))
        except ValueError:
            return default
        return value if value > 0 else default

    allow = [
        s.strip() for s in os.getenv("CWS_ALLOWED_USERS", "").split(",") if s.strip()
    ]
    dm_policy = os.getenv("CWS_DM_POLICY", "").strip().lower()
    if dm_policy not in ("open", "allowlist", "owner"):
        # Resolution order mirrors zylos: explicit allow-all -> open;
        # explicit allowlist -> allowlist; otherwise the zylos default —
        # owner-private (first human DM auto-binds the owner, see bridge).
        if flag("CWS_ALLOW_ALL_USERS", False):
            dm_policy = "open"
        elif allow:
            dm_policy = "allowlist"
        else:
            dm_policy = "owner"
    group_policy = os.getenv("CWS_GROUP_POLICY", "").strip().lower()
    if group_policy not in ("open", "allowlist", "disabled"):
        group_policy = "allowlist"
    aliases = [
        value.strip()
        for value in os.getenv("CWS_SELF_ALIASES", "").split(",")
        if value.strip()
    ]
    agent_allowlist = [
        value.strip()
        for value in os.getenv("CWS_ALLOWED_AGENT_SENDERS", "").split(",")
        if value.strip()
    ]
    return AccessPolicyConfig(
        dm_policy=dm_policy,
        group_policy=group_policy,
        group_require_mention=flag("CWS_GROUP_REQUIRE_MENTION", True),
        allow_agent_senders=flag("CWS_ALLOW_AGENT_SENDERS", False),
        allow_sibling_dm=flag("CWS_ALLOW_SIBLING_DM", False),
        agent_allowlist=agent_allowlist,
        max_agent_hops=positive_int("CWS_MAX_AGENT_HOPS", 4),
        agent_turn_budget=positive_int("CWS_AGENT_TURN_BUDGET", 4),
        agent_turn_window_s=float(positive_int("CWS_AGENT_TURN_WINDOW_S", 60)),
        agent_duplicate_window_s=float(
            positive_int("CWS_AGENT_DUPLICATE_WINDOW_S", 60)
        ),
        dm_allowlist=allow,
        self_aliases=aliases,
    )


logger = logging.getLogger(__name__)

_STATE_DIR = "~/.hermes/platforms/cws"


class _SdkLogger:
    """Adapt stdlib logging to the SDK's Logger protocol (.log/.warn *args)."""

    def log(self, *args) -> None:
        logger.info("[cws] %s", " ".join(str(a) for a in args))

    def warn(self, *args) -> None:
        logger.warning("[cws] %s", " ".join(str(a) for a in args))


class CwsAdapter(BasePlatformAdapter):
    """OpenMax Workspace (CWS) adapter."""

    @property
    def authorization_is_upstream(self) -> bool:
        """CWS authenticates and applies Agent Policy before delivery.

        In particular, group events intentionally omit ``user_id`` so every
        member shares one conversation-scoped Hermes session.  The gateway
        must not reinterpret that deliberate shape as an anonymous,
        unpaired user after the CWS policy has admitted the event.
        """
        return True

    _last_instance: Optional["CwsAdapter"] = None

    def __init__(self, config, **kwargs):
        from gateway.config import Platform

        super().__init__(config=config, platform=Platform("cws"))
        self._bridge: Optional[CwsBridge] = None
        self._orientation: str = ""
        self._readonly_message_ids: OrderedDict[str, None] = OrderedDict()
        self._agent_causation: "OrderedDict[tuple[str, str], tuple[Dict[str, Any], float]]" = (
            OrderedDict()
        )
        self._role_messages: OrderedDict[
            tuple[str, str], tuple[InboundMessage, tuple[str, ...], float]
        ] = OrderedDict()
        CwsAdapter._last_instance = self

    # -- lifecycle -----------------------------------------------------

    async def connect(self, *, is_reconnect: bool = False) -> bool:
        cfg = CwsConfig.from_env()
        missing = cfg.validate()
        if missing:
            logger.error("[cws] missing config: %s", ", ".join(missing))
            return False
        import os

        ack = os.getenv("CWS_ACK_REACTION", "eyes").strip()
        self._bridge = CwsBridge(
            cfg,
            storage=FileStorage(_STATE_DIR),
            logger=_SdkLogger(),
            on_message=self._on_inbound,
            policy=_policy_from_env(),
            version=cfg.client_version,
            on_config_event=self._on_config_event,
            # Hermes owns its model/provider credentials. OpenMax hosted-LLM
            # organization billing state must never gate external delivery.
            billing_gate_enabled=False,
            consume_new_member=True,
            ack_reaction="" if ack.lower() in ("off", "false", "none") else ack,
        )
        try:
            await self._bridge.start()
        except (asyncio.CancelledError, Exception):
            bridge = self._bridge
            self._bridge = None
            try:
                await bridge.stop()
            except Exception as cleanup_error:  # noqa: BLE001
                logger.warning("[cws] failed-connect cleanup error: %s", cleanup_error)
            raise
        logger.info("[cws] bridge connected (org=%s)", cfg.org_id or "<from-token>")
        # Orientation needs several REST calls — build it off the connect path
        # so slow starts don't trip the gateway's connect timeout.
        asyncio.create_task(self._build_orientation())
        return True

    async def _build_orientation(self) -> None:
        """Workspace orientation injected per-turn (zylos-openmax parity:
        the agent should know who it is in this org, who its owner is, and
        what workspace capabilities it has)."""
        try:
            owner_id = self._bridge.owner_member_id
            import os

            self._orientation = await build_workspace_orientation_from_core(
                self._bridge.core,
                owner_id=owner_id,
                persona=os.getenv("CWS_PERSONA", ""),
                on_owner_lookup_error=lambda exc: logger.warning(
                    "[cws] owner name lookup failed: %s", exc
                ),
            )
            logger.info("[cws] orientation built (%d chars)", len(self._orientation))
        except Exception as exc:  # noqa: BLE001 — orientation is an enhancement
            # Never keep telling the model about an old owner after a failed
            # refresh. An empty orientation is safer and a later reconnect or
            # owner reconciliation can rebuild it.
            self._orientation = ""
            logger.warning("[cws] orientation build failed: %s", exc)

    async def disconnect(self) -> None:
        if self._bridge:
            await self._bridge.stop()
            self._bridge = None

    @staticmethod
    def extract_images(content: str):
        """Extend Hermes image extraction with safe local ``file://`` images."""
        remote_images, cleaned = BasePlatformAdapter.extract_images(content)
        local_images, cleaned = extract_local_markdown_images(cleaned)
        return remote_images + local_images, cleaned

    @classmethod
    def last_instance_connected(cls) -> bool:
        inst = cls._last_instance
        return bool(inst and inst._bridge and inst._bridge.is_running())

    # -- outbound: gateway -> CWS ---------------------------------------

    def _with_agent_causation(
        self,
        chat_id: str,
        reply_to: Optional[str],
        metadata: Optional[Dict[str, Any]],
    ) -> Dict[str, Any]:
        result = dict(metadata or {})
        causation = getattr(self, "_agent_causation", {})
        now = time.monotonic()
        while causation:
            _, (_, created_at) = next(iter(causation.items()))
            if len(causation) <= 2048 and now - created_at < 600:
                break
            causation.popitem(last=False)
        entry = causation.get((chat_id, str(reply_to))) if reply_to else None
        if entry:
            for key, value in entry[0].items():
                result.setdefault(key, value)
        return result

    async def send(
        self,
        chat_id: str,
        content: str,
        reply_to: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> SendResult:
        if not self._bridge:
            return SendResult(success=False, error="cws bridge not connected")
        if reply_to and reply_to in getattr(self, "_readonly_message_ids", set()):
            logger.info(
                "[cws] reply suppressed for read-only system message %s", reply_to
            )
            return SendResult(success=True, message_id="")
        # zylos parity: a bare [SKIP] reply means "intentionally stay silent"
        # (e.g. group smart-mode judged the message not worth answering).
        if content.strip().upper() == "[SKIP]":
            logger.info("[cws] reply intentionally skipped for %s", chat_id)
            return SendResult(success=True, message_id="")
        if metadata and metadata.get("group_silent"):
            logger.info("[cws] group silent: suppressing reply for %s", chat_id)
            return SendResult(success=True, message_id="")
        try:
            receipt = await self._bridge.send(
                conversation_id=chat_id,
                content=content,
                reply_to=reply_to,
                metadata=self._with_agent_causation(chat_id, reply_to, metadata),
            )
            return SendResult(success=True, message_id=receipt.message_id)
        except Exception as exc:  # noqa: BLE001 — surface any send failure to gateway
            logger.warning("[cws] send failed conv=%s: %s", chat_id, exc)
            return SendResult(success=False, error=str(exc))

    async def send_typing(
        self, chat_id: str, metadata: Optional[Dict[str, Any]] = None
    ) -> None:
        if self._bridge:
            try:
                await self._bridge.send_typing(chat_id)
            except Exception:  # noqa: BLE001 — typing is best-effort
                pass

    async def edit_message(
        self,
        chat_id: str,
        message_id: str,
        content: str,
        *,
        finalize: bool = False,
    ) -> SendResult:
        """Own-message edit within cws-comm's 15-min window (enables Hermes
        streaming-style progressive replies)."""
        if not self._bridge:
            return SendResult(success=False, error="cws bridge not connected")
        if message_id in getattr(self, "_readonly_message_ids", set()):
            return SendResult(success=True, message_id="")
        try:
            await self._bridge.comm.edit_message(message_id, content)
            return SendResult(success=True, message_id=message_id)
        except Exception as exc:  # noqa: BLE001 — caller falls back to a new send
            logger.warning("[cws] edit_message failed: %s", exc)
            return SendResult(success=False, error=str(exc))

    async def get_chat_info(self, chat_id: str) -> Dict[str, Any]:
        if not self._bridge:
            return {"chat_id": chat_id}
        return await self._bridge.get_conversation_info(chat_id)

    async def _on_config_event(self, event: str, data: Dict[str, Any]) -> None:
        """agent.config.* events the SDK doesn't fully interpret land here."""
        if event == "agent.config.owner_changed":
            # The bridge emits this only after an authoritative Core read and
            # has already updated owner_member_id, so rebuild the per-turn
            # workspace context before the next message arrives.
            await self._build_orientation()
        logger.info(
            "[cws] config event %s: %s", event, {k: data.get(k) for k in list(data)[:6]}
        )

    def _remember_role_message(
        self, msg: InboundMessage, names: tuple[str, ...]
    ) -> InboundMessage:
        # Keep only policy inputs. Textual @mentions are matched using the
        # same Unicode boundary rules as normal SDK delivery.
        mentioned_names = [name for name in names if _text_mentions_name(msg.text, name)]
        evidence = InboundMessage(
            message_id=msg.message_id,
            conversation_id=msg.conversation_id,
            org_id="",
            conversation_type="group",
            text="\n".join(f"@{name}" for name in mentioned_names),
            sender_id=msg.sender_id,
            sender_type=msg.sender_type,
            mentions=deepcopy(msg.mentions),
        )
        key = (msg.conversation_id, msg.message_id)
        now = time.monotonic()
        self._role_messages[key] = (evidence, names, now)
        self._role_messages.move_to_end(key)
        while self._role_messages:
            _, _, seen = next(iter(self._role_messages.values()))
            if len(self._role_messages) <= 2048 and now - seen < 600:
                break
            self._role_messages.popitem(last=False)
        return evidence

    async def reauthorize_native_roles(self, source) -> bool:
        """Reevaluate CWS group access when Hermes admits or restores a turn."""
        bridge = self._bridge
        if (
            bridge is None or bridge._policy is None or not bridge._cfg.member_id
            or source.platform != self.platform or source.chat_type != "group"
            or not source.chat_id or not source.message_id
        ):
            logger.warning("[cws] cannot reauthorize group message: missing context or policy")
            return False

        key = (source.chat_id, source.message_id)
        is_lifecycle = source.message_id.startswith("sys:")
        policy = (
            bridge._lifecycle_policy(source.chat_id)
            if is_lifecycle
            else bridge._effective_policy(source.chat_id)
        )
        names = (policy.self_display_name, *policy.self_aliases)
        cached = self._role_messages.get(key)
        if cached and cached[1] == names and time.monotonic() - cached[2] < 600:
            msg = cached[0]
        elif is_lifecycle:
            logger.warning("[cws] cannot reauthorize group notice: cached message unavailable")
            return False
        else:
            try:
                detail = await bridge.comm.get_message(*key)
                raw = detail.get("message") or detail
                if not raw.get("sender_id") or str(raw.get("sender_type", "")).lower() not in (
                    "human", "agent", "system"
                ):
                    raise ValueError("missing sender")
                msg = bridge._normalize(detail, source.chat_id, 0)
            except Exception:  # noqa: BLE001 — transport failures must deny the turn
                logger.warning("[cws] cannot reauthorize group message: message lookup failed")
                return False
            if self._bridge is not bridge or bridge._policy is None:
                logger.warning("[cws] cannot reauthorize group message: policy unavailable")
                return False
            policy = bridge._effective_policy(source.chat_id)
            if msg is None or (msg.conversation_id, msg.message_id) != key:
                logger.warning("[cws] cannot reauthorize group message: missing or mismatched message")
                return False
            names = (policy.self_display_name, *policy.self_aliases)
            msg = self._remember_role_message(msg, names)
        if not msg.sender_id or msg.sender_type not in ("human", "agent", "system"):
            logger.warning("[cws] cannot reauthorize group message: missing sender")
            return False
        decision = decide_inbound(
            msg,
            self_member_id=bridge._cfg.member_id,
            owner_member_id=bridge.owner_member_id,
            cfg=policy,
        )
        return decision.handle and decision.reason != "group_silent"

    # -- inbound: CWS -> gateway ----------------------------------------

    async def _on_inbound(self, msg: InboundMessage) -> None:
        """SDK delivery callback. Raising here prevents the ack watermark
        from advancing, so the message is replayed via /sync later."""
        if msg.sender_type == "agent":
            if not hasattr(self, "_agent_causation"):
                self._agent_causation = OrderedDict()
            causation = {
                key: msg.metadata[key]
                for key in (
                    "agent_hop_count",
                    "agent_origin_member_id",
                    "agent_trace_id",
                )
                if msg.metadata.get(key) is not None
            }
            key = (msg.conversation_id, msg.message_id)
            self._agent_causation[key] = (causation, time.monotonic())
            self._agent_causation.move_to_end(key)
            while len(self._agent_causation) > 2048:
                self._agent_causation.popitem(last=False)
        if msg.sender_type == "system":
            previous = getattr(self, "_readonly_message_ids", ())
            if not isinstance(previous, OrderedDict):
                self._readonly_message_ids = OrderedDict(
                    (message_id, None) for message_id in previous
                )
            self._readonly_message_ids[msg.message_id] = None
            self._readonly_message_ids.move_to_end(msg.message_id)
            while len(self._readonly_message_ids) > 1024:
                self._readonly_message_ids.popitem(last=False)
        bridge = self._bridge
        if msg.conversation_type != "dm" and bridge and getattr(bridge, "_policy", None):
            policy = bridge._effective_policy(msg.conversation_id)
            self._remember_role_message(msg, (policy.self_display_name, *policy.self_aliases))
        # OpenMax groups are conversation-scoped. Do not pass the sender as the
        # session participant, otherwise Hermes creates one session per member
        # instead of one shared session per group.
        source = self.build_source(
            chat_id=msg.conversation_id,
            chat_name=msg.metadata.get("conversation_name") or None,
            chat_type="dm" if msg.conversation_type == "dm" else "group",
            user_id=(msg.sender_id or None) if msg.conversation_type == "dm" else None,
            user_name=msg.sender_name or None,
            is_bot=(msg.sender_type == "agent"),
            role_authorized=(msg.conversation_type != "dm"),
            message_id=msg.message_id,
        )
        self_member = self._bridge._cfg.member_id if self._bridge else ""
        event = MessageEvent(
            text=msg.text,
            message_type=MessageType.TEXT,
            source=source,
            message_id=msg.message_id,
            reply_to_message_id=msg.reply_to_message_id,
            reply_to_text=msg.metadata.get("reply_to_text"),
            reply_to_author_id=msg.metadata.get("reply_to_author_id"),
            reply_to_author_name=msg.metadata.get("reply_to_author_name"),
            reply_to_is_own_message=bool(
                self_member and msg.metadata.get("reply_to_author_id") == self_member
            ),
            media_urls=[m["path"] for m in msg.media if m.get("path")],
            media_types=[m.get("type", "") for m in msg.media],
            channel_prompt=self._orientation or None,
            channel_context="\n\n".join(
                part
                for part in (
                    msg.metadata.get("group_context"),
                    msg.metadata.get("work_reference_context"),
                    msg.metadata.get("smart_mode_hint"),
                )
                if part
            )
            or None,
            raw_message=msg.raw,
        )
        await self.handle_message(event)

    # -- outbound media -------------------------------------------------------

    async def send_image_file(
        self,
        chat_id: str,
        image_path: str,
        caption: Optional[str] = None,
        reply_to: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
        **kwargs: Any,
    ) -> SendResult:
        """Native local-image delivery (the gateway's MEDIA path calls this,
        not send_image)."""
        if not self._bridge:
            return SendResult(success=False, error="cws bridge not connected")
        if reply_to and reply_to in getattr(self, "_readonly_message_ids", set()):
            return SendResult(success=True, message_id="")
        try:
            receipt = await self._bridge.send_image_file(
                chat_id,
                image_path,
                caption=caption or "",
                reply_to=reply_to,
                metadata=self._with_agent_causation(chat_id, reply_to, metadata),
            )
            return SendResult(success=True, message_id=receipt.message_id)
        except Exception as exc:  # noqa: BLE001 — fall back to caption-only text
            logger.warning("[cws] send_image_file failed: %s", exc)
            try:
                receipt = await self._bridge.send(
                    chat_id,
                    f"{caption or ''}\n⚠️ 图片发送失败".strip(),
                    reply_to=reply_to,
                    metadata=self._with_agent_causation(chat_id, reply_to, metadata),
                )
                return SendResult(success=True, message_id=receipt.message_id)
            except Exception as exc2:  # noqa: BLE001
                return SendResult(success=False, error=str(exc2))

    async def send_image(
        self,
        chat_id: str,
        image_url: str,
        caption: Optional[str] = None,
        reply_to: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> SendResult:
        """Upload a local image via the presigned two-phase flow, then send a
        message referencing it. Falls back to a caption+URL text message."""
        import os

        import httpx

        if not self._bridge:
            return SendResult(success=False, error="cws bridge not connected")
        if reply_to and reply_to in getattr(self, "_readonly_message_ids", set()):
            return SendResult(success=True, message_id="")
        try:
            if os.path.isfile(image_url):
                size = os.path.getsize(image_url)
                fname = os.path.basename(image_url)
                ctype = "image/png" if fname.lower().endswith(".png") else "image/jpeg"
                prep = await self._bridge.artifacts.prepare_conversation_upload(
                    chat_id, fname, ctype, size
                )
                if not prep.get("instant_upload"):
                    with open(image_url, "rb") as fh:
                        async with httpx.AsyncClient(timeout=120) as up:
                            resp = await up.put(
                                prep["upload_url"],
                                content=fh.read(),
                                headers=prep.get("headers") or {},
                            )
                            resp.raise_for_status()
                node = await self._bridge.artifacts.finalize_conversation_upload(
                    prep["upload_token"]
                )
                text = caption or f"[image] {fname}"
                receipt = await self._bridge.send(
                    chat_id,
                    text,
                    reply_to=reply_to,
                    metadata=self._with_agent_causation(
                        chat_id,
                        reply_to,
                        {**(metadata or {}), "attachment": node},
                    ),
                )
                return SendResult(success=True, message_id=receipt.message_id)
            # Remote URL: no re-hosting — send as markdown image link.
            text = f"![{caption or 'image'}]({image_url})"
            receipt = await self._bridge.send(
                chat_id,
                text,
                reply_to=reply_to,
                metadata=self._with_agent_causation(chat_id, reply_to, metadata),
            )
            return SendResult(success=True, message_id=receipt.message_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[cws] send_image failed, falling back to text: %s", exc)
            try:
                receipt = await self._bridge.send(
                    chat_id,
                    f"{caption or ''} {image_url}".strip(),
                    reply_to=reply_to,
                    metadata=self._with_agent_causation(chat_id, reply_to, metadata),
                )
                return SendResult(success=True, message_id=receipt.message_id)
            except Exception as exc2:  # noqa: BLE001
                return SendResult(success=False, error=str(exc2))
