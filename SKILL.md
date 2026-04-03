---
name: gemini-cli-local-api
description: Expose Gemini CLI as a reusable local API for scripts and other tools without managing GEMINI_API_KEY. Use when Gemini CLI has already been authenticated with a Google account and you need headless automation, a localhost HTTP wrapper, Python or Node helper functions, or a safe auth-cache status check.
---

# Gemini CLI Local API

Use the supported Gemini CLI headless surface first.

## Files

- `README.md`: Human-facing setup, examples, endpoint reference, and limits.
- `gemini_cli_api_server.py`: Primary localhost HTTP wrapper around Gemini CLI.
- `gemini_cli_api_server.js`: Localhost HTTP wrapper around Gemini CLI.
- `gemini_client.py`: Python helpers for direct CLI calls or the local HTTP API.
- `gemini-client.js`: Node helpers for direct CLI calls or the local HTTP API.

## Workflow

1. Ensure Gemini CLI is available either as `gemini` on `PATH` or through `npx @google/gemini-cli`.
2. Run Gemini CLI once interactively and sign in with Google.
3. For direct automation inside Python or Node, call the helper modules in this folder.
4. For other tools that need HTTP, start `gemini_cli_api_server.py` and use the discovery routes (`/`, `/health`, `/version`, `/models`, `/features`, `/sessions`) plus the execution routes (`/v1/run`, `/v1/generate`, `/v1/text`, `/v1/stream`).

## Constraints

- Treat `%USERPROFILE%\.gemini\oauth_creds.json` or `~/.gemini/oauth_creds.json` as an internal cache.
- Read only safe metadata from the auth cache, such as whether it exists and whether `expiry_date` is past due.
- Do not expose or log `access_token`, `refresh_token`, or `id_token`.
- Prefer Gemini CLI headless mode over direct calls to Google's REST endpoints. Gemini's docs explicitly support cached authentication for headless CLI use, but they do not document the cache file as a stable public REST client contract.
- If cached auth is missing, instruct the user to run `gemini` or `npx @google/gemini-cli` once interactively and sign in.

## Notes

- The wrappers support `GEMINI_CLI_BIN` and optional `GEMINI_CLI_ARGS` when `gemini` is not on `PATH`.
- The wrappers also respect `GEMINI_CLI_HOME` for isolated Gemini CLI state in restricted environments.
- The local HTTP server binds to `127.0.0.1` by default. Keep it local unless you add your own auth and network controls.
- Prefer the Python server in constrained Windows environments where Node child-process spawning may be blocked.
- Expose session listing and deletion only through Gemini CLI's documented session-management flags, not by manipulating on-disk session files directly.
