"use strict";
const {test} = require("node:test");
const assert = require("node:assert/strict");

test("55,000 local entries: first page reads 100 handles, no files or subfolders", async () => {
  const {directory, page} = await import("../src/universal_inbox/web/local-folder.mjs");
  let visited = 0, opened = 0, descended = 0;
  const source = {kind: "directory", name: "Synthetic archive", async *values() {
    for (let i = 0; i < 55000; i++) {
      visited++;
      yield i % 10 ? {kind: "file", name: `Image-${i}.jpg`, getFile() { opened++; }}
        : {kind: "directory", name: `Folder-${i}`, async *values() { descended++; }};
    }
  }};
  const started = performance.now(), iterator = directory(source).entries();
  assert.equal((await page(iterator)).entries.length, 100);
  assert.equal(visited, 100); assert.equal(opened, 0); assert.equal(descended, 0);
  assert.equal((await page(iterator)).entries.length, 100);
  assert.equal(visited, 200); assert.equal(opened, 0); assert.equal(descended, 0);
  await iterator.return();
  console.log("Synthetic 55k source, two bounded pages:", (performance.now() - started).toFixed(1), "ms");
});

test("legacy dropped folders are also read a page at a time", async () => {
  const {directory, page} = await import("../src/universal_inbox/web/local-folder.mjs");
  let batches = 0, opened = 0;
  const root = {isDirectory: true, name: "Archive", createReader() {
    return {readEntries(resolve) { batches++; resolve(Array.from({length: 100}, (_, i) =>
      ({isFile: true, name: String(i), file() { opened++; }}))); }};
  }};
  const iterator = directory(root).entries();
  assert.equal((await page(iterator)).entries.length, 100);
  assert.equal(batches, 1); assert.equal(opened, 0);
  await iterator.return();
});
