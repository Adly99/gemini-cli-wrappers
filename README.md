# Gemini CLI Local API

Use Gemini CLI as a local API for other tools without distributing or storing a
`GEMINI_API_KEY`.

This project does **not** treat Gemini CLI's OAuth cache as a public REST API
contract. Instead, it uses the **supported** integration surface from Gemini's
official docs: run Gemini CLI in **headless mode** with cached authentication,
then wrap that in Python, Node, or a localhost HTTP server.

## What this gives you

- `gemini_client.py`: direct Python helpers for Gemini CLI headless mode
- `gemini-client.js`: direct Node helpers for Gemini CLI headless mode
- `gemini_cli_api_server.py`: the primary local HTTP wrapper for tools that prefer HTTP
- `gemini_cli_api_server.js`: optional Node prototype server for environments where Node spawning is available
- `SKILL.md`: concise skill instructions for agents or future Codex reuse
- Discovery endpoints for auth, version, models, features, and sessions
- Headless request options for `resume`, `stdinText`, `includeDirectories`,
  `allowedMcpServerNames`, `extensions`, `sandbox`, `approvalMode`, and `debug`

## Why this approach

Google documents two facts that matter here:

1. If you sign in with Google, Gemini CLI caches credentials locally for future
   sessions.
2. Headless mode can use an existing cached authentication credential.

That means the safest reusable integration is:

1. authenticate once with Gemini CLI
2. call `gemini --prompt ... --output-format ...`
3. let Gemini CLI handle auth details internally

## What this project does not promise

- It does **not** refresh OAuth tokens itself through Google's REST endpoints.
- It does **not** depend on undocumented fields like `client_secret` or
  `token_uri` being present in `oauth_creds.json`.
- It does **not** expose raw tokens to downstream tools.

The current cache file on this machine contains fields such as
`access_token`, `refresh_token`, `expiry_date`, `id_token`, `scope`, and
`token_type`, but that file should be treated as an internal implementation
detail. This project only reads safe status metadata from it.

## Prerequisites

- Node.js 18+ for the local HTTP server and the Node client
- Python 3.9+ for the Python client
- Gemini CLI available as either:
  - a global `gemini` command, or
  - `npx @google/gemini-cli`

## One-time authentication

Run Gemini CLI once interactively and sign in with Google.

### Windows PowerShell

```powershell
gemini
```

If you do not have a global install yet:

```powershell
npx @google/gemini-cli
```

After a successful sign-in, Gemini CLI stores cached auth in:

```text
%USERPROFILE%\.gemini\oauth_creds.json
```

The helpers in this folder only inspect that file to answer questions like
"is cached auth present?" and "is the cached token expired?".

## Quick start

### Important: `GET /...` and `POST /...` are HTTP requests

They are not commands for `cmd.exe`.

Use one of these instead:

```bat
curl.exe http://127.0.0.1:3322/
python gemini_client.py health
python gemini_client.py generate "Write a long answer"
python gemini_client.py generate --server "Write a long answer"
```

### 1. Start the local HTTP API

```powershell
python .\gemini_cli_api_server.py
```

Default bind:

- host: `127.0.0.1`
- port: `3322`

Optional overrides:

```powershell
$env:HOST = "127.0.0.1"
$env:PORT = "3322"
python .\gemini_cli_api_server.py
```

If `gemini` is not on `PATH`, point the wrappers to a specific executable:

```powershell
$env:GEMINI_CLI_BIN = "npx.cmd"
$env:GEMINI_CLI_ARGS = "--yes @google/gemini-cli"
python .\gemini_cli_api_server.py
```

If you are running in a restricted environment and Gemini CLI cannot access its
normal home directory, isolate its state with `GEMINI_CLI_HOME` and then sign in
once using the same setting:

```powershell
$env:GEMINI_CLI_HOME = "$PWD\\.gemini-home"
npx @google/gemini-cli
python .\gemini_cli_api_server.py
```

### 2. Check health

```powershell
Invoke-RestMethod http://127.0.0.1:3322/health
```

In `cmd.exe`:

```bat
curl.exe http://127.0.0.1:3322/health
python gemini_client.py health
```

Example response:

```json
{
  "ok": true,
  "cliAvailable": true,
  "command": "npx.cmd --yes @google/gemini-cli",
  "auth": {
    "exists": true,
    "path": "C:\\Users\\you\\.gemini\\oauth_creds.json",
    "expired": false,
    "expiresAt": "2026-04-03T14:07:00.000Z",
    "tokenType": "Bearer",
    "scopeCount": 3,
    "hasRefreshToken": true
  }
}
```

You can also inspect the API surface directly:

```powershell
Invoke-RestMethod http://127.0.0.1:3322/features
Invoke-RestMethod http://127.0.0.1:3322/models
Invoke-RestMethod http://127.0.0.1:3322/version
```

### 3. Generate a response over HTTP

```powershell
$body = @{
  prompt = "Explain how to call Gemini CLI from another script."
  model = "flash"
  approvalMode = "default"
  sandbox = $false
} | ConvertTo-Json

Invoke-RestMethod `
  -Method Post `
  -Uri http://127.0.0.1:3322/v1/generate `
  -ContentType 'application/json' `
  -Body $body
```

In `cmd.exe`:

```bat
python gemini_client.py generate --server "Explain how to call Gemini CLI from another script."
```

### 4. Stream NDJSON events over HTTP

```powershell
$body = @{
  prompt = "Write a short release note about adding a local Gemini API wrapper."
  model = "flash"
} | ConvertTo-Json

Invoke-WebRequest `
  -Method Post `
  -Uri http://127.0.0.1:3322/v1/stream `
  -ContentType 'application/json' `
  -Body $body
```

The response body is newline-delimited JSON. Each line is one Gemini CLI event.

### 5. Use piped input plus a prompt

```powershell
$body = @{
  stdinText = Get-Content .\README.md -Raw
  prompt = "Summarize this file in 5 bullets."
  model = "flash"
} | ConvertTo-Json -Depth 4

Invoke-RestMethod `
  -Method Post `
  -Uri http://127.0.0.1:3322/v1/generate `
  -ContentType 'application/json' `
  -Body $body
```

### 6. Resume the latest saved session

```powershell
$body = @{
  prompt = "Continue from where we left off and summarize the next step."
  resume = "latest"
} | ConvertTo-Json

Invoke-RestMethod `
  -Method Post `
  -Uri http://127.0.0.1:3322/v1/generate `
  -ContentType 'application/json' `
  -Body $body
```

## HTTP API

### `GET /`

Returns the API name, base routes, and the supported feature catalog.

### `GET /health`

Returns:

- whether the wrapper is alive
- whether Gemini CLI can be resolved
- which command will be used
- the detected Gemini CLI version when available
- safe auth-cache status

### `GET /auth/status`

Returns safe metadata from the local auth cache:

- cache path
- whether it exists
- whether `expiry_date` is already in the past
- token type
- scope count
- whether a refresh token is present

This endpoint never returns raw credentials.

### `GET /version`

Returns the installed Gemini CLI version and the resolved command used to launch
it.

### `GET /models`

Returns the documented Gemini CLI model aliases:

- `auto`
- `pro`
- `flash`
- `flash-lite`

along with their documented target models and notes.

### `GET /features`

Returns the supported routes, request fields, output formats, and model alias
catalog exposed by this local API.

### `GET /sessions`

Wraps `gemini --list-sessions` and returns:

- the raw CLI output
- a best-effort parsed session list
- index, title, relative time, and short session id when present

### `DELETE /sessions/{id_or_index}`

Wraps `gemini --delete-session <id_or_index>`.

Use either:

- a numeric index from `GET /sessions`
- a full session id

### `POST /v1/run`

Generic headless route for `text` or `json` output formats.

### `POST /v1/generate`

Request body:

```json
{
  "prompt": "optional string when stdinText is provided",
  "stdinText": "optional stdin payload",
  "outputFormat": "optional for /v1/run only: text or json",
  "model": "optional model or alias such as auto, pro, flash, flash-lite",
  "resume": "optional session id, numeric index, or latest",
  "approvalMode": "optional: default | auto_edit | yolo",
  "sandbox": false,
  "includeDirectories": ["optional", "directory", "paths"],
  "allowedMcpServerNames": ["optional", "mcp", "server", "names"],
  "extensions": ["optional", "extension", "names"],
  "debug": false,
  "cwd": "optional working directory",
  "timeoutMs": 300000
}
```

Response shape:

```json
{
  "response": "Gemini output here",
  "stats": {},
  "error": null,
  "meta": {
    "transport": "gemini-cli-headless",
    "command": "gemini"
  }
}
```

### `POST /v1/text`

Runs the same headless request flow as `/v1/generate`, but returns plain text
output wrapped in JSON:

```json
{
  "ok": true,
  "outputFormat": "text",
  "text": "Gemini text output here",
  "meta": {
    "transport": "gemini-cli-headless",
    "command": "gemini"
  }
}
```

### `POST /v1/stream`

Uses the same request body as `/v1/generate`, but returns
`application/x-ndjson`. Each line is a JSON event. Event types come from Gemini
CLI headless streaming mode, including:

- `init`
- `message`
- `tool_use`
- `tool_result`
- `error`
- `result`

The stream starts with a wrapper-emitted `meta` event that includes the resolved
launch command.

## Python usage

### Direct CLI mode

```python
from gemini_client import ask_gemini, ask_gemini_text, stream_gemini, list_sessions

result = ask_gemini(
    "Summarize the purpose of this repository in 3 bullets.",
    model="flash",
)
print(result["response"])

text = ask_gemini_text(
    stdin_text="name,score\nA,10\nB,12\n",
    prompt="Convert this CSV into one short sentence.",
    model="flash-lite",
)
print(text)

print(list_sessions())

for event in stream_gemini("Write a small changelog entry.", model="flash"):
    print(event)
```

### Local HTTP API mode

```python
from gemini_client import GeminiCliApiClient

client = GeminiCliApiClient()
print(client.health())
print(client.version())
print(client.models())
print(client.features())
print(client.sessions())

result = client.generate(
    "Explain why using Gemini CLI headless mode is safer than scraping OAuth tokens."
)
print(result["response"])

print(client.text("Reply in one sentence about local wrappers."))
print(client.run(prompt="Return JSON-safe output.", model="flash"))
print(client.delete_session(1))
```

## Node usage

### Direct CLI mode

```javascript
const { askGemini, streamGemini } = require("./gemini-client");

(async () => {
  const result = await askGemini(
    "Explain the value of a localhost wrapper around Gemini CLI.",
    { model: "flash" }
  );

  console.log(result.response);

  for await (const event of streamGemini("Write a tiny release note.", { model: "flash" })) {
    console.log(event);
  }
})();
```

### Local HTTP API mode

```javascript
const { GeminiCliApiClient } = require("./gemini-client");

(async () => {
  const client = new GeminiCliApiClient();
  console.log(await client.health());
  console.log(await client.version());
  console.log(await client.models());
  console.log(await client.features());
  console.log(await client.sessions());

  const result = await client.generate(
    "List 3 benefits of using headless mode from another tool."
  );
  console.log(result.response);

  console.log(await client.text("Reply in one short sentence."));
  console.log(await client.run({ prompt: "Return the normal wrapper payload." }));
  console.log(await client.deleteSession(1));
})();
```

## Server behavior

- The server listens on `127.0.0.1` by default so it stays local.
- The server prefers a global `gemini` install.
- If `gemini` is unavailable, it can fall back to `npx @google/gemini-cli`.
- The server forwards supported CLI options only.
- The server never returns raw OAuth credentials.
- The Python server is the validated path in this workspace. The Node server is included for environments where Node child-process execution is allowed.
- Session listing and deletion are exposed because Gemini CLI documents those as supported command-line flows.
- `POST /v1/run` intentionally limits output formats to `text` and `json`; use `/v1/stream` for `stream-json`.

## Troubleshooting

### `Gemini CLI was not found`

Install Gemini CLI globally:

```powershell
npm install -g @google/gemini-cli
```

Or point the wrapper to `npx.cmd`:

```powershell
$env:GEMINI_CLI_BIN = "npx.cmd"
$env:GEMINI_CLI_ARGS = "--yes @google/gemini-cli"
```

### Auth cache exists but requests fail

Run Gemini CLI interactively again:

```powershell
gemini
```

Then complete the browser sign-in flow if prompted.

### `EPERM ... realpath` or other home-directory sandbox errors

Gemini CLI supports relocating its state with `GEMINI_CLI_HOME`. In restricted
or sandboxed environments, point that variable at a writable directory and sign
in again under that isolated CLI home:

```powershell
$env:GEMINI_CLI_HOME = "$PWD\\.gemini-home"
npx @google/gemini-cli
```

After that, start the local API with the same environment variable still set.

### Other tools hang waiting for permission

If your prompt causes Gemini CLI to use tools, you may need an explicit
approval mode. Example:

```json
{
  "prompt": "Inspect this repo and summarize the TODOs.",
  "approvalMode": "yolo"
}
```

Use `yolo` only if you trust the tool call path.

### Sessions are empty or different than expected

Gemini CLI session history is project-specific. If you change `cwd`, switch
directories, or change `GEMINI_CLI_HOME`, you may see a different session list.

## Validation commands

These do not require live Gemini output:

```powershell
python .\gemini_client.py --help
python .\gemini_cli_api_server.py --help
python .\gemini_client.py
python .\gemini_cli_api_server.py
node .\gemini-client.js
node --check .\gemini_cli_api_server.js
```

## Sources

- [Gemini CLI repository](https://github.com/google-gemini/gemini-cli)
- [Headless mode reference](https://geminicli.com/docs/cli/headless/)
- [Authentication setup](https://geminicli.com/docs/get-started/authentication/)
- [Quota and pricing](https://geminicli.com/docs/resources/quota-and-pricing/)
