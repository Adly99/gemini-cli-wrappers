"""Local HTTP API wrapper around Gemini CLI headless mode."""

from __future__ import annotations

import argparse
import json
import os
import sys
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlparse

from gemini_client import (
    GeminiCliError,
    ask_gemini,
    ask_gemini_text,
    get_auth_status,
    get_cli_version,
    get_model_catalog,
    get_supported_api_features,
    list_sessions,
    resolve_gemini_cli_command,
    run_gemini_cli,
    stream_gemini,
    delete_session,
)


HOST = os.environ.get("HOST", "127.0.0.1")
PORT = int(os.environ.get("PORT", "3322"))


class UserInputError(ValueError):
    """Raised when the incoming HTTP payload is invalid."""


def get_health_payload() -> dict:
    command = None
    cli_available = False
    command_error = None
    version = None

    try:
        command = resolve_gemini_cli_command().label()
        cli_available = True
        try:
            version = get_cli_version()["version"]
        except GeminiCliError:
            version = None
    except GeminiCliError as exc:
        command_error = str(exc)

    return {
        "ok": True,
        "cliAvailable": cli_available,
        "command": command,
        "commandError": command_error,
        "version": version,
        "auth": get_auth_status(),
    }


def get_root_payload() -> dict:
    return {
        "name": "gemini-cli-local-api",
        "listening": f"http://{HOST}:{PORT}",
        "health": "/health",
        "features": get_supported_api_features(),
    }


class GeminiApiHandler(BaseHTTPRequestHandler):
    server_version = "GeminiCliLocalApi/2.0"

    def log_message(self, format: str, *args) -> None:  # noqa: A003
        return

    def _write_bytes(
        self,
        status: int,
        body: bytes,
        *,
        content_type: str = "application/json; charset=utf-8",
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if extra_headers:
            for key, value in extra_headers.items():
                self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _write_json(self, status: int, payload: dict) -> None:
        self._write_bytes(status, json.dumps(payload, indent=2).encode("utf-8"))

    def _read_json_body(self) -> dict:
        length = int(self.headers.get("Content-Length", "0"))
        if length == 0:
            return {}

        raw = self.rfile.read(length)
        try:
            return json.loads(raw.decode("utf-8"))
        except json.JSONDecodeError as exc:
            raise UserInputError("Request body must be valid JSON.") from exc

    def _normalize_payload(self, payload: dict, *, require_prompt: bool) -> dict:
        if not isinstance(payload, dict):
            raise UserInputError("Request body must be a JSON object.")

        prompt = payload.get("prompt")
        stdin_text = payload.get("stdinText")
        if prompt is not None and (not isinstance(prompt, str) or not prompt.strip()):
            raise UserInputError("`prompt` must be a non-empty string when provided.")
        if stdin_text is not None and not isinstance(stdin_text, str):
            raise UserInputError("`stdinText` must be a string when provided.")
        if require_prompt and not prompt and not stdin_text:
            raise UserInputError("Provide at least one of `prompt` or `stdinText`.")

        timeout_ms = payload.get("timeoutMs")
        if timeout_ms is not None and (
            not isinstance(timeout_ms, (int, float)) or timeout_ms <= 0
        ):
            raise UserInputError("`timeoutMs` must be a positive number when provided.")

        def _normalize_str_list(field: str) -> list[str] | None:
            value = payload.get(field)
            if value is None:
                return None
            if not isinstance(value, list):
                raise UserInputError(f"`{field}` must be an array when provided.")
            return [str(item) for item in value]

        output_format = payload.get("outputFormat")
        if output_format is not None and not isinstance(output_format, str):
            raise UserInputError("`outputFormat` must be a string when provided.")

        resume = payload.get("resume")
        if resume is not None and not isinstance(resume, (str, int)):
            raise UserInputError("`resume` must be a string or integer when provided.")

        return {
            "prompt": prompt,
            "stdin_text": stdin_text,
            "output_format": output_format,
            "model": payload.get("model") if isinstance(payload.get("model"), str) else None,
            "resume": resume,
            "approval_mode": payload.get("approvalMode")
            if isinstance(payload.get("approvalMode"), str)
            else None,
            "sandbox": payload.get("sandbox") is True,
            "include_directories": _normalize_str_list("includeDirectories"),
            "allowed_mcp_server_names": _normalize_str_list("allowedMcpServerNames"),
            "extensions": _normalize_str_list("extensions"),
            "debug": payload.get("debug") is True,
            "cwd": payload.get("cwd") if isinstance(payload.get("cwd"), str) else None,
            "timeout_seconds": int(timeout_ms / 1000) if timeout_ms else 300,
        }

    def _meta_payload(self) -> dict:
        return {
            "transport": "gemini-cli-headless",
            "command": resolve_gemini_cli_command().label(),
        }

    def _run_payload(self, normalized: dict, *, output_format: str) -> dict:
        result = run_gemini_cli(
            prompt=normalized["prompt"],
            stdin_text=normalized["stdin_text"],
            output_format=output_format,
            model=normalized["model"],
            resume=normalized["resume"],
            approval_mode=normalized["approval_mode"],
            sandbox=normalized["sandbox"],
            include_directories=normalized["include_directories"],
            allowed_mcp_server_names=normalized["allowed_mcp_server_names"],
            extensions=normalized["extensions"],
            debug=normalized["debug"],
            cwd=normalized["cwd"],
            timeout_seconds=normalized["timeout_seconds"],
            check=True,
        )
        payload = {
            "ok": True,
            "outputFormat": output_format,
            "stdout": result.stdout,
            "stderr": result.stderr,
            "exitCode": result.exit_code,
            "meta": self._meta_payload(),
        }
        if output_format == "json":
            payload["data"] = result.parse_json()
        return payload

    def do_OPTIONS(self) -> None:  # noqa: N802
        self.send_response(HTTPStatus.NO_CONTENT)
        self.send_header("Allow", "GET, POST, DELETE, OPTIONS")
        self.end_headers()

    def do_GET(self) -> None:  # noqa: N802
        try:
            path = urlparse(self.path).path
            if path == "/":
                self._write_json(HTTPStatus.OK, get_root_payload())
                return
            if path == "/health":
                self._write_json(HTTPStatus.OK, get_health_payload())
                return
            if path == "/auth/status":
                self._write_json(HTTPStatus.OK, get_auth_status())
                return
            if path == "/version":
                self._write_json(HTTPStatus.OK, get_cli_version())
                return
            if path == "/models":
                self._write_json(HTTPStatus.OK, get_model_catalog())
                return
            if path == "/features":
                self._write_json(HTTPStatus.OK, get_supported_api_features())
                return
            if path == "/sessions":
                payload = list_sessions()
                payload["meta"] = self._meta_payload()
                self._write_json(HTTPStatus.OK, payload)
                return

            self._write_json(
                HTTPStatus.NOT_FOUND,
                {
                    "error": "Not found",
                    "routes": get_supported_api_features()["routes"],
                },
            )
        except GeminiCliError as exc:
            self._write_json(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                {"error": str(exc), "exitCode": exc.exit_code},
            )
        except Exception as exc:  # noqa: BLE001
            self._write_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})

    def do_DELETE(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if not path.startswith("/sessions/"):
            self._write_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
            return

        session_ref = unquote(path.split("/", 2)[2]).strip()
        if not session_ref:
            self._write_json(HTTPStatus.BAD_REQUEST, {"error": "Session reference is required."})
            return

        try:
            payload = delete_session(session_ref)
            payload["meta"] = self._meta_payload()
            self._write_json(HTTPStatus.OK, payload)
        except GeminiCliError as exc:
            self._write_json(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                {"error": str(exc), "exitCode": exc.exit_code},
            )

    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path

        try:
            if path == "/v1/run":
                normalized = self._normalize_payload(self._read_json_body(), require_prompt=True)
                output_format = normalized["output_format"] or "json"
                if output_format == "stream-json":
                    raise UserInputError("Use /v1/stream for stream-json output.")
                self._write_json(HTTPStatus.OK, self._run_payload(normalized, output_format=output_format))
                return

            if path == "/v1/generate":
                normalized = self._normalize_payload(self._read_json_body(), require_prompt=True)
                result = ask_gemini(
                    normalized["prompt"],
                    stdin_text=normalized["stdin_text"],
                    model=normalized["model"],
                    resume=normalized["resume"],
                    approval_mode=normalized["approval_mode"],
                    sandbox=normalized["sandbox"],
                    include_directories=normalized["include_directories"],
                    allowed_mcp_server_names=normalized["allowed_mcp_server_names"],
                    extensions=normalized["extensions"],
                    debug=normalized["debug"],
                    cwd=normalized["cwd"],
                    timeout_seconds=normalized["timeout_seconds"],
                )
                result["meta"] = self._meta_payload()
                self._write_json(HTTPStatus.OK, result)
                return

            if path == "/v1/text":
                normalized = self._normalize_payload(self._read_json_body(), require_prompt=True)
                text = ask_gemini_text(
                    normalized["prompt"],
                    stdin_text=normalized["stdin_text"],
                    model=normalized["model"],
                    resume=normalized["resume"],
                    approval_mode=normalized["approval_mode"],
                    sandbox=normalized["sandbox"],
                    include_directories=normalized["include_directories"],
                    allowed_mcp_server_names=normalized["allowed_mcp_server_names"],
                    extensions=normalized["extensions"],
                    debug=normalized["debug"],
                    cwd=normalized["cwd"],
                    timeout_seconds=normalized["timeout_seconds"],
                )
                self._write_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "outputFormat": "text",
                        "text": text,
                        "meta": self._meta_payload(),
                    },
                )
                return

            if path == "/v1/stream":
                normalized = self._normalize_payload(self._read_json_body(), require_prompt=True)
                self._handle_stream(normalized)
                return

            self._write_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
        except UserInputError as exc:
            self._write_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        except GeminiCliError as exc:
            self._write_json(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                {"error": str(exc), "exitCode": exc.exit_code},
            )
        except BrokenPipeError:
            return
        except Exception as exc:  # noqa: BLE001
            self._write_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})

    def _handle_stream(self, normalized: dict) -> None:
        headers = {
            "X-Gemini-Transport": "gemini-cli-headless",
            "X-Gemini-Command": self._meta_payload()["command"],
        }
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        for key, value in headers.items():
            self.send_header(key, value)
        self.end_headers()

        self.wfile.write(
            (
                json.dumps({"type": "meta", "meta": self._meta_payload()}) + "\n"
            ).encode("utf-8")
        )
        self.wfile.flush()

        try:
            for event in stream_gemini(
                normalized["prompt"],
                stdin_text=normalized["stdin_text"],
                model=normalized["model"],
                resume=normalized["resume"],
                approval_mode=normalized["approval_mode"],
                sandbox=normalized["sandbox"],
                include_directories=normalized["include_directories"],
                allowed_mcp_server_names=normalized["allowed_mcp_server_names"],
                extensions=normalized["extensions"],
                debug=normalized["debug"],
                cwd=normalized["cwd"],
            ):
                line = json.dumps(event).encode("utf-8") + b"\n"
                self.wfile.write(line)
                self.wfile.flush()
        except GeminiCliError as exc:
            line = json.dumps(
                {
                    "type": "error",
                    "message": str(exc),
                    "exitCode": exc.exit_code,
                }
            ).encode("utf-8") + b"\n"
            self.wfile.write(line)
            self.wfile.flush()


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python gemini_cli_api_server.py",
        description="Start the local Gemini CLI HTTP API server.",
    )
    parser.add_argument("--host", default=os.environ.get("HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", "3322")))
    return parser


def main(argv: list[str] | None = None) -> int:
    global HOST, PORT

    args = build_arg_parser().parse_args(argv)
    HOST = args.host
    PORT = args.port

    server = ThreadingHTTPServer((HOST, PORT), GeminiApiHandler)
    print(
        json.dumps(
            {
                "listening": f"http://{HOST}:{PORT}",
                **get_health_payload(),
                "features": get_supported_api_features()["routes"],
            },
            indent=2,
        )
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping server.")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
