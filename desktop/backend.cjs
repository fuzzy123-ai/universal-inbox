"use strict";

const { spawn } = require("node:child_process");
const fs = require("node:fs/promises");
const os = require("node:os");
const path = require("node:path");
const { setTimeout: delay } = require("node:timers/promises");

const DESCRIPTOR_LIMIT = 512;

function backendCommand({ project, resources, packaged, platform = process.platform }) {
  if (packaged) {
    return { file: path.join(resources, "backend", "universal-inbox-backend.exe"), args: [], cwd: resources };
  }
  const python = platform === "win32" ? ["Scripts", "python.exe"] : ["bin", "python"];
  return {
    file: path.join(project, ".venv", ...python),
    args: ["-I", "-m", "universal_inbox"],
    cwd: project,
  };
}

function parseDescriptor(payload) {
  const descriptor = JSON.parse(payload);
  if (
    !descriptor || typeof descriptor.url !== "string" || typeof descriptor.token !== "string"
    || !/^http:\/\/127\.0\.0\.1:[1-9][0-9]{0,4}\/$/.test(descriptor.url)
    || !/^[A-Za-z0-9_-]{43}$/.test(descriptor.token)
  ) {
    throw new Error("INVALID_BACKEND_DESCRIPTOR");
  }
  const endpoint = new URL(descriptor.url);
  if (endpoint.href !== descriptor.url) throw new Error("INVALID_BACKEND_DESCRIPTOR");
  return { origin: endpoint.origin, url: endpoint.href + "#token=" + descriptor.token };
}

async function attachBackend(input, signal) {
  const { addAbortSignal } = require("node:stream");
  const bounded = AbortSignal.any([signal, AbortSignal.timeout(15_000)]);
  addAbortSignal(bounded, input);
  let size = 0;
  const chunks = [];
  for await (const chunk of input) {
    const bytes = Buffer.from(chunk);
    size += bytes.length;
    if (size > DESCRIPTOR_LIMIT) throw new Error("INVALID_BACKEND_DESCRIPTOR");
    chunks.push(bytes);
  }
  const descriptor = parseDescriptor(Buffer.concat(chunks).toString("utf8").replace(/^\uFEFF/, ""));
  return { ...descriptor, stop: async () => {}, closed: new Promise(() => {}) };
}

async function readDescriptor(filename) {
  let handle;
  try {
    handle = await fs.open(filename, "r");
  } catch (error) {
    if (error.code === "ENOENT" || error.code === "EBUSY") return null;
    throw new Error("BACKEND_DESCRIPTOR_UNAVAILABLE");
  }
  try {
    const bytes = Buffer.alloc(DESCRIPTOR_LIMIT + 1);
    const { bytesRead } = await handle.read(bytes, 0, bytes.length, 0);
    if (bytesRead > DESCRIPTOR_LIMIT) throw new Error("INVALID_BACKEND_DESCRIPTOR");
    try {
      return parseDescriptor(bytes.toString("utf8", 0, bytesRead));
    } catch {
      throw new Error("INVALID_BACKEND_DESCRIPTOR");
    }
  } finally {
    await handle.close();
  }
}

async function closeWithin(closed, milliseconds) {
  let timer;
  const elapsed = new Promise(resolve => {
    timer = setTimeout(() => resolve(false), milliseconds);
  });
  try {
    return await Promise.race([closed.then(() => true), elapsed]);
  } finally {
    clearTimeout(timer);
  }
}

async function removeDescriptor(filename) {
  try {
    await fs.unlink(filename);
  } catch (error) {
    if (error.code !== "ENOENT") throw new Error("BACKEND_DESCRIPTOR_CLEANUP_FAILED");
  }
}

function forceStop(child) {
  if (process.platform !== "win32") {
    return child.kill("SIGKILL");
  }
  // The Windows venv launcher can have a separate Python child holding the
  // data lock. Terminate only the tree rooted at this launcher's owned PID.
  const systemRoot = process.env.SystemRoot || "C:\\Windows";
  return new Promise(resolve => {
    const killer = spawn(path.join(systemRoot, "System32", "taskkill.exe"), [
      "/PID", String(child.pid), "/T", "/F",
    ], { shell: false, windowsHide: true, stdio: "ignore", timeout: 2000, killSignal: "SIGKILL" });
    killer.once("error", () => resolve(false));
    killer.once("close", code => resolve(code === 0));
  });
}

async function startBackend(options) {
  const { signal, timeoutMs = 15_000, graceMs = 7_000, dataDirectory } = options;
  const command = options.command ?? backendCommand(options);
  const directory = await fs.mkdtemp(path.join(os.tmpdir(), "universal-inbox-"));
  const descriptor = path.join(directory, "launch.json");
  const args = [...command.args, "--no-browser", "--launch-file", descriptor, "--parent-pipe"];
  if (dataDirectory) args.push("--data-dir", dataDirectory);

  let child;
  let closed;
  let stopped;
  let exited = false;
  let spawnFailed = false;

  function stop() {
    stopped ??= (async () => {
      try {
        if (child && !exited) {
          child.stdin.end();
          if (!await closeWithin(closed, graceMs)) {
            const killed = exited || await forceStop(child);
            if (!await closeWithin(closed, 2_000) || !killed) throw new Error("BACKEND_STOP_TIMEOUT");
          }
        }
      } finally {
        await removeDescriptor(descriptor);
        await removeDescriptor(descriptor + ".part");
        await fs.rmdir(directory);
      }
    })();
    return stopped;
  }

  try {
    if (signal?.aborted) throw new Error("BACKEND_START_CANCELLED");
    child = spawn(command.file, args, {
      cwd: command.cwd, windowsHide: true, stdio: ["pipe", "ignore", "ignore"], shell: false,
    });
    child.stdin.on("error", () => {});
    child.once("error", () => { spawnFailed = true; });
    closed = new Promise(resolve => {
      child.once("close", () => {
        exited = true;
        resolve();
      });
    });
    const deadline = performance.now() + timeoutMs;
    while (performance.now() < deadline) {
      if (signal?.aborted) throw new Error("BACKEND_START_CANCELLED");
      if (exited || spawnFailed) throw new Error("BACKEND_START_FAILED");
      const endpoint = await readDescriptor(descriptor);
      if (endpoint) {
        await removeDescriptor(descriptor);
        if (exited || spawnFailed) throw new Error("BACKEND_START_FAILED");
        if (signal?.aborted) throw new Error("BACKEND_START_CANCELLED");
        return { ...endpoint, pid: child.pid, closed, stop };
      }
      await delay(30);
    }
    throw new Error("BACKEND_START_TIMEOUT");
  } catch (error) {
    try {
      await stop();
    } catch {
      throw new Error("BACKEND_CLEANUP_FAILED");
    }
    const fixed = new Set([
      "BACKEND_START_CANCELLED", "BACKEND_START_FAILED", "BACKEND_START_TIMEOUT", "INVALID_BACKEND_DESCRIPTOR",
    ]);
    throw new Error(fixed.has(error.message) ? error.message : "BACKEND_START_FAILED");
  }
}

module.exports = { attachBackend, backendCommand, parseDescriptor, startBackend };
