# Mythic API Bruno Collection

Auto-generated from `Mythic_Scripting` (scripting version `0.2.8`).

## Quick Start

1. Open this `bruno/` folder in [Bruno](https://www.usebruno.com/).
2. Select the **Mythic** environment and set `base_url` plus your `apitoken` (or `username`/`password`).
3. Note: Mythic typically uses a self-signed TLS cert on port `7443`—disable SSL certificate verification in Bruno settings if needed.
4. If you don't have an API token yet, run `Auth/login` first, then `Auth/login__create_apitoken`.

## Regenerating

```bash
python3 scripts/generate_bruno.py --out bruno
```

Total HTTP/GraphQL requests: **77**

## WebSocket Subscriptions (Not Included as `.bru` Requests)

Bruno's `.bru` GraphQL format is HTTP-only. The following streaming functions in `mythic/mythic.py` use WebSocket subscriptions (`wss://.../graphql/`):

- `Auth` / `subscribe_custom_query`
- `Callbacks` / `subscribe_new_callbacks`
- `File Browser` / `subscribe_new_filebrowser`
- `Files` / `subscribe_new_downloaded_files`
- `Payloads` / `waitfor_payload_complete`
- `Processes` / `subscribe_new_processes`
- `Task Output` / `subscribe_new_task_output`
- `Task Output` / `waitfor_for_task_output`
- `Tasks` / `subscribe_new_tasks`
- `Tasks` / `subscribe_new_tasks_and_updates`
- `Tasks` / `waitfor_task_complete`
