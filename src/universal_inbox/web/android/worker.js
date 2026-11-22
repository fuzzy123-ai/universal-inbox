import {MAX_BYTES, stage} from "/android/drafts.mjs";

const scope = new URL("/android/", self.location.origin);
const target = new URL("share", scope).href;
const failures = new Set(["files", "limit", "storage"]);

self.addEventListener("install", event => event.waitUntil(self.skipWaiting()));
self.addEventListener("activate", event => event.waitUntil(self.clients.claim()));
self.addEventListener("fetch", event => {
  const {request} = event;
  if (request.method !== "POST" || request.url !== target) return;
  event.respondWith(receiveShare(request));
});

async function receiveShare(request) {
  const destination = new URL(scope);
  try {
    const type = request.headers.get("content-type") || "";
    const site = request.headers.get("sec-fetch-site");
    if (request.mode !== "navigate" || site === "cross-site" || site === "same-site"
        || !/^multipart\/form-data\s*;\s*boundary=/i.test(type) || !request.body) {
      throw new Error("files");
    }
    // Enforce a limit before asking Chromium to parse the multipart body.
    const reader = request.body.getReader();
    const chunks = [];
    let size = 0;
    try {
      while (true) {
        const {done, value} = await reader.read();
        if (done) break;
        size += value.byteLength;
        if (size > MAX_BYTES + 128 * 1024) {
          void reader.cancel().catch(() => {});
          throw new Error("limit");
        }
        chunks.push(value);
      }
    } finally {
      reader.releaseLock();
    }
    const form = await new Response(new Blob(chunks), {headers: {"Content-Type": type}}).formData()
      .catch(() => { throw new Error("files"); });
    if (Array.from(form.keys()).some(key => key !== "files")) throw new Error("files");
    const id = await stage(form.getAll("files"));
    destination.hash = "share=" + id;
  } catch (error) {
    const code = failures.has(error.message) ? error.message : "storage";
    destination.hash = "share-error=" + code;
  }
  // No shared bytes or filenames are forwarded to the server by the worker.
  return Response.redirect(destination.href, 303);
}
