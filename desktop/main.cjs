"use strict";

const path = require("node:path");
const { connect } = require("node:net");
const fs = require("node:fs/promises");
const { attachBackend, startBackend } = require("./backend.cjs");
const { installSourceRecycler } = require("./source-recycle.cjs");
const { createWatchdog, installWatchdog } = require("./watchdog.cjs");
const { createHash } = require("node:crypto");

function trustedRequest(target, origin) {
  try {
    const parsed = new URL(target);
    return parsed.origin === origin && !parsed.username && !parsed.password
      && (parsed.protocol === "http:" || parsed.protocol === "blob:");
  } catch {
    return false;
  }
}

function trustedNavigation(target, origin) {
  return target === origin + "/";
}

function providerLoginUrl(service, raw) {
  try {
    if (typeof raw !== "string" || raw.length > 2048 || /[^\x21-\x7e]|[\\?#]/.test(raw)
        || /%(?:0[0-9a-f]|1[0-9a-f]|7f|5c)/i.test(raw)) return null;
    const url = new URL(raw);
    if (url.username || url.password || url.search || url.hash || url.port === "0") return null;
    if (["nextcloud", "paperless"].includes(service) && url.protocol === "https:") return url.href;
    if (service === "paperless" && url.protocol === "http:" && url.hostname === "127.0.0.1"
        && /^http:\/\/127\.0\.0\.1(?::[0-9]+)?(?:\/|$)/.test(raw)) return url.href;
    return null;
  } catch { return null; }
}

async function openProviderLogin(session, origin, token, requested, openExternal) {
  const target = providerLoginUrl("nextcloud", requested) || providerLoginUrl("paperless", requested);
  if (!target) return;
  const response = await session.fetch(origin + "/api/connections", {
    headers: {Authorization: "Bearer " + token}, redirect: "error", cache: "no-store", signal: AbortSignal.timeout(5000),
  });
  if (!response.ok) return;
  const {connections} = await response.json();
  const allowed = ["nextcloud", "paperless"].some(service =>
    providerLoginUrl(service, connections?.[service]?.login_url) === target);
  if (allowed) await openExternal(target);
}

function restrictWindow(window, origin, openProvider) {
  const contents = window.webContents;
  const session = contents.session;
  contents.setWindowOpenHandler(details => {
    if (details?.disposition === "foreground-tab" || details?.disposition === "background-tab" || details?.disposition === "new-window") {
      openProvider?.(details.url);
    }
    return {action: "deny"};
  });
  contents.on("will-attach-webview", event => event.preventDefault());
  contents.on("will-redirect", event => event.preventDefault());
  contents.on("will-frame-navigate", event => {
    if (!event.isMainFrame || !trustedNavigation(event.url, origin)) event.preventDefault();
  });
  contents.on("will-navigate", event => {
    if (!trustedNavigation(event.url, origin)) event.preventDefault();
  });
  const trustedRead = details => details?.fileAccessType === "readable"
    && typeof details.filePath === "string" && path.isAbsolute(details.filePath)
    && !contents.isDestroyed() && trustedNavigation(contents.getURL(), origin);
  session.setPermissionCheckHandler((requester, permission, requestingOrigin, details) => {
    // Electron's File System Access checks have no render-frame requester.
    if (permission !== "fileSystem" || (requester !== contents && requester !== null) || !trustedRead(details)) return false;
    try { return new URL(requestingOrigin).origin === origin; } catch { return false; }
  });
  session.setPermissionRequestHandler((requester, permission, respond, details) => {
    respond(permission === "fileSystem" && requester === contents && trustedRead(details)
      && details.isMainFrame === true && trustedNavigation(details.requestingUrl, origin));
  });
  session.setDevicePermissionHandler(() => false);
  session.setDisplayMediaRequestHandler((_request, respond) => respond({}));
  session.webRequest.onBeforeRequest((details, respond) => {
    respond({ cancel: !trustedRequest(details.url, origin) });
  });
}

function windowOptions(enableSourceRecycle = false, enableWatchdog = false) {
  return {
    width: 1450,
    height: 960,
    minWidth: 580,
    minHeight: 530,
    show: false,
    title: "Universal Inbox",
    ...(process.platform === "win32" ? {icon: path.join(__dirname, "inbox.ico")} : {}),
    webPreferences: {
      partition: "universal-inbox",
      ...(enableSourceRecycle || enableWatchdog ? {
        preload: path.join(__dirname, "preload.cjs"),
        additionalArguments: [enableSourceRecycle ? "--inbox-source-recycle" : "--inbox-watchdog-only"],
      } : {}),
      sandbox: true,
      contextIsolation: true,
      nodeIntegration: false,
      webSecurity: true,
      webviewTag: false,
      devTools: false,
    },
  };
}

function dataDirectory(args) {
  const index = args.indexOf("--data-dir");
  if (index === -1) return undefined;
  const value = args[index + 1];
  if (!value || value.startsWith("--") || args.lastIndexOf("--data-dir") !== index) {
    throw new Error("INVALID_DATA_DIRECTORY");
  }
  return path.resolve(value);
}

function serverPipe(args) {
  const index = args.indexOf("--server-session-pipe");
  if (index === -1) return null;
  const value = args[index + 1];
  if (args.lastIndexOf("--server-session-pipe") !== index ||
      !/^universal-inbox-session-[a-f0-9]{32}$/.test(value || "")) throw new Error("INVALID_SESSION_PIPE");
  return "\\\\.\\pipe\\" + value;
}

async function syncRoots(args) {
  const roots = [];
  for (let index = 0; index < args.length; index++) {
    if (args[index] !== "--protect-sync-root") continue;
    const value = args[++index];
    if (!value || !path.isAbsolute(value) || roots.length >= 32) throw new Error("INVALID_SYNC_ROOT");
    const root = path.resolve(value);
    if (!(await fs.stat(root)).isDirectory()) throw new Error("INVALID_SYNC_ROOT");
    roots.push(root);
    const canonical = await fs.realpath(root);
    if (canonical !== root) roots.push(canonical);
  }
  return roots;
}

function runDesktop({ app, BrowserWindow, dialog, ipcMain, Menu, shell }, launchBackend = startBackend) {
  if (!app.requestSingleInstanceLock()) {
    app.quit();
    return;
  }

  const shutdown = new AbortController();
  let window;
  let starting;
  let closing = false;
  let failed = false;
  let startPhase = "Dienst";
  let closeSourceRecycler;
  let watchdog;

  function reportFailure() {
    if (closing || failed) return;
    failed = true;
    app.quit();
  }

  app.on("second-instance", () => {
    if (window && !window.isDestroyed()) {
      if (window.isMinimized()) window.restore();
      window.focus();
    }
  });
  app.on("window-all-closed", () => app.quit());
  app.on("before-quit", event => {
    event.preventDefault();
    if (closing) return;
    closing = true;
    shutdown.abort();
    closeSourceRecycler?.();
    void (async () => {
      try {
        const backend = await starting?.catch(error => {
          if (error.message === "BACKEND_CLEANUP_FAILED") throw error;
          return null;
        });
        await watchdog?.stop();
        await backend?.stop();
        if (failed) {
          dialog.showErrorBox("Universal Inbox", "Die Inbox konnte nicht gestartet werden. Schritt: " + startPhase + ".");
        }
      } catch {
        failed = true;
      } finally {
        app.exit(failed ? 1 : 0);
      }
    })();
  });

  void app.whenReady().then(async () => {
    if (closing) return;
    startPhase = "Startoptionen";
    const args = process.argv.slice(app.isPackaged ? 1 : 2);
    const directory = dataDirectory(args);
    const pipe = serverPipe(args);
    if (pipe && (directory || process.platform !== "win32")) throw new Error("INVALID_DESKTOP_MODE");
    const roots = await syncRoots(args);
    if (closing) return;
    startPhase = pipe ? "Serversitzung" : "Lokaler Dienst";
    starting = pipe ? attachBackend(connect(pipe), shutdown.signal) : launchBackend({
      project: path.resolve(__dirname, ".."),
      resources: process.resourcesPath,
      packaged: app.isPackaged,
      signal: shutdown.signal,
      dataDirectory: directory,
    });
    const backend = await starting;
    void backend.closed.then(() => reportFailure());
    if (closing) return;

    startPhase = "Fenster";
    const enableSourceRecycle = process.platform === "win32" && roots.length > 0;
    window = new BrowserWindow(windowOptions(enableSourceRecycle, process.platform === "win32"));
    const token = new URLSearchParams(new URL(backend.url).hash.slice(1)).get("token");
    restrictWindow(window, backend.origin, url => {
      void openProviderLogin(window.webContents.session, backend.origin, token, url,
        target => shell.openExternal(target)).catch(() => {});
    });
    if (enableSourceRecycle) {
      const localAppData = process.env.LOCALAPPDATA || path.join(app.getPath("home"), "AppData", "Local");
      closeSourceRecycler = installSourceRecycler(ipcMain, window.webContents, {
        origin: backend.origin, token,
        protectedRoots: [...roots, directory || path.join(localAppData, "UniversalInbox")],
        trashItem: filename => shell.trashItem(filename),
        request: (url, options) => window.webContents.session.fetch(url, options),
      });
    }
    startPhase = "Lokale Verbindung";
    await window.webContents.session.setProxy({ mode: "direct" });
    if (closing || window.isDestroyed()) return;

    const autoCopy = args.includes("--watch-downloads-copy");
    if (autoCopy && !pipe) throw new Error("DOWNLOADS_REQUIRES_DEBIAN_SESSION");
    Menu.setApplicationMenu(Menu.buildFromTemplate([{
      label: "Universal Inbox",
      submenu: [
        {label: "Im Browser öffnen", click: () => {
          void shell.openExternal(backend.url).catch(() => {
            dialog.showErrorBox("Universal Inbox", "Der Browser konnte nicht geöffnet werden.");
          });
        }},
        {role: "quit", label: "Beenden"},
      ],
    }]));
    if (process.platform === "win32") {
      const userData = app.getPath("userData");
      const home = app.getPath("home");
      const localAppData = process.env.LOCALAPPDATA || path.join(home, "AppData", "Local");
      const downloads = path.resolve(app.getPath("downloads"));
      const dataRoot = directory || path.join(localAppData, "UniversalInbox");
      const profile = pipe ? "debian" : createHash("sha256").update(dataRoot.toLowerCase()).digest("hex").slice(0, 24);
      watchdog = createWatchdog({
        directory: path.join(userData, "watchdog", profile), origin: backend.origin, token,
        protectedRoots: [...roots, userData, dataRoot, path.join(home, "Nextcloud"), path.join(home, "Nextcloud2")],
        // Retain automatic move settings without running them until Windows
        // recycling can bind the exact file identity and original restore path.
        moveAllowed: false, trashItem: filename => shell.trashItem(filename),
      });
      installWatchdog(ipcMain, window, backend.origin, watchdog, dialog, downloads);
      await watchdog.start({downloads, autoCopy, legacy: pipe ? path.join(userData, "debian-downloads-watch.json") : null});
    }
    if (closing || window.isDestroyed()) return;
    window.on("ready-to-show", () => window.show());
    window.webContents.on("render-process-gone", () => reportFailure());
    startPhase = "Oberfläche";
    await window.loadURL(backend.url);
  }).catch(() => reportFailure());
}

if (require.main === module) runDesktop(require("electron"));

module.exports = { dataDirectory, openProviderLogin, restrictWindow, runDesktop, trustedNavigation, trustedRequest, windowOptions };
