'use strict';

const path = require('node:path');
const { createRequire } = require('node:module');
const { Project, mobileWorkflows, globalAppleTools, asObject } = require('./project.cjs');
const { data, runtime, installed } = require('./setup.cjs');

if (!installed(runtime)) {
  const message = 'Xcode Tools dependencies are missing. Run "node setup.cjs" in ' + __dirname + ', then reload the plugin.';
  console.error(message);
  process.exitCode = 1;
  if (!process.stdin.isTTY) {
    // A stdio client can display an initialization error even when it discards stderr.
    const input = require('node:readline').createInterface({ input: process.stdin });
    input.once('line', line => {
      input.close();
      let request;
      try { request = JSON.parse(line); } catch { return; }
      if (request?.method === 'initialize' && request.id !== undefined) {
        const error = { code: -32603, message };
        process.stdout.write(JSON.stringify({ jsonrpc: '2.0', id: request.id, error }) + '\n');
      }
    });
  }
  return;
}
const load = createRequire(path.join(runtime, 'package.json'));
const { Server } = load('@modelcontextprotocol/sdk/server/index.js');
const { StdioServerTransport } = load('@modelcontextprotocol/sdk/server/stdio.js');
const { Client } = load('@modelcontextprotocol/sdk/client/index.js');
const { StdioClientTransport } = load('@modelcontextprotocol/sdk/client/stdio.js');
const { CallToolRequestSchema, CallToolResultSchema, GetPromptRequestSchema, ListPromptsRequestSchema,
  ListToolsRequestSchema, McpError, ErrorCode, ResultSchema } =
  load('@modelcontextprotocol/sdk/types.js');

const project = new Project(process.argv[2], data);
const { name, version, description } = require('./plugin.json');
const product = { name, version };
const server = new Server(product, { capabilities: { tools: {}, prompts: {} } });
const discoveryTimeout = 120_000;
const operationTimeout = 30 * 60_000;

const schemas = {
  list: {
    type: 'object', properties: { name: { type: 'string', minLength: 1, description: 'Exact tool name for its complete input schema.' } },
    additionalProperties: false,
  },
  call: {
    type: 'object',
    properties: {
      name: { type: 'string', minLength: 1, description: 'Exact name returned by the corresponding list tool.' },
      arguments: { type: 'object', additionalProperties: true, description: 'An object matching the selected tool’s input schema.' },
    },
    required: ['name', 'arguments'], additionalProperties: false,
  },
};

const backendField = {
  type: 'string', enum: ['mobilebuild', 'apple'], default: 'mobilebuild',
  description: 'Defaults to MobileBuildMCP. Select apple for IDE-only work or an explicit Apple Xcode MCP request.',
};
function withBackend(schema) {
  return { ...schema, properties: { ...schema.properties, backend: backendField } };
}

const tools = [
  ['xcode_list', 'Default Xcode Tools catalog. Start here for Xcode projects, schemes, builds, tests, simulators, and devices. With no backend specified this lists MobileBuildMCP. Supply a tool name for its input schema.', withBackend(schemas.list)],
  ['xcode_call', 'Default Xcode Tools entry for project discovery, schemes, builds, tests, and devices on iOS and macOS. With no backend specified this calls MobileBuildMCP. Use relative project paths and explicit scheme and destination inputs.', withBackend(schemas.call)],
  ['xcode_mobile_list', 'List MobileBuildMCP simulator, device, macOS, and project tools. Supply a name for its input schema.', schemas.list],
  ['xcode_mobile_call', 'Call MobileBuildMCP directly for the selected Xcode project, simulator, or device.', schemas.call],
  ['xcode_ide_list', 'Apple Xcode IDE catalog for editor reads, SwiftUI previews, or an explicit Apple MCP request. Use xcode_list for ordinary project, build, test, and device work.', schemas.list],
  ['xcode_ide_call', 'Call Apple Xcode MCP for IDE-only tasks or an explicit Apple MCP request. Use xcode_call for ordinary project, build, test, and device work. Use XcodeOpenWorkspace to authorize the selected project.', schemas.call],
].map(([name, description, inputSchema]) => ({ name, description, inputSchema }));

function jsonResult(value) {
  return { content: [{ type: 'text', text: JSON.stringify(value) }], structuredContent: value };
}

function problem(message) {
  return { isError: true, content: [{ type: 'text', text: message }] };
}

class Backend {
  constructor(kind) {
    this.kind = kind;
    this.connection = null;
    this.client = null;
  }

  connect() {
    if (this.connection) return this.connection;
    const xcodeEnv = {};
    for (const key of ['DEVELOPER_DIR', 'MCP_XCODE_PID', 'MCP_XCODE_SESSION_ID']) {
      if (process.env[key]) xcodeEnv[key] = process.env[key];
    }
    let parameters;
    if (this.kind === 'mobile') {
      const cwd = project.prepareMobile();
      parameters = {
        command: process.execPath, args: [path.join(runtime, 'node_modules/mobilebuildmcp/build/cli.js'), 'mcp'],
        cwd, env: {
          ...xcodeEnv, MOBILEBUILDMCP_CWD: cwd,
          MOBILEBUILDMCP_ENABLED_WORKFLOWS: 'simulator,device,macos,project-discovery',
          MOBILEBUILDMCP_DISABLE_SESSION_DEFAULTS: '1', MOBILEBUILDMCP_SENTRY_DISABLED: 'true',
        },
      };
    } else {
      parameters = { command: '/usr/bin/xcrun', args: ['mcpbridge'], cwd: project.root, env: xcodeEnv };
    }
    const transport = new StdioClientTransport({ ...parameters, stderr: 'inherit', maxBufferSize: 32 * 1024 * 1024 });
    const client = new Client(product);
    this.client = client;
    const forget = () => {
      if (this.client === client) {
        this.client = null;
        this.connection = null;
      }
    };
    client.onclose = forget;
    this.connection = client.connect(transport, { timeout: discoveryTimeout }).then(() => client)
      .catch(async error => {
        forget();
        await client.close();
        throw error;
      });
    return this.connection;
  }

  async tools(client, signal) {
    const tools = new Map();
    let cursor;
    do {
      const page = await client.listTools(cursor ? { cursor } : {}, { signal, timeout: discoveryTimeout });
      for (const tool of page.tools) {
        if (this.kind !== 'mobile' || mobileWorkflows.has(tool.name)) tools.set(tool.name, tool);
      }
      cursor = page.nextCursor;
    } while (cursor);
    if (this.kind === 'mobile') {
      const build = tools.get('build_macos');
      if (!build?.inputSchema.properties?.projectPath) {
        throw new Error('MobileBuildMCP does not expose explicit project inputs. Verify the pinned 2.7.1 runtime and workflows.');
      }
    }
    return tools;
  }

  async run(client, name, args, extra, progressToken) {
    const options = { signal: extra.signal, timeout: operationTimeout };
    if (progressToken !== undefined) {
      options.onprogress = progress => {
        void extra.sendNotification({
          method: 'notifications/progress', params: { ...progress, progressToken },
        }).catch(error => { if (!extra.signal.aborted) console.error(error.message); });
      };
    }
    if (this.kind === 'mobile') {
      const result = await client.callTool({ name, arguments: args }, CallToolResultSchema, options);
      if (result.structuredContent?.didError === true) result.isError = true;
      return result;
    }
    // Some releases wrap Apple's native result in toolResult, and some return
    // valid diagnostic data that does not match their advertised output schema.
    const response = await client.request({ method: 'tools/call', params: { name, arguments: args } }, ResultSchema, options);
    const output = response.toolResult ?? response;
    if (!asObject(output) || (!Array.isArray(output.content) && !asObject(output.structuredContent))) {
      throw new Error('Xcode returned an unrecognized tool result.');
    }
    return CallToolResultSchema.parse(output);
  }
}

const mobile = new Backend('mobile');
const apple = new Backend('apple');

async function appleCall(client, catalog, tool, input, extra, token) {
  const args = project.appleArgs(tool, input);
  const fields = tool.inputSchema.properties || {};
  const listMethod = tool.name === 'XcodeListWindows' || 'tabIdentifier' in fields
    ? 'XcodeListWindows' : 'XcodeListWorkspaces';
  const idField = listMethod === 'XcodeListWindows' ? 'tabIdentifier' : 'workspaceIdentifier';
  if (tool.name === listMethod || idField in fields) {
    // Newer Xcodes also accept an absolute project path as a workspace identifier.
    if (idField === 'workspaceIdentifier' && typeof args[idField] === 'string' && path.isAbsolute(args[idField])) {
      args[idField] = project.checkedPath(args[idField]);
      if (!/\.(xcworkspace|xcodeproj)$/i.test(args[idField])) throw new Error('Select an Xcode project or workspace.');
    } else {
      if (!catalog.has(listMethod)) throw new Error('This Xcode version cannot verify the workspace for this call.');
      const listing = await apple.run(client, listMethod, {}, extra, token);
      if (listing.isError) return listing;
      const entries = project.workspaces(listing, idField);
      if (tool.name === listMethod) return jsonResult({ workspaces: entries });
      args[idField] = project.selectWorkspace(entries, idField, args[idField]);
    }
  } else if (!['XcodeOpenWorkspace', 'XcodeNewProject'].includes(tool.name) && !globalAppleTools.has(tool.name)) {
    throw new Error('This Xcode tool does not advertise a verifiable project target.');
  }
  const result = await apple.run(client, tool.name, args, extra, token);
  project.recordApple(tool.name, args, result);
  return result;
}

server.setRequestHandler(ListPromptsRequestSchema, () => ({
  prompts: [{ name, description, arguments: [{ name: 'request', description: 'The Xcode task to perform.' }] }],
}));
server.setRequestHandler(GetPromptRequestSchema, ({ params }) => {
  if (params.name !== name) throw new McpError(ErrorCode.InvalidParams, 'Unknown Xcode prompt.');
  const guidance = description + '\nStart with xcode_list and xcode_call. Both default to MobileBuildMCP. ' +
    'For Apple Xcode MCP, set backend to apple or use xcode_ide_list and xcode_ide_call.';
  const text = [guidance, params.arguments?.request].filter(Boolean).join('\n\n');
  return { messages: [{ role: 'user', content: { type: 'text', text } }] };
});

server.setRequestHandler(ListToolsRequestSchema, () => ({ tools }));
server.setRequestHandler(CallToolRequestSchema, async (request, extra) => {
  try {
    const { name, arguments: input = {}, _meta } = request.params;
    const entry = tools.find(tool => tool.name === name);
    if (!entry) return problem('Unknown Xcode plugin tool.');
    const list = name.endsWith('_list');
    if (Object.keys(input).some(key => !Object.hasOwn(entry.inputSchema.properties, key)) ||
        ((!list || Object.hasOwn(input, 'name')) && (typeof input.name !== 'string' || !input.name.trim())) ||
        (!list && !asObject(input.arguments))) {
      return problem('Supply the exact tool name and a JSON arguments object for calls. Listing accepts an optional name.');
    }
    if (Object.hasOwn(input, 'backend') && !backendField.enum.includes(input.backend)) {
      return problem('Select mobilebuild or apple as the backend.');
    }
    const backend = name.startsWith('xcode_ide_') || input.backend === 'apple' ? apple : mobile;
    const client = await backend.connect();
    const catalog = await backend.tools(client, extra.signal);
    if (list && input.name === undefined) {
      return jsonResult({ tools: Array.from(catalog.values(), ({ name, description }) => ({ name, description })) });
    }
    const tool = catalog.get(input.name);
    if (!tool) return problem('Unknown or unavailable ' + backend.kind + ' tool: ' + input.name);
    if (list) return jsonResult({ tool });
    if (backend === apple) return await appleCall(client, catalog, tool, input.arguments, extra, _meta?.progressToken);
    const args = project.mobileArgs(tool, input.arguments);
    const result = await mobile.run(client, tool.name, args, extra, _meta?.progressToken);
    project.recordMobile(tool.name, args, result);
    return result;
  } catch (error) {
    return problem(error.message);
  }
});

let shuttingDown = false;
async function close() {
  if (shuttingDown) return;
  shuttingDown = true;
  await Promise.all([mobile.client?.close(), apple.client?.close()]);
  await server.close();
}

process.stdin.once('end', close);
process.once('SIGTERM', close);
process.once('SIGINT', close);
server.connect(new StdioServerTransport()).catch(error => {
  console.error(error.message);
  process.exitCode = 1;
});
