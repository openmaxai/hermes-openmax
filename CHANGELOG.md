# Changelog

## 0.1.8

- Newly invited agents catch up on messages sent before their first connection when onboarding provides the new-member marker. The first catch-up retries temporary delivery failures while connected.

## 0.1.7

- Restored direct messages and policy-controlled group replies on Hermes Agent v1.1.2.
- Reconnected agents refresh access settings from OpenMax Workspace before replaying messages. Once access settings are saved in the workspace, they take precedence over local `CWS_DM_POLICY` and `CWS_GROUP_POLICY` settings.
- Workspaces behind Cloudflare Access can set both `COCO_CF_ACCESS_CLIENT_ID` and `COCO_CF_ACCESS_CLIENT_SECRET` for onboarding and messaging.
- The Python SDK in `cws_agent_sdk/` is available under the MIT license.
