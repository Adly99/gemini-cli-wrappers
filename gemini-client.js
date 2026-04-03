"use strict";

const fs = require("fs");
const os = require("os");
const path = require("path");
const { spawn, spawnSync } = require("child_process");

const DEFAULT_TIMEOUT_MS = 300_000;
const DEFAULT_BASE_URL = "http://127.0.0.1:3322";
const LOCAL_NPM_CACHE = path.join(__dirname, ".npm-cache");
let resolvedCommandCache = null;

class GeminiCliError extends Error {
  constructor(message, { exitCode = null } = {}) {
    super(message);
    this.name = "GeminiCliError";
    this.exitCode = exitCode;
  }
}

function splitEnvArgs(value) {
  if (!value) {
    return [];
  }

  const matches = value.match(/"[^"]*"|'[^']*'|[^\s]+/g) || [];
  return matches.map((token) => token.replace(/^['"]|['"]$/g, ""));
}

function getAuthStatus() {
  const authFile = getAuthFilePath();
  const status = {
    exists: fs.existsSync(authFile),
    path: authFile,
    expired: null,
    expiresAt: null,
    tokenType: null,
    scopeCount: 0,
    hasRefreshToken: false,
  };

  if (!status.exists) {
    return status;
  }

  try {
    const payload = JSON.parse(fs.readFileSync(authFile, "utf8"));
    if (typeof payload.expiry_date === "number") {
      status.expiresAt = new Date(payload.expiry_date).toISOString();
      status.expired = payload.expiry_date <= Date.now();
    }

    if (typeof payload.scope === "string") {
      status.scopeCount = payload.scope.split(/\s+/).filter(Boolean).length;
    } else if (Array.isArray(payload.scope)) {
      status.scopeCount = payload.scope.length;
    }

    status.tokenType = payload.token_type || null;
    status.hasRefreshToken = Boolean(payload.refresh_token);
    return status;
  } catch (error) {
    return {
      ...status,
      error: `Could not read auth cache: ${error.message}`,
    };
  }
}

function getAuthFilePath() {
  const cliHome = process.env.GEMINI_CLI_HOME;
  if (cliHome) {
    return path.join(cliHome, ".gemini", "oauth_creds.json");
  }
  return path.join(os.homedir(), ".gemini", "oauth_creds.json");
}

function commandCandidates() {
  const cliBin = process.env.GEMINI_CLI_BIN;
  const cliArgs = splitEnvArgs(process.env.GEMINI_CLI_ARGS);
  if (cliBin) {
    return [[cliBin, ...cliArgs]];
  }

  if (process.platform === "win32") {
    return [
      ["gemini.cmd"],
      ["gemini.exe"],
      ["gemini"],
      ["npx.cmd", "--yes", "@google/gemini-cli"],
      ["npx", "--yes", "@google/gemini-cli"],
    ];
  }

  return [
    ["gemini"],
    ["npx", "--yes", "@google/gemini-cli"],
  ];
}

function commandToLabel(command) {
  return command.map((part) => /\s/.test(part) ? `"${part}"` : part).join(" ");
}

function normalizeCommand(command) {
  const ext = path.extname(command[0]).toLowerCase();
  if (process.platform === "win32" && (ext === ".cmd" || ext === ".bat")) {
    return {
      file: "cmd.exe",
      args: ["/d", "/s", "/c", commandToLabel(command)],
    };
  }

  return {
    file: command[0],
    args: command.slice(1),
  };
}

function probeCommand(command) {
  try {
    const versionCommand = [...command, "--version"];
    const normalized = normalizeCommand(versionCommand);
    const result = spawnSync(normalized.file, normalized.args, {
      encoding: "utf8",
      timeout: 30_000,
      windowsHide: true,
      env: commandEnv(command),
    });
    return result.status === 0;
  } catch {
    return false;
  }
}

function commandEnv(command) {
  const env = { ...process.env };
  const stem = path.parse(command[0]).name.toLowerCase();
  if (stem === "npx") {
    env.NPM_CONFIG_CACHE = LOCAL_NPM_CACHE;
    env.npm_config_cache = LOCAL_NPM_CACHE;
  }
  return env;
}

function resolveGeminiCliCommand() {
  if (resolvedCommandCache) {
    return resolvedCommandCache;
  }

  for (const candidate of commandCandidates()) {
    if (probeCommand(candidate)) {
      resolvedCommandCache = candidate;
      return candidate;
    }
  }

  throw new GeminiCliError(
    "Gemini CLI was not found. Install it globally or set GEMINI_CLI_BIN. " +
      "The wrapper also supports npx when Node can run @google/gemini-cli."
  );
}

function buildCliArgs(prompt, {
  outputFormat,
  model = null,
  approvalMode = null,
  sandbox = false,
  includeDirectories = null,
} = {}) {
  if (typeof prompt !== "string" || prompt.trim() === "") {
    throw new GeminiCliError("prompt must be a non-empty string");
  }

  const command = resolveGeminiCliCommand();
  const args = [...command, "--prompt", prompt, "--output-format", outputFormat];

  if (model) {
    args.push("--model", model);
  }
  if (approvalMode) {
    args.push("--approval-mode", approvalMode);
  }
  if (sandbox) {
    args.push("--sandbox");
  }
  if (Array.isArray(includeDirectories) && includeDirectories.length > 0) {
    args.push("--include-directories", includeDirectories.join(","));
  }

  return args;
}

async function askGemini(prompt, {
  model = null,
  approvalMode = null,
  sandbox = false,
  includeDirectories = null,
  cwd = undefined,
  timeoutMs = DEFAULT_TIMEOUT_MS,
} = {}) {
  const args = buildCliArgs(prompt, {
    outputFormat: "json",
    model,
    approvalMode,
    sandbox,
    includeDirectories,
  });

  return new Promise((resolve, reject) => {
    const normalized = normalizeCommand(args);
    const child = spawn(normalized.file, normalized.args, {
      cwd,
      stdio: ["ignore", "pipe", "pipe"],
      windowsHide: true,
      env: commandEnv(args),
    });

    let stdout = "";
    let stderr = "";
    const timer = setTimeout(() => {
      child.kill();
      reject(
        new GeminiCliError(`Gemini CLI timed out after ${timeoutMs} ms`)
      );
    }, timeoutMs);

    child.stdout.setEncoding("utf8");
    child.stderr.setEncoding("utf8");
    child.stdout.on("data", (chunk) => {
      stdout += chunk;
    });
    child.stderr.on("data", (chunk) => {
      stderr += chunk;
    });
    child.on("error", (error) => {
      clearTimeout(timer);
      reject(new GeminiCliError(`Could not execute Gemini CLI: ${error.message}`));
    });
    child.on("close", (code) => {
      clearTimeout(timer);
      if (code !== 0) {
        reject(
          new GeminiCliError(stderr.trim() || "Gemini CLI returned an error.", {
            exitCode: code,
          })
        );
        return;
      }

      try {
        resolve(JSON.parse(stdout));
      } catch {
        reject(
          new GeminiCliError(
            "Gemini CLI did not return valid JSON. " +
              "Make sure --output-format json is supported by your installed version."
          )
        );
      }
    });
  });
}

async function* streamGemini(prompt, {
  model = null,
  approvalMode = null,
  sandbox = false,
  includeDirectories = null,
  cwd = undefined,
} = {}) {
  const args = buildCliArgs(prompt, {
    outputFormat: "stream-json",
    model,
    approvalMode,
    sandbox,
    includeDirectories,
  });

  const normalized = normalizeCommand(args);
  const child = spawn(normalized.file, normalized.args, {
    cwd,
    stdio: ["ignore", "pipe", "pipe"],
    windowsHide: true,
    env: commandEnv(args),
  });

  let stderr = "";
  child.stderr.setEncoding("utf8");
  child.stderr.on("data", (chunk) => {
    stderr += chunk;
  });

  let buffer = "";
  for await (const chunk of child.stdout) {
    buffer += chunk.toString("utf8");
    const lines = buffer.split(/\r?\n/);
    buffer = lines.pop();

    for (const line of lines) {
      const trimmed = line.trim();
      if (!trimmed) {
        continue;
      }

      try {
        yield JSON.parse(trimmed);
      } catch {
        continue;
      }
    }
  }

  if (buffer.trim()) {
    try {
      yield JSON.parse(buffer.trim());
    } catch {
      // Ignore trailing partial output.
    }
  }

  const exitCode = await new Promise((resolve, reject) => {
    child.on("error", reject);
    child.on("close", resolve);
  });

  if (exitCode !== 0) {
    throw new GeminiCliError(stderr.trim() || "Gemini CLI streaming failed.", {
      exitCode,
    });
  }
}

class GeminiCliApiClient {
  constructor({ baseUrl = DEFAULT_BASE_URL } = {}) {
    this.baseUrl = baseUrl.replace(/\/$/, "");
  }

  async request(method, pathname, payload = undefined) {
    const response = await fetch(`${this.baseUrl}${pathname}`, {
      method,
      headers: payload ? { "Content-Type": "application/json" } : undefined,
      body: payload ? JSON.stringify(payload) : undefined,
    });

    const text = await response.text();
    if (!response.ok) {
      throw new GeminiCliError(
        `HTTP ${response.status} from local Gemini API: ${text}`
      );
    }

    return text ? JSON.parse(text) : {};
  }

  health() {
    return this.request("GET", "/health");
  }

  authStatus() {
    return this.request("GET", "/auth/status");
  }

  version() {
    return this.request("GET", "/version");
  }

  models() {
    return this.request("GET", "/models");
  }

  features() {
    return this.request("GET", "/features");
  }

  sessions() {
    return this.request("GET", "/sessions");
  }

  deleteSession(sessionRef) {
    return this.request("DELETE", `/sessions/${encodeURIComponent(sessionRef)}`);
  }

  run(options = {}) {
    return this.request("POST", "/v1/run", options);
  }

  generate(prompt, options = {}) {
    const payload = { ...options };
    if (prompt !== undefined && prompt !== null) {
      payload.prompt = prompt;
    }
    return this.request("POST", "/v1/generate", payload);
  }

  text(prompt, options = {}) {
    const payload = { ...options };
    if (prompt !== undefined && prompt !== null) {
      payload.prompt = prompt;
    }
    return this.request("POST", "/v1/text", payload);
  }

  async *stream(prompt, options = {}) {
    const response = await fetch(`${this.baseUrl}/v1/stream`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ prompt, ...options }),
    });

    if (!response.ok) {
      throw new GeminiCliError(
        `HTTP ${response.status} from local Gemini API: ${await response.text()}`
      );
    }

    const decoder = new TextDecoder();
    let buffer = "";
    for await (const chunk of response.body) {
      buffer += decoder.decode(chunk, { stream: true });
      const lines = buffer.split(/\r?\n/);
      buffer = lines.pop();

      for (const line of lines) {
        const trimmed = line.trim();
        if (!trimmed) {
          continue;
        }
        yield JSON.parse(trimmed);
      }
    }

    if (buffer.trim()) {
      yield JSON.parse(buffer.trim());
    }
  }
}

if (require.main === module) {
  let resolvedCommand = "unavailable";
  try {
    resolvedCommand = commandToLabel(resolveGeminiCliCommand());
  } catch (error) {
    resolvedCommand = `unavailable (${error.message})`;
  }

  console.log(
    JSON.stringify(
      {
        auth: getAuthStatus(),
        resolvedCommand,
        nextStep:
          "Start the local server with `python gemini_cli_api_server.py` or use the HTTP client against that server.",
      },
      null,
      2
    )
  );
}

module.exports = {
  DEFAULT_BASE_URL,
  DEFAULT_TIMEOUT_MS,
  getAuthFilePath,
  GeminiCliApiClient,
  GeminiCliError,
  askGemini,
  commandToLabel,
  getAuthStatus,
  resolveGeminiCliCommand,
  streamGemini,
};
