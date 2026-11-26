"use strict";
// Self-contained HTTPS/authentication acceptance. No deployed host or private CA files.
const {spawnSync} = require("node:child_process");
const path = require("node:path");
if (process.argv.length !== 2) {
  console.error("This test uses its own synthetic HTTPS fixture; external URLs are not accepted.");
  process.exitCode = 2;
} else {
  const result = spawnSync(process.execPath, [path.join(__dirname, "browser-matrix.e2e.cjs"), "desktop-chromium"], {
    cwd: path.resolve(__dirname, ".."), stdio: "inherit", windowsHide: true,
  });
  process.exitCode = result.status === 0 ? 0 : 1;
}
