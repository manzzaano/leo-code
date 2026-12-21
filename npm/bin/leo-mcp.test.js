"use strict";
const test = require("node:test");
const assert = require("node:assert");
const { buildCommand } = require("./leo-mcp.js");

const withUvx = (cmd) => (cmd === "uvx" ? "/opt/uv/uvx" : null);
const noTools = () => null;

test("uvx runs the pinned PyPI version and passes args through", () => {
  const plan = buildCommand({ env: {}, argv: ["doctor", "."], which: withUvx, version: "1.2.3" });
  assert.deepStrictEqual(plan, {
    mode: "uvx",
    cmd: "/opt/uv/uvx",
    args: ["--python", ">=3.11", "--from", "leo-mcp==1.2.3", "leo-mcp", "doctor", "."],
  });
});

test("LEO_SEMANTIC=1 adds the semantic extra", () => {
  const plan = buildCommand({ env: { LEO_SEMANTIC: "1" }, argv: [], which: withUvx, version: "1.2.3" });
  assert.strictEqual(plan.args[3], "leo-mcp[semantic]==1.2.3");
});

test("LEO_MCP_FROM overrides the source (unpublished wheel or git url)", () => {
  const plan = buildCommand({ env: { LEO_MCP_FROM: "./dist/leo_mcp.whl" }, argv: [], which: withUvx });
  assert.strictEqual(plan.args[3], "./dist/leo_mcp.whl");
});

test("without uvx it falls back to a private venv", () => {
  const plan = buildCommand({ env: {}, argv: ["index"], which: noTools, version: "1.2.3" });
  assert.deepStrictEqual(plan, { mode: "venv", from: "leo-mcp==1.2.3", argv: ["index"] });
});

test("which finds tools when Windows names the variable Path, not PATH", () => {
  const fs = require("node:fs");
  const os = require("node:os");
  const path = require("node:path");
  const { which } = require("./leo-mcp.js");
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "leo-which-"));
  const exe = path.join(dir, process.platform === "win32" ? "uvx.EXE" : "uvx");
  fs.writeFileSync(exe, "");
  // {...process.env} on Windows keeps the original casing: usually "Path".
  assert.strictEqual(which("uvx", { Path: dir, PATHEXT: ".EXE" }), exe);
});

test("venvs of other versions are marked, and deleted only a week after the mark", () => {
  const fs = require("node:fs");
  const os = require("node:os");
  const path = require("node:path");
  const { pruneVenvs } = require("./leo-mcp.js");
  const isWin = process.platform === "win32";
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "leo-npm-"));
  const venv = (v, complete = true) => {
    const bin = path.join(dir, `venv-${v}`, isWin ? "Scripts" : "bin");
    fs.mkdirSync(bin, { recursive: true });
    if (complete) fs.writeFileSync(path.join(bin, isWin ? "leo-mcp.exe" : "leo-mcp"), "");
  };
  const week = 7 * 24 * 3600 * 1000;
  const now = 1_000_000_000_000;
  venv("0.5.5"); venv("0.5.4"); venv("0.5.3"); venv("0.5.6", false);
  fs.mkdirSync(path.join(dir, "cache"));
  fs.writeFileSync(path.join(dir, "venv-0.5.3", ".leo-stale-since"), String(now - week - 1));
  pruneVenvs(dir, "venv-0.5.5", now);
  assert.deepStrictEqual(fs.readdirSync(dir).sort(), ["cache", "venv-0.5.4", "venv-0.5.5", "venv-0.5.6"]);
  assert.ok(fs.existsSync(path.join(dir, "venv-0.5.4", ".leo-stale-since")));   // marked, kept
  assert.ok(!fs.existsSync(path.join(dir, "venv-0.5.6", ".leo-stale-since")));  // half-built: untouched
  assert.ok(!fs.existsSync(path.join(dir, "venv-0.5.5", ".leo-stale-since")));
  fs.rmSync(dir, { recursive: true, force: true });
});
