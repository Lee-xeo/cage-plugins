import { createInterface } from "node:readline";
import { request as httpRequest } from "node:http";

const port = process.env.MCPTHE_SPIRE_PORT ?? "8080";
if (!/^\d{1,5}$/.test(port) || Number(port) < 1 || Number(port) > 65535) {
  process.stderr.write("MCPTheSpire port must be an integer from 1 to 65535.\n");
  process.exit(1);
}
const endpoint = `http://127.0.0.1:${port}/mcp`;
const gameProtocolVersion = "2024-11-05";
const clientProtocolVersion = "2025-03-26";
const supportedClientVersions = new Set([gameProtocolVersion, clientProtocolVersion]);
let sessionId;
let gameVersion = gameProtocolVersion;

function post(message, headers) {
  return new Promise((resolve, reject) => {
    const body = JSON.stringify(message);
    const request = httpRequest(endpoint, {
      method: "POST",
      headers: { ...headers, "Content-Length": Buffer.byteLength(body) },
      agent: false,
      signal: AbortSignal.timeout(15000),
    }, async (response) => {
      try {
        if (response.statusCode < 200 || response.statusCode >= 300) {
          response.resume();
          throw new Error(`MCPTheSpire returned HTTP ${response.statusCode}`);
        }
        response.setEncoding("utf8");
        let reply = "";
        for await (const chunk of response) reply += chunk;
        resolve({ body: reply, sessionId: response.headers["mcp-session-id"] });
      } catch (error) {
        reject(error);
      }
    });
    request.on("error", reject);
    request.end(body);
  });
}

async function forward(request) {
  const headers = {
    Accept: "application/json, text/event-stream",
    "Content-Type": "application/json",
    "MCP-Protocol-Version": gameVersion,
  };
  if (sessionId) headers["Mcp-Session-Id"] = sessionId;

  // The Workshop build handles POST requests and uses the older MCP handshake.
  const initialize = request.method === "initialize";
  const message = initialize
    ? { ...request, params: { ...request.params, protocolVersion: gameProtocolVersion } }
    : request;
  const response = await post(message, headers);
  if (!Object.hasOwn(request, "id")) return;
  const reply = JSON.parse(response.body);
  if (initialize && reply.result) {
    if (reply.result.serverInfo?.name !== "MCPTheSpire") {
      throw new Error(`The service on Windows port ${port} did not identify itself as MCPTheSpire.`);
    }
    sessionId = response.sessionId;
    gameVersion = reply.result.protocolVersion;
    const requestedVersion = request.params?.protocolVersion;
    reply.result.protocolVersion = supportedClientVersions.has(requestedVersion)
      ? requestedVersion
      : clientProtocolVersion;
  }
  process.stdout.write(`${JSON.stringify(reply)}\n`);
}

for await (const line of createInterface({ input: process.stdin, crlfDelay: Infinity })) {
  if (!line.trim()) continue;
  let request;
  try {
    request = JSON.parse(line);
    await forward(request);
  } catch (error) {
    let message = error.cause?.code
      ? `${error.message} (${error.cause.code})`
      : error.message;
    if (error.code === "ECONNREFUSED") {
      message = `Cannot connect to ${endpoint}. Start Slay the Spire with MCPTheSpire, check the configured port, then reload the plugin.`;
    }
    if (request && !Object.hasOwn(request, "id")) {
      process.stderr.write(`MCPTheSpire: ${message}\n`);
      continue;
    }
    process.stdout.write(`${JSON.stringify({
      jsonrpc: "2.0",
      id: request?.id ?? null,
      error: {
        code: request ? -32603 : -32700,
        message: request ? `MCPTheSpire: ${message}` : "Invalid JSON",
      },
    })}\n`);
  }
}
