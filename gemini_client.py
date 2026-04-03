"""Reusable Gemini CLI wrapper for Python tools.

This module uses Gemini CLI headless mode as the supported integration surface.
It does not call Google's REST API directly and it does not expose cached OAuth
tokens. Sign in once with Gemini CLI, then use these helpers from Python code.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Iterator, Sequence
from urllib import error, request


DEFAULT_TIMEOUT_SECONDS = 300
DEFAULT_BASE_URL = "http://127.0.0.1:3322"
LOCAL_NPM_CACHE = Path(__file__).resolve().parent / ".npm-cache"
SUPPORTED_OUTPUT_FORMATS = ("text", "json", "stream-json")
MODEL_ALIASES = {
    "auto": {
        "resolves_to": ["gemini-2.5-pro", "gemini-3-pro-preview"],
        "description": "Default. Uses preview when preview features are enabled.",
    },
    "pro": {
        "resolves_to": ["gemini-2.5-pro", "gemini-3-pro-preview"],
        "description": "For complex reasoning tasks.",
    },
    "flash": {
        "resolves_to": ["gemini-2.5-flash"],
        "description": "Fast, balanced model for most tasks.",
    },
    "flash-lite": {
        "resolves_to": ["gemini-2.5-flash-lite"],
        "description": "Fastest model for simple tasks.",
    },
}
SESSION_HEADER_RE = re.compile(
    r"Available sessions for this project \((?P<count>\d+)\):", re.IGNORECASE
)
SESSION_ITEM_RE = re.compile(
    r"^\s*(?P<index>\d+)\.\s+(?P<label>.+?)\s+\[(?P<id>[^\]]+)\]\s*$"
)
_RESOLVED_COMMAND: "GeminiCliCommand | None" = None


class GeminiCliError(RuntimeError):
    """Raised when Gemini CLI execution or the local API fails."""

    def __init__(self, message: str, *, exit_code: int | None = None) -> None:
        super().__init__(message)
        self.exit_code = exit_code


@dataclass(frozen=True)
class GeminiCliCommand:
    program: str
    args: tuple[str, ...] = ()

    def as_list(self) -> list[str]:
        return [self.program, *self.args]

    def label(self) -> str:
        return " ".join(shlex.quote(part) for part in self.as_list())


@dataclass(frozen=True)
class GeminiCliRunResult:
    invocation: tuple[str, ...]
    stdout: str
    stderr: str
    exit_code: int

    def command_label(self) -> str:
        return " ".join(shlex.quote(part) for part in self.invocation)

    def parse_json(self) -> dict:
        try:
            return json.loads(self.stdout)
        except json.JSONDecodeError as exc:
            raise GeminiCliError(
                "Gemini CLI did not return valid JSON. "
                "Make sure --output-format json is supported by your installed version."
            ) from exc

    def to_dict(self) -> dict:
        return {
            "command": self.command_label(),
            "stdout": self.stdout,
            "stderr": self.stderr,
            "exitCode": self.exit_code,
        }


def get_cli_home_root() -> Path | None:
    """Return the configured GEMINI_CLI_HOME root, if any."""
    cli_home = os.environ.get("GEMINI_CLI_HOME")
    return Path(cli_home) if cli_home else None


def get_auth_file_path() -> Path:
    """Return the current Gemini CLI auth path, respecting GEMINI_CLI_HOME."""
    cli_home = get_cli_home_root()
    if cli_home is not None:
        return cli_home / ".gemini" / "oauth_creds.json"
    return Path.home() / ".gemini" / "oauth_creds.json"


def get_auth_status() -> dict:
    """Return safe auth-cache metadata without exposing token values."""
    auth_file = get_auth_file_path()
    cli_home = get_cli_home_root()
    status = {
        "exists": auth_file.exists(),
        "path": str(auth_file),
        "cli_home": str(cli_home) if cli_home else None,
        "using_cli_home": cli_home is not None,
        "expired": None,
        "expires_at": None,
        "token_type": None,
        "scope_count": 0,
        "has_refresh_token": False,
    }

    if not auth_file.exists():
        return status

    try:
        payload = json.loads(auth_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        status["error"] = f"Could not read auth cache: {exc}"
        return status

    expiry_date = payload.get("expiry_date")
    if isinstance(expiry_date, (int, float)):
        expires_at = datetime.fromtimestamp(expiry_date / 1000, tz=timezone.utc)
        status["expires_at"] = expires_at.isoformat()
        status["expired"] = expires_at <= datetime.now(timezone.utc)

    scope = payload.get("scope")
    if isinstance(scope, str):
        status["scope_count"] = len([part for part in scope.split() if part])
    elif isinstance(scope, list):
        status["scope_count"] = len(scope)

    status["token_type"] = payload.get("token_type")
    status["has_refresh_token"] = bool(payload.get("refresh_token"))
    return status


def has_cached_auth() -> bool:
    """Return whether Gemini CLI has a cached Google login."""
    return bool(get_auth_status()["exists"])


def get_model_catalog() -> dict:
    """Return the documented Gemini CLI model aliases."""
    return {
        "default": "auto",
        "aliases": MODEL_ALIASES,
        "notes": [
            "Alias mappings come from the Gemini CLI cheatsheet in @google/gemini-cli 0.36.0.",
            "auto and pro can resolve to preview models when preview features are enabled.",
            "Concrete model names are also accepted by --model.",
        ],
    }


def get_supported_api_features() -> dict:
    """Return the supported API-level capabilities of this wrapper."""
    return {
        "routes": [
            "GET /",
            "GET /health",
            "GET /auth/status",
            "GET /version",
            "GET /models",
            "GET /features",
            "GET /sessions",
            "DELETE /sessions/{id_or_index}",
            "POST /v1/run",
            "POST /v1/generate",
            "POST /v1/text",
            "POST /v1/stream",
        ],
        "outputFormats": list(SUPPORTED_OUTPUT_FORMATS),
        "requestFields": [
            "prompt",
            "stdinText",
            "outputFormat",
            "model",
            "resume",
            "approvalMode",
            "sandbox",
            "includeDirectories",
            "allowedMcpServerNames",
            "extensions",
            "debug",
            "cwd",
            "timeoutMs",
        ],
        "sessionManagement": True,
        "headlessAuthSupport": True,
        "modelAliases": get_model_catalog()["aliases"],
    }


def _command_candidates() -> list[GeminiCliCommand]:
    cli_bin = os.environ.get("GEMINI_CLI_BIN")
    cli_args_raw = os.environ.get("GEMINI_CLI_ARGS", "")
    cli_args = tuple(
        shlex.split(cli_args_raw, posix=os.name != "nt")
    ) if cli_args_raw else ()

    if cli_bin:
        return [GeminiCliCommand(cli_bin, cli_args)]

    if os.name == "nt":
        return [
            GeminiCliCommand("gemini.cmd"),
            GeminiCliCommand("gemini.exe"),
            GeminiCliCommand("gemini"),
            GeminiCliCommand("npx.cmd", ("--yes", "@google/gemini-cli")),
            GeminiCliCommand("npx", ("--yes", "@google/gemini-cli")),
        ]

    return [
        GeminiCliCommand("gemini"),
        GeminiCliCommand("npx", ("--yes", "@google/gemini-cli")),
    ]


def _command_env(command: GeminiCliCommand) -> dict[str, str]:
    env = os.environ.copy()
    stem = Path(command.program).stem.lower()
    if stem == "npx":
        cache = str(LOCAL_NPM_CACHE)
        env["NPM_CONFIG_CACHE"] = cache
        env["npm_config_cache"] = cache
    return env


def _command_is_available(command: GeminiCliCommand) -> bool:
    try:
        result = subprocess.run(
            [*command.as_list(), "--version"],
            capture_output=True,
            text=True,
            timeout=30,
            encoding="utf-8",
            env=_command_env(command),
        )
    except (FileNotFoundError, subprocess.SubprocessError, OSError):
        return False

    return result.returncode == 0


def resolve_gemini_cli_command() -> GeminiCliCommand:
    """Resolve the first working Gemini CLI command."""
    global _RESOLVED_COMMAND

    if _RESOLVED_COMMAND is not None:
        return _RESOLVED_COMMAND

    for candidate in _command_candidates():
        if _command_is_available(candidate):
            _RESOLVED_COMMAND = candidate
            return candidate

    raise GeminiCliError(
        "Gemini CLI was not found. Install it globally or set GEMINI_CLI_BIN. "
        "The wrapper also supports npx when Node can run @google/gemini-cli."
    )


def _append_repeated_flags(args: list[str], flag: str, values: Sequence[str] | None) -> None:
    if not values:
        return
    for value in values:
        args.extend([flag, str(value)])


def _build_command(
    *,
    prompt: str | None,
    stdin_text: str | None,
    output_format: str | None,
    model: str | None,
    approval_mode: str | None,
    sandbox: bool,
    include_directories: Sequence[str] | None,
    allowed_mcp_server_names: Sequence[str] | None,
    extensions: Sequence[str] | None,
    resume: str | int | None,
    debug: bool,
) -> tuple[GeminiCliCommand, list[str]]:
    if output_format is not None and output_format not in SUPPORTED_OUTPUT_FORMATS:
        raise GeminiCliError(
            f"Unsupported output format {output_format!r}. "
            f"Expected one of {SUPPORTED_OUTPUT_FORMATS}."
        )
    if not prompt and not stdin_text:
        raise GeminiCliError("Provide at least one of prompt or stdin_text.")

    command = resolve_gemini_cli_command()
    args = command.as_list()

    if debug:
        args.append("--debug")
    if model:
        args.extend(["--model", model])
    if resume is not None:
        args.extend(["--resume", str(resume)])
    if approval_mode:
        args.extend(["--approval-mode", approval_mode])
    if sandbox:
        args.append("--sandbox")
    if output_format:
        args.extend(["--output-format", output_format])
    _append_repeated_flags(args, "--include-directories", include_directories)
    _append_repeated_flags(args, "--allowed-mcp-server-names", allowed_mcp_server_names)
    _append_repeated_flags(args, "--extensions", extensions)
    if prompt:
        args.extend(["--prompt", prompt])

    return command, args


def run_gemini_cli(
    *,
    prompt: str | None = None,
    stdin_text: str | None = None,
    output_format: str = "json",
    model: str | None = None,
    resume: str | int | None = None,
    approval_mode: str | None = None,
    sandbox: bool = False,
    include_directories: Sequence[str] | None = None,
    allowed_mcp_server_names: Sequence[str] | None = None,
    extensions: Sequence[str] | None = None,
    debug: bool = False,
    cwd: str | os.PathLike[str] | None = None,
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
    check: bool = True,
) -> GeminiCliRunResult:
    """Run Gemini CLI with supported headless options."""
    command, args = _build_command(
        prompt=prompt,
        stdin_text=stdin_text,
        output_format=output_format,
        model=model,
        approval_mode=approval_mode,
        sandbox=sandbox,
        include_directories=include_directories,
        allowed_mcp_server_names=allowed_mcp_server_names,
        extensions=extensions,
        resume=resume,
        debug=debug,
    )

    try:
        result = subprocess.run(
            args,
            input=stdin_text,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            encoding="utf-8",
            cwd=str(cwd) if cwd else None,
            env=_command_env(command),
        )
    except FileNotFoundError as exc:
        raise GeminiCliError(f"Could not execute Gemini CLI: {exc}") from exc
    except subprocess.TimeoutExpired as exc:
        raise GeminiCliError(
            f"Gemini CLI timed out after {timeout_seconds} seconds"
        ) from exc

    run_result = GeminiCliRunResult(
        invocation=tuple(args),
        stdout=result.stdout,
        stderr=result.stderr,
        exit_code=result.returncode,
    )
    if check and result.returncode != 0:
        message = result.stderr.strip() or result.stdout.strip() or "Gemini CLI returned an error."
        raise GeminiCliError(message, exit_code=result.returncode)
    return run_result


def ask_gemini(
    prompt: str | None = None,
    *,
    stdin_text: str | None = None,
    model: str | None = None,
    resume: str | int | None = None,
    approval_mode: str | None = None,
    sandbox: bool = False,
    include_directories: Sequence[str] | None = None,
    allowed_mcp_server_names: Sequence[str] | None = None,
    extensions: Sequence[str] | None = None,
    debug: bool = False,
    cwd: str | os.PathLike[str] | None = None,
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
) -> dict:
    """Run Gemini CLI headless and return the parsed JSON result."""
    result = run_gemini_cli(
        prompt=prompt,
        stdin_text=stdin_text,
        output_format="json",
        model=model,
        resume=resume,
        approval_mode=approval_mode,
        sandbox=sandbox,
        include_directories=include_directories,
        allowed_mcp_server_names=allowed_mcp_server_names,
        extensions=extensions,
        debug=debug,
        cwd=cwd,
        timeout_seconds=timeout_seconds,
        check=True,
    )
    return result.parse_json()


def ask_gemini_text(
    prompt: str | None = None,
    *,
    stdin_text: str | None = None,
    model: str | None = None,
    resume: str | int | None = None,
    approval_mode: str | None = None,
    sandbox: bool = False,
    include_directories: Sequence[str] | None = None,
    allowed_mcp_server_names: Sequence[str] | None = None,
    extensions: Sequence[str] | None = None,
    debug: bool = False,
    cwd: str | os.PathLike[str] | None = None,
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
) -> str:
    """Run Gemini CLI headless and return text output."""
    result = run_gemini_cli(
        prompt=prompt,
        stdin_text=stdin_text,
        output_format="text",
        model=model,
        resume=resume,
        approval_mode=approval_mode,
        sandbox=sandbox,
        include_directories=include_directories,
        allowed_mcp_server_names=allowed_mcp_server_names,
        extensions=extensions,
        debug=debug,
        cwd=cwd,
        timeout_seconds=timeout_seconds,
        check=True,
    )
    return result.stdout


def stream_gemini(
    prompt: str | None = None,
    *,
    stdin_text: str | None = None,
    model: str | None = None,
    resume: str | int | None = None,
    approval_mode: str | None = None,
    sandbox: bool = False,
    include_directories: Sequence[str] | None = None,
    allowed_mcp_server_names: Sequence[str] | None = None,
    extensions: Sequence[str] | None = None,
    debug: bool = False,
    cwd: str | os.PathLike[str] | None = None,
) -> Iterator[dict]:
    """Yield parsed JSONL events from Gemini CLI streaming mode."""
    command, args = _build_command(
        prompt=prompt,
        stdin_text=stdin_text,
        output_format="stream-json",
        model=model,
        approval_mode=approval_mode,
        sandbox=sandbox,
        include_directories=include_directories,
        allowed_mcp_server_names=allowed_mcp_server_names,
        extensions=extensions,
        resume=resume,
        debug=debug,
    )

    try:
        process = subprocess.Popen(
            args,
            stdin=subprocess.PIPE if stdin_text is not None else None,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            cwd=str(cwd) if cwd else None,
            env=_command_env(command),
        )
    except FileNotFoundError as exc:
        raise GeminiCliError(f"Could not execute Gemini CLI: {exc}") from exc

    assert process.stdout is not None
    assert process.stderr is not None

    if stdin_text is not None and process.stdin is not None:
        process.stdin.write(stdin_text)
        process.stdin.close()

    for line in process.stdout:
        payload = line.strip()
        if not payload:
            continue
        try:
            yield json.loads(payload)
        except json.JSONDecodeError:
            continue

    stderr = process.stderr.read().strip()
    exit_code = process.wait()
    if exit_code != 0:
        raise GeminiCliError(stderr or "Gemini CLI streaming failed.", exit_code=exit_code)


def get_cli_version() -> dict:
    """Return the installed Gemini CLI version."""
    command = resolve_gemini_cli_command()
    try:
        result = subprocess.run(
            [*command.as_list(), "--version"],
            capture_output=True,
            text=True,
            timeout=30,
            encoding="utf-8",
            env=_command_env(command),
        )
    except FileNotFoundError as exc:
        raise GeminiCliError(f"Could not execute Gemini CLI: {exc}") from exc

    if result.returncode != 0:
        message = result.stderr.strip() or result.stdout.strip() or "Unable to determine Gemini CLI version."
        raise GeminiCliError(message, exit_code=result.returncode)

    return {
        "version": result.stdout.strip(),
        "command": command.label(),
    }


def parse_session_listing(output_text: str) -> dict:
    """Parse the text output from `gemini --list-sessions`."""
    count_hint = None
    items = []

    for raw_line in output_text.splitlines():
        header_match = SESSION_HEADER_RE.search(raw_line)
        if header_match:
            count_hint = int(header_match.group("count"))
            continue

        item_match = SESSION_ITEM_RE.match(raw_line)
        if not item_match:
            continue

        label = item_match.group("label").strip()
        when = None
        title = label
        if label.endswith(")") and " (" in label:
            title, when = label.rsplit(" (", 1)
            title = title.strip()
            when = when[:-1].strip()

        items.append(
            {
                "index": int(item_match.group("index")),
                "id": item_match.group("id").strip(),
                "label": label,
                "title": title,
                "when": when,
            }
        )

    return {
        "countHint": count_hint,
        "count": len(items),
        "items": items,
        "raw": output_text,
    }


def list_sessions(
    *,
    cwd: str | os.PathLike[str] | None = None,
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
) -> dict:
    """List available sessions for the current project."""
    command = resolve_gemini_cli_command()
    args = [*command.as_list(), "--list-sessions"]
    try:
        result = subprocess.run(
            args,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            encoding="utf-8",
            cwd=str(cwd) if cwd else None,
            env=_command_env(command),
        )
    except FileNotFoundError as exc:
        raise GeminiCliError(f"Could not execute Gemini CLI: {exc}") from exc

    if result.returncode != 0:
        message = result.stderr.strip() or result.stdout.strip() or "Unable to list Gemini sessions."
        raise GeminiCliError(message, exit_code=result.returncode)

    parsed = parse_session_listing(result.stdout)
    parsed["command"] = " ".join(shlex.quote(part) for part in args)
    return parsed


def delete_session(
    session_ref: str | int,
    *,
    cwd: str | os.PathLike[str] | None = None,
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
) -> dict:
    """Delete a Gemini CLI session by index or ID."""
    command = resolve_gemini_cli_command()
    args = [*command.as_list(), "--delete-session", str(session_ref)]
    try:
        result = subprocess.run(
            args,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            encoding="utf-8",
            cwd=str(cwd) if cwd else None,
            env=_command_env(command),
        )
    except FileNotFoundError as exc:
        raise GeminiCliError(f"Could not execute Gemini CLI: {exc}") from exc

    if result.returncode != 0:
        message = result.stderr.strip() or result.stdout.strip() or "Unable to delete Gemini session."
        raise GeminiCliError(message, exit_code=result.returncode)

    return {
        "deleted": str(session_ref),
        "stdout": result.stdout,
        "stderr": result.stderr,
        "command": " ".join(shlex.quote(part) for part in args),
    }


class GeminiCliApiClient:
    """Client for the local Gemini CLI HTTP wrapper server."""

    def __init__(
        self,
        base_url: str = DEFAULT_BASE_URL,
        timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout_seconds = timeout_seconds

    def _request_json(
        self,
        method: str,
        path: str,
        payload: dict | None = None,
    ) -> dict:
        data = None
        headers = {}
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"

        req = request.Request(
            f"{self.base_url}{path}",
            data=data,
            method=method,
            headers=headers,
        )

        try:
            with request.urlopen(req, timeout=self.timeout_seconds) as response:
                return json.loads(response.read().decode("utf-8"))
        except error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            raise GeminiCliError(
                f"HTTP {exc.code} from local Gemini API: {body}"
            ) from exc
        except error.URLError as exc:
            raise GeminiCliError(
                f"Could not reach local Gemini API at {self.base_url}: {exc.reason}"
            ) from exc

    def _stream_request(self, path: str, payload: dict) -> Iterator[dict]:
        req = request.Request(
            f"{self.base_url}{path}",
            data=json.dumps(payload).encode("utf-8"),
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        try:
            with request.urlopen(req, timeout=self.timeout_seconds) as response:
                for raw_line in response:
                    line = raw_line.decode("utf-8").strip()
                    if not line:
                        continue
                    yield json.loads(line)
        except error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            raise GeminiCliError(
                f"HTTP {exc.code} from local Gemini API: {body}"
            ) from exc
        except error.URLError as exc:
            raise GeminiCliError(
                f"Could not reach local Gemini API at {self.base_url}: {exc.reason}"
            ) from exc

    def health(self) -> dict:
        return self._request_json("GET", "/health")

    def auth_status(self) -> dict:
        return self._request_json("GET", "/auth/status")

    def version(self) -> dict:
        return self._request_json("GET", "/version")

    def models(self) -> dict:
        return self._request_json("GET", "/models")

    def features(self) -> dict:
        return self._request_json("GET", "/features")

    def sessions(self) -> dict:
        return self._request_json("GET", "/sessions")

    def delete_session(self, session_ref: str | int) -> dict:
        return self._request_json("DELETE", f"/sessions/{session_ref}")

    def run(self, **payload) -> dict:
        return self._request_json("POST", "/v1/run", payload)

    def generate(self, prompt: str | None = None, **options) -> dict:
        payload = dict(options)
        if prompt is not None:
            payload["prompt"] = prompt
        return self._request_json("POST", "/v1/generate", payload)

    def text(self, prompt: str | None = None, **options) -> dict:
        payload = dict(options)
        if prompt is not None:
            payload["prompt"] = prompt
        return self._request_json("POST", "/v1/text", payload)

    def stream(self, prompt: str | None = None, **options) -> Iterator[dict]:
        payload = dict(options)
        if prompt is not None:
            payload["prompt"] = prompt
        return self._stream_request("/v1/stream", payload)


def _print_json(payload: dict) -> None:
    print(json.dumps(payload, indent=2))


def _read_stdin_source(args: argparse.Namespace) -> str | None:
    if getattr(args, "stdin_file", None):
        return Path(args.stdin_file).read_text(encoding="utf-8")
    return getattr(args, "stdin_text", None)


def _build_server_options(args: argparse.Namespace) -> dict:
    payload = {
        "stdinText": _read_stdin_source(args),
        "model": getattr(args, "model", None),
        "resume": getattr(args, "resume", None),
        "approvalMode": getattr(args, "approval_mode", None),
        "sandbox": getattr(args, "sandbox", False),
        "includeDirectories": getattr(args, "include_directories", None) or None,
        "allowedMcpServerNames": getattr(args, "allowed_mcp_server_names", None) or None,
        "extensions": getattr(args, "extensions", None) or None,
        "debug": getattr(args, "debug", False),
        "cwd": getattr(args, "cwd", None),
        "timeoutMs": getattr(args, "timeout", DEFAULT_TIMEOUT_SECONDS) * 1000,
    }
    return {key: value for key, value in payload.items() if value is not None}


def _build_direct_options(args: argparse.Namespace) -> dict:
    payload = {
        "stdin_text": _read_stdin_source(args),
        "model": getattr(args, "model", None),
        "resume": getattr(args, "resume", None),
        "approval_mode": getattr(args, "approval_mode", None),
        "sandbox": getattr(args, "sandbox", False),
        "include_directories": getattr(args, "include_directories", None) or None,
        "allowed_mcp_server_names": getattr(args, "allowed_mcp_server_names", None) or None,
        "extensions": getattr(args, "extensions", None) or None,
        "debug": getattr(args, "debug", False),
        "cwd": getattr(args, "cwd", None),
        "timeout_seconds": getattr(args, "timeout", DEFAULT_TIMEOUT_SECONDS),
    }
    return payload


def _make_api_client(args: argparse.Namespace) -> GeminiCliApiClient:
    return GeminiCliApiClient(
        base_url=getattr(args, "base_url", DEFAULT_BASE_URL),
        timeout_seconds=getattr(args, "timeout", DEFAULT_TIMEOUT_SECONDS),
    )


def _add_request_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("prompt", nargs="?", help="Prompt text.")
    parser.add_argument("--stdin-text", help="Text to pass to Gemini via stdin.")
    parser.add_argument("--stdin-file", help="Read stdin content from a file.")
    parser.add_argument("--model", help="Model name or alias such as auto, pro, flash.")
    parser.add_argument("--resume", help="Resume session by id, index, or latest.")
    parser.add_argument(
        "--approval-mode",
        choices=("default", "auto_edit", "yolo"),
        help="Tool approval mode.",
    )
    parser.add_argument("--sandbox", action="store_true", help="Enable Gemini CLI sandbox mode.")
    parser.add_argument(
        "--include-directory",
        dest="include_directories",
        action="append",
        default=[],
        help="Add a workspace directory. Repeat for multiple paths.",
    )
    parser.add_argument(
        "--allowed-mcp-server-name",
        dest="allowed_mcp_server_names",
        action="append",
        default=[],
        help="Allow an MCP server name. Repeat for multiple names.",
    )
    parser.add_argument(
        "--extension",
        dest="extensions",
        action="append",
        default=[],
        help="Enable a specific extension. Repeat for multiple names.",
    )
    parser.add_argument("--debug", action="store_true", help="Enable Gemini CLI debug mode.")
    parser.add_argument("--cwd", help="Working directory for Gemini CLI.")
    parser.add_argument(
        "--timeout",
        type=int,
        default=DEFAULT_TIMEOUT_SECONDS,
        help=f"Timeout in seconds. Default: {DEFAULT_TIMEOUT_SECONDS}.",
    )
    parser.add_argument(
        "--server",
        action="store_true",
        help="Send the request to the local HTTP API instead of calling Gemini CLI directly.",
    )
    parser.add_argument(
        "--base-url",
        default=DEFAULT_BASE_URL,
        help=f"Local API base URL when --server is used. Default: {DEFAULT_BASE_URL}.",
    )


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python gemini_client.py",
        description="Gemini CLI local API and direct wrapper.",
        epilog=(
            "Examples:\n"
            "  python gemini_client.py serve\n"
            "  python gemini_client.py health\n"
            "  python gemini_client.py generate \"Write a long answer\"\n"
            "  python gemini_client.py generate --server \"Write a long answer\"\n"
            "  curl.exe http://127.0.0.1:3322/\n"
        ),
        formatter_class=argparse.RawTextHelpFormatter,
    )
    subparsers = parser.add_subparsers(dest="command")

    serve_parser = subparsers.add_parser("serve", help="Start the local HTTP API server.")
    serve_parser.add_argument("--host", default=os.environ.get("HOST", "127.0.0.1"))
    serve_parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", "3322")))

    health_parser = subparsers.add_parser("health", help="Show local API health.")
    health_parser.add_argument("--base-url", default=DEFAULT_BASE_URL)
    health_parser.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT_SECONDS)

    for name, help_text in [
        ("info", "Show local wrapper status."),
        ("auth-status", "Show cached auth status."),
        ("version", "Show Gemini CLI version."),
        ("models", "Show documented model aliases."),
        ("features", "Show supported local API features."),
        ("sessions", "List Gemini sessions."),
    ]:
        cmd = subparsers.add_parser(name, help=help_text)
        cmd.add_argument("--server", action="store_true")
        cmd.add_argument("--base-url", default=DEFAULT_BASE_URL)
        cmd.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT_SECONDS)

    delete_session_parser = subparsers.add_parser(
        "delete-session", help="Delete a Gemini session by index or id."
    )
    delete_session_parser.add_argument("session_ref")
    delete_session_parser.add_argument("--server", action="store_true")
    delete_session_parser.add_argument("--base-url", default=DEFAULT_BASE_URL)
    delete_session_parser.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT_SECONDS)

    generate_parser = subparsers.add_parser("generate", help="Run a JSON headless request.")
    _add_request_options(generate_parser)

    text_parser = subparsers.add_parser("text", help="Run a text headless request.")
    _add_request_options(text_parser)
    text_parser.add_argument("--json", action="store_true", help="Print wrapper JSON instead of plain text.")

    stream_parser = subparsers.add_parser("stream", help="Stream NDJSON events.")
    _add_request_options(stream_parser)

    run_parser = subparsers.add_parser(
        "run", help="Generic headless run with explicit output format."
    )
    _add_request_options(run_parser)
    run_parser.add_argument(
        "--output-format",
        choices=("json", "text"),
        default="json",
        help="Output format for generic run.",
    )

    return parser


def main_cli(argv: Sequence[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    if not args.command:
        parser.print_help()
        return 0

    try:
        if args.command == "serve":
            from gemini_cli_api_server import main as server_main

            server_argv = ["--host", args.host, "--port", str(args.port)]
            return server_main(server_argv)

        if args.command == "health":
            _print_json(_make_api_client(args).health())
            return 0

        if args.command == "info":
            if args.server:
                _print_json(_make_api_client(args).health())
            else:
                _print_json(
                    {
                        "auth": get_auth_status(),
                        "version": get_cli_version()["version"],
                        "resolved_command": resolve_gemini_cli_command().label(),
                        "features": get_supported_api_features()["routes"],
                    }
                )
            return 0

        if args.command == "auth-status":
            _print_json(_make_api_client(args).auth_status() if args.server else get_auth_status())
            return 0

        if args.command == "version":
            _print_json(_make_api_client(args).version() if args.server else get_cli_version())
            return 0

        if args.command == "models":
            _print_json(_make_api_client(args).models() if args.server else get_model_catalog())
            return 0

        if args.command == "features":
            _print_json(_make_api_client(args).features() if args.server else get_supported_api_features())
            return 0

        if args.command == "sessions":
            _print_json(_make_api_client(args).sessions() if args.server else list_sessions())
            return 0

        if args.command == "delete-session":
            if args.server:
                _print_json(_make_api_client(args).delete_session(args.session_ref))
            else:
                _print_json(delete_session(args.session_ref))
            return 0

        if args.command == "generate":
            if args.server:
                payload = _build_server_options(args)
                _print_json(_make_api_client(args).generate(args.prompt, **payload))
            else:
                _print_json(ask_gemini(args.prompt, **_build_direct_options(args)))
            return 0

        if args.command == "text":
            if args.server:
                payload = _build_server_options(args)
                result = _make_api_client(args).text(args.prompt, **payload)
                if args.json:
                    _print_json(result)
                else:
                    print(result["text"])
            else:
                text = ask_gemini_text(args.prompt, **_build_direct_options(args))
                if args.json:
                    _print_json({"ok": True, "text": text})
                else:
                    print(text)
            return 0

        if args.command == "stream":
            if args.server:
                payload = _build_server_options(args)
                iterator = _make_api_client(args).stream(args.prompt, **payload)
            else:
                iterator = stream_gemini(args.prompt, **_build_direct_options(args))
            for event in iterator:
                print(json.dumps(event))
            return 0

        if args.command == "run":
            if args.server:
                payload = _build_server_options(args)
                payload["outputFormat"] = args.output_format
                _print_json(_make_api_client(args).run(prompt=args.prompt, **payload))
            else:
                result = run_gemini_cli(
                    prompt=args.prompt,
                    output_format=args.output_format,
                    **_build_direct_options(args),
                )
                response = result.to_dict()
                if args.output_format == "json":
                    response["data"] = result.parse_json()
                _print_json(response)
            return 0

        parser.print_help()
        return 1
    except GeminiCliError as exc:
        print(str(exc), file=sys.stderr)
        return exc.exit_code or 1
    except FileNotFoundError as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    try:
        raise SystemExit(main_cli())
    except KeyboardInterrupt:
        raise SystemExit(130)
