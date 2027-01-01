/**
 * Helpers for atomic exclusive document creation (`createOnly: true`) so existing
 * files—including non-UTF-8 files and concurrent creation races—are never overwritten.
 */

export function buildExclusiveCreateArgs({ path, content, scope = "project" } = {}) {
  const args = {
    path,
    content,
    createDirs: true,
    createOnly: true,
  };
  if (scope === "all") {
    args.scope = "all";
  }
  return args;
}

function defaultParseToolJson(res) {
  if (res.structuredContent && typeof res.structuredContent === "object") {
    return res.structuredContent;
  }
  const text = res.content?.[0]?.text;
  if (typeof text !== "string" || !text.trim()) return {};
  try {
    const parsed = JSON.parse(text);
    return parsed && typeof parsed === "object" ? parsed : {};
  } catch {
    return {};
  }
}

export function parseCreateResult(res, parseJson) {
  if (!res) {
    return { status: "error", message: "创建失败" };
  }
  if (res.isError) {
    return { status: "error", message: res.content?.[0]?.text || "创建失败" };
  }
  const data = typeof parseJson === "function" ? parseJson(res, {}) : defaultParseToolJson(res);
  if (data.exists || (data.conflict && !data.saved)) {
    return { status: "exists", data };
  }
  if (data.saved === true) {
    return { status: "created", data };
  }
  return { status: "error", message: "创建失败", data };
}

export async function executeExclusiveCreate(
  callSave,
  { path, content, scope = "project", parseJson } = {},
) {
  const res = await callSave(buildExclusiveCreateArgs({ path, content, scope }));
  return parseCreateResult(res, parseJson);
}
