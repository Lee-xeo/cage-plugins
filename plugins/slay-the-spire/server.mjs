import { createInterface } from "node:readline";
import { request as httpRequest } from "node:http";

const port = process.env.MCPTHE_SPIRE_PORT?.trim() || "8080";
if (!/^[1-9]\d{0,4}$/.test(port) || Number(port) > 65535) {
  process.stderr.write("MCPTheSpire port must be an integer from 1 to 65535 without leading zeros.\n");
  process.exit(1);
}
const endpoint = `http://127.0.0.1:${port}/mcp`;
const gameProtocolVersion = "2024-11-05";
const clientProtocolVersion = "2025-03-26";
const supportedClientVersions = new Set([gameProtocolVersion, clientProtocolVersion]);
const maxResponseBytes = 8 * 1024 * 1024;
const timeoutMs = 15_000;
let verified = false;
let sessionId;
let gameVersion = gameProtocolVersion;

function post(message, headers) {
  return new Promise((resolve, reject) => {
    const body = JSON.stringify(message);
    const signal = AbortSignal.timeout(timeoutMs);
    const fail = (error) => reject(signal.aborted
      ? new Error(`MCPTheSpire did not respond within ${timeoutMs / 1000} seconds.`)
      : error);
    const request = httpRequest(endpoint, {
      method: "POST",
      headers: { ...headers, "Content-Length": Buffer.byteLength(body) },
      agent: false,
      signal,
    }, async (response) => {
      try {
        if (response.statusCode < 200 || response.statusCode >= 300) {
          response.destroy();
          throw new Error(`MCPTheSpire returned HTTP ${response.statusCode}`);
        }
        const chunks = [];
        let bytes = 0;
        for await (const chunk of response) {
          bytes += chunk.length;
          if (bytes > maxResponseBytes) {
            throw new Error("MCPTheSpire response exceeds the 8 MiB limit.");
          }
          chunks.push(chunk);
        }
        resolve({ body: Buffer.concat(chunks, bytes).toString("utf8"), sessionId: response.headers["mcp-session-id"] });
      } catch (error) {
        fail(error);
      }
    });
    request.on("error", fail);
    request.end(body);
  });
}

function isObject(value) {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function isRequestId(value) {
  return typeof value === "string" || Number.isInteger(value);
}

function rpcError(id, code, message) {
  return { jsonrpc: "2.0", id, error: { code, message } };
}

async function forward(request) {
  const initialize = request.method === "initialize";
  if (initialize) {
    verified = false;
    sessionId = undefined;
    gameVersion = gameProtocolVersion;
  } else if (!verified) {
    throw new Error("Initialize and verify the MCPTheSpire connection before sending tool requests.");
  }

  const headers = {
    Accept: "application/json, text/event-stream",
    "Content-Type": "application/json",
    "MCP-Protocol-Version": gameVersion,
  };
  if (sessionId) headers["Mcp-Session-Id"] = sessionId;

  // The Workshop build handles POST requests and uses the older MCP handshake.
  const message = initialize
    ? { ...request, params: { ...request.params, protocolVersion: gameProtocolVersion } }
    : request;
  const response = await post(message, headers);
  if (!Object.hasOwn(request, "id")) return;
  const reply = JSON.parse(response.body);

  if (!isObject(reply) || reply.jsonrpc !== "2.0" || reply.id !== request.id) {
    throw new Error("MCPTheSpire returned an invalid JSON-RPC response.");
  }
  if (initialize) {
    if (Object.hasOwn(reply, "error") || !isObject(reply.result) ||
        reply.result.serverInfo?.name !== "MCPTheSpire") {
      throw new Error(`The service on Windows port ${port} did not identify itself as MCPTheSpire.`);
    }
    sessionId = response.sessionId;
    const version = reply.result.protocolVersion;
    if (typeof version === "string" && /^[!-~]+$/.test(version)) gameVersion = version;
    const requestedVersion = request.params?.protocolVersion;
    reply.result.protocolVersion = supportedClientVersions.has(requestedVersion)
      ? requestedVersion
      : clientProtocolVersion;
    verified = true;
  }
  return reply;
}

async function handleRequest(request) {
  const validId = isRequestId(request?.id);
  if (!isObject(request) || request.jsonrpc !== "2.0" ||
      typeof request.method !== "string" || !request.method ||
      (Object.hasOwn(request, "id") && !validId) ||
      (Object.hasOwn(request, "params") && !isObject(request.params)) ||
      (request.method === "initialize" && !validId)) {
    return rpcError(validId ? request.id : null, -32600, "Invalid JSON-RPC request");
  }
  try {
    return await forward(request);
  } catch (error) {
    const message = error.code === "ECONNREFUSED"
      ? `Cannot connect to ${endpoint}. Start Slay the Spire with MCPTheSpire, check the configured port, then reload the plugin.`
      : error.message;
    if (!validId) {
      process.stderr.write(`MCPTheSpire: ${message}\n`);
      return;
    }
    return rpcError(request.id, -32603, `MCPTheSpire: ${message}`);
  }
}

async function handleLine(line) {
  let message;
  try {
    message = JSON.parse(line);
  } catch {
    return rpcError(null, -32700, "Invalid JSON");
  }
  if (!Array.isArray(message)) return handleRequest(message);
  if (!message.length) return rpcError(null, -32600, "Invalid JSON-RPC request");

  const replies = [];
  for (const request of message) {
    const reply = await handleRequest(request);
    if (reply !== undefined) replies.push(reply);
  }
  if (replies.length) return replies;
}

for await (const line of createInterface({ input: process.stdin, crlfDelay: Infinity })) {
  if (!line.trim()) continue;
  const reply = await handleLine(line);
  if (reply !== undefined) process.stdout.write(`${JSON.stringify(reply)}\n`);
}
