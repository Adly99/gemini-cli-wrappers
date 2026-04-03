"use strict";

const http = require("http");
const { URL } = require("url");

const {
  GeminiCliError,
  askGemini,
  commandToLabel,
  getAuthStatus,
  resolveGeminiCliCommand,
  streamGemini,
} = require("./gemini-client");

const HOST = process.env.HOST || "127.0.0.1";
const PORT = Number(process.env.PORT || 3322);

class UserInputError extends Error {
  constructor(message) {
    super(message);
    this.name = "UserInputError";
  }
}

function writeJson(response, statusCode, payload) {
  response.writeHead(statusCode, {
    "Content-Type": "application/json; charset=utf-8",
  });
  response.end(JSON.stringify(payload, null, 2));
}

async function readJsonBody(request) {
  const chunks = [];
  for await (const chunk of request) {
    chunks.push(chunk);
  }

  if (chunks.length === 0) {
    return {};
  }

  try {
    return JSON.parse(Buffer.concat(chunks).toString("utf8"));
  } catch {
    throw new UserInputError("Request body must be valid JSON.");
  }
}

function normalizePayload(payload) {
  if (!payload || typeof payload !== "object" || Array.isArray(payload)) {
    throw new UserInputError("Request body must be a JSON object.");
  }

  if (typeof payload.prompt !== "string" || payload.prompt.trim() === "") {
    throw new UserInputError("`prompt` is required and must be a non-empty string.");
  }

  const timeoutMs =
    typeof payload.timeoutMs === "number" && payload.timeoutMs > 0
      ? payload.timeoutMs
      : undefined;

  return {
    prompt: payload.prompt,
    model: typeof payload.model === "string" ? payload.model : null,
    approvalMode:
      typeof payload.approvalMode === "string" ? payload.approvalMode : null,
    sandbox: payload.sandbox === true,
    includeDirectories: Array.isArray(payload.includeDirectories)
      ? payload.includeDirectories.map(String)
      : null,
    cwd: typeof payload.cwd === "string" ? payload.cwd : undefined,
    timeoutMs,
  };
}

function getHealthPayload() {
  let cliAvailable = false;
  let command = null;
  let commandError = null;

  try {
    const resolved = resolveGeminiCliCommand();
    cliAvailable = true;
    command = commandToLabel(resolved);
  } catch (error) {
    commandError = error.message;
  }

  return {
    ok: true,
    cliAvailable,
    command,
    commandError,
    auth: getAuthStatus(),
  };
}

async function handleGenerate(request, response) {
  const payload = normalizePayload(await readJsonBody(request));
  const command = commandToLabel(resolveGeminiCliCommand());
  const result = await askGemini(payload.prompt, {
    model: payload.model,
    approvalMode: payload.approvalMode,
    sandbox: payload.sandbox,
    includeDirectories: payload.includeDirectories,
    cwd: payload.cwd,
    timeoutMs: payload.timeoutMs,
  });

  writeJson(response, 200, {
    ...result,
    meta: {
      transport: "gemini-cli-headless",
      command,
    },
  });
}

async function handleStream(request, response) {
  const payload = normalizePayload(await readJsonBody(request));
  const command = commandToLabel(resolveGeminiCliCommand());

  response.writeHead(200, {
    "Content-Type": "application/x-ndjson; charset=utf-8",
    "Cache-Control": "no-store",
    "X-Gemini-Transport": "gemini-cli-headless",
    "X-Gemini-Command": command,
  });

  try {
    for await (const event of streamGemini(payload.prompt, {
      model: payload.model,
      approvalMode: payload.approvalMode,
      sandbox: payload.sandbox,
      includeDirectories: payload.includeDirectories,
      cwd: payload.cwd,
    })) {
      response.write(`${JSON.stringify(event)}\n`);
    }
  } catch (error) {
    response.write(
      `${JSON.stringify({
        type: "error",
        message: error.message,
        exitCode: error.exitCode || null,
      })}\n`
    );
  } finally {
    response.end();
  }
}

const server = http.createServer(async (request, response) => {
  try {
    const url = new URL(request.url, `http://${request.headers.host || HOST}`);

    if (request.method === "GET" && url.pathname === "/health") {
      writeJson(response, 200, getHealthPayload());
      return;
    }

    if (request.method === "GET" && url.pathname === "/auth/status") {
      writeJson(response, 200, getAuthStatus());
      return;
    }

    if (request.method === "POST" && url.pathname === "/v1/generate") {
      await handleGenerate(request, response);
      return;
    }

    if (request.method === "POST" && url.pathname === "/v1/stream") {
      await handleStream(request, response);
      return;
    }

    writeJson(response, 404, {
      error: "Not found",
      routes: [
        "GET /health",
        "GET /auth/status",
        "POST /v1/generate",
        "POST /v1/stream",
      ],
    });
  } catch (error) {
    if (error instanceof UserInputError) {
      writeJson(response, 400, { error: error.message });
      return;
    }

    if (error instanceof GeminiCliError) {
      writeJson(response, 500, {
        error: error.message,
        exitCode: error.exitCode || null,
      });
      return;
    }

    writeJson(response, 500, {
      error: error instanceof Error ? error.message : String(error),
    });
  }
});

if (require.main === module) {
  server.listen(PORT, HOST, () => {
    const health = getHealthPayload();
    console.log(
      JSON.stringify(
        {
          listening: `http://${HOST}:${PORT}`,
          ...health,
        },
        null,
        2
      )
    );
  });
}

module.exports = { server };
