const stableVersion = /^(?:0|[1-9][0-9]{0,8})(?:\.(?:0|[1-9][0-9]{0,8})){2}$/u;

function windowsRelease(catalogue) {
  const version = catalogue?.version;
  if (catalogue?.schema_version !== 1 || typeof version !== "string" || !stableVersion.test(version)
      || !Array.isArray(catalogue.artifacts)) return null;
  const name = `Universal-Inbox-${version}-win-x64-portable.exe`;
  const url = `/downloads/versions/${version}/${name}`;
  const record = catalogue.artifacts.find(artifact => artifact?.name === name);
  return record?.url === url ? {version, url} : null;
}

export function mountAppDownload(android = {}) {
  const disclosure = document.querySelector(".app-download");
  const summary = disclosure.querySelector("summary");
  const windows = disclosure.querySelector("[data-windows-download]");
  const windowsStatus = disclosure.querySelector("[data-windows-status]");
  const androidButton = disclosure.querySelector("[data-android-install]");
  const androidStatus = disclosure.querySelector("[data-android-status]");
  const fallback = androidStatus.textContent;
  let request;

  function refreshAndroid() {
    const state = android.installState?.();
    androidButton.hidden = state !== "ready";
    androidStatus.textContent = state === "installed" ? "Die Inbox ist bereits installiert."
      : state === "ready" ? "Bestätige die Installation im Browserdialog." : fallback;
  }

  async function loadWindows(controller) {
    const timeout = window.setTimeout(() => controller.abort(), 8000);
    let release;
    try {
      const response = await fetch("/downloads/latest.json", {cache: "no-store", credentials: "same-origin",
        redirect: "error", signal: controller.signal});
      if (response.ok) release = windowsRelease(await response.json());
    } catch {
      // The inbox remains usable if the catalogue is unreachable or invalid.
    } finally {
      window.clearTimeout(timeout);
    }
    if (controller !== request || !disclosure.open) return;
    windowsStatus.textContent = release ? `Version ${release.version}` : "Download derzeit nicht verfügbar.";
    if (release) {
      windows.href = release.url;
      windows.hidden = false;
    }
  }

  disclosure.addEventListener("toggle", () => {
    request?.abort();
    request = undefined;
    windows.hidden = true;
    windows.removeAttribute("href");
    if (!disclosure.open) return;
    windowsStatus.textContent = "Windows-Download wird geprüft …";
    refreshAndroid();
    request = new AbortController();
    void loadWindows(request);
  });
  disclosure.addEventListener("keydown", event => {
    if (event.key !== "Escape" || !disclosure.open) return;
    event.stopPropagation();
    disclosure.open = false;
    summary.focus();
  });
  document.addEventListener("pointerdown", event => {
    if (disclosure.open && !disclosure.contains(event.target)) disclosure.open = false;
  });
  androidButton.addEventListener("click", async () => {
    if (android.installState?.() !== "ready") return;
    androidButton.disabled = true;
    try {
      await android.install();
    } finally {
      androidButton.disabled = false;
      refreshAndroid();
      if (disclosure.open && androidButton.hidden && document.activeElement === document.body) summary.focus();
    }
  });
  refreshAndroid();
  return refreshAndroid;
}

if (!document.body.classList.contains("android-page")) mountAppDownload();
