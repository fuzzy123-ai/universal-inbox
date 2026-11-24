const assert = require("node:assert/strict");
const {test} = require("node:test");
const fs = require("node:fs"), path = require("node:path"), crypto = require("node:crypto");
const {pathToFileURL} = require("node:url");
const root = path.resolve(__dirname, "..");
test("only known extensions produce local icons", async () => {
  const {fileIconName} = await import(pathToFileURL(path.join(root, "src/universal_inbox/web/desktop-file-actions.mjs")));
  for (const [filename, icon] of [["a.PDF", "pdf"], ["b.jpg", "jpg"], ["data.zip", "zip"], ["file", "blank"], ["a.unknown", "blank"], ["../../x.svg", "svg"], ["a.svg?evil", "blank"], [null, "blank"]]) assert.equal(fileIconName(filename), icon);
});
test("all icon bytes match provenance and are passive", () => {
  const inventory = JSON.parse(fs.readFileSync(path.join(root,"docs/source-provenance.json"))).file_type_icons;
  assert.equal(inventory.files.length, 48);
  for (const item of inventory.files) {
    const bytes = fs.readFileSync(path.join(root, "src/universal_inbox/web/file-icons", item.name + ".svg"));
    assert.equal(crypto.createHash("sha256").update(bytes).digest("hex"), item.sha256);
    assert.doesNotMatch(bytes.toString(), /<\s*(script|style|foreignObject|image|use)|\bon\w+\s*=|\b(?:href|style)\s*=|url\(|<!/i);
  }
  const package = JSON.parse(fs.readFileSync(path.join(root,"package.json")));
  assert.ok(package.build.files.includes("licenses/file-icon-vectors-*"));
  const python = fs.readFileSync(path.join(root,"pyproject.toml"), "utf8");
  assert.match(python, /licenses\/file-icon-vectors-MIT.txt/);
  assert.match(python, /licenses\/file-icon-vectors-NOTICE.md/);
});
