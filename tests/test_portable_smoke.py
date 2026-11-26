"""Verify that local tests never start the native portable acceptance app."""

import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[1]
NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="Node.js is required")


def invoke(arguments, *, environment=None):
    return subprocess.run(
        [NODE, *arguments], cwd=ROOT, env=environment, capture_output=True,
        timeout=15, check=False,
    )


def test_portable_smoke_refuses_native_launch_outside_explicit_hosted_ci():
    environment = dict(os.environ)
    for name in ("CI", "GITHUB_ACTIONS", "RUNNER_OS", "RUNNER_ENVIRONMENT", "UNIVERSAL_INBOX_RELEASE_CI"):
        environment.pop(name, None)
    result = invoke(["scripts/smoke_portable.cjs"], environment=environment)
    assert result.returncode == 1
    report = json.loads(result.stdout)
    assert report == {
        "schema_version": 1, "status": "failed", "stage": "guard", "checks": [],
        "portable_sha256": None, "cleanup": "not_started", "code": "hosted-windows-ci-required",
    }
    assert result.stderr == b""


def test_portable_filename_is_exact_and_rejects_nonstable_or_path_input():
    code = """
const assert = require('node:assert/strict');
const {artifactName} = require('./scripts/smoke_portable.cjs');
assert.equal(artifactName('1.2.3'), 'Universal-Inbox-1.2.3-win-x64-portable.exe');
for (const value of ['../1.2.3', '1.2.3-beta', '01.2.3', '', null, 123]) {
  assert.throws(() => artifactName(value));
}
"""
    result = invoke(["-e", code])
    assert result.returncode == 0
    assert result.stdout == result.stderr == b""


def test_native_helper_failures_cannot_become_shutdown_or_cleanup_success():
    code = r"""
const assert = require('node:assert/strict');
const {devtoolsEndpoint, refusedLoopback, exactTemporary, stopChild} = require('./scripts/smoke_portable.cjs');
const tail = '/devtools/browser/01234567-89ab-cdef-0123-456789abcdef';
assert.equal(devtoolsEndpoint('12345\n' + tail + '\n'), 'ws://127.0.0.1:12345' + tail);
for (const input of ['12345\nhttps://example.invalid/', '70000\n' + tail, '1\n' + tail + '\nextra', '0\n' + tail]) {
  assert.throws(() => devtoolsEndpoint(input));
}
assert.equal(refusedLoopback({cause: {code: 'ECONNREFUSED'}}), true);
for (const value of [{name: 'TimeoutError'}, {cause: {code: 'UND_ERR_CONNECT_TIMEOUT'}}, {}, null]) {
  assert.equal(refusedLoopback(value), false);
}
const owned = {dev: 1, ino: 2};
const normal = {dev: 1, ino: 2, isDirectory: () => true, isSymbolicLink: () => false};
assert.equal(exactTemporary('/tmp/owned', '/tmp/sibling', owned, normal), false);
assert.equal(exactTemporary('/tmp/owned', '/tmp/owned', owned, {...normal, ino: 3}), false);
assert.equal(exactTemporary('/tmp/owned', '/tmp/owned', owned, {...normal, isSymbolicLink: () => true}), false);
assert.equal(exactTemporary('/tmp/owned', '/tmp/owned', owned, normal), true);
(async () => {
  let staleCalled = false;
  assert.equal(await stopChild({pid: 1234, exitCode: null, signalCode: 'SIGTERM'}, () => {
    staleCalled = true;
    return {status: 0};
  }), true);
  assert.equal(staleCalled, false);
  let called = false;
  const result = await stopChild({pid: 1234, exitCode: null}, (executable, args) => {
    called = true;
    assert.match(executable.replaceAll('\\', '/'), /\/System32\/taskkill\.exe$/);
    assert.deepEqual(args, ['/PID', '1234', '/T', '/F']);
    return {status: 1};
  });
  assert.equal(called, true);
  assert.equal(result, false);
})().catch(() => { process.exitCode = 1; });
"""
    result = invoke(["-e", code])
    assert result.returncode == 0
    assert result.stdout == result.stderr == b""


def test_preview_waits_for_the_selected_analysis_and_exact_visible_text():
    code = r"""
const assert = require('node:assert/strict');
const { analyseForPreview, waitForExactPreview } = require('./scripts/smoke_portable.cjs');
const itemId = '0123456789abcdef0123456789abcdef';
const origin = 'http://127.0.0.1:12345';
const target = origin + '/api/items/' + itemId + '/analyse';
const expected = 'Original preview\n';
const controls = {
  '#analysis-action': {hidden: false},
  '#analyse': {disabled: true},
  '#preview-text': {hidden: true, textContent: expected},
};
global.document = {querySelector(selector) { return controls[selector]; }};
const row = {async getAttribute(name) {
  assert.equal(name, 'data-item-id');
  return itemId;
}};
const reply = (address, method, status, id = itemId, ok = true) => ({
  request: () => ({method: () => method}), url: () => address, ok: () => ok,
  json: async () => ({item: {id, status}}),
});

(async () => {
  let resolveResponse;
  let accept;
  let clicked = false;
  const page = {
    waitForResponse(predicate) {
      accept = predicate;
      return new Promise(resolve => { resolveResponse = resolve; });
    },
    locator(selector) {
      assert.equal(selector, '#analyse');
      return {async click() {
        clicked = true;
        assert.equal(accept(reply(target, 'GET', 'ready')), false);
        assert.equal(accept(reply(origin + '/api/items/' + 'f'.repeat(32) + '/analyse', 'POST', 'ready')), false);
        assert.equal(accept(reply('http://127.0.0.1:23456' + new URL(target).pathname, 'POST', 'ready')), false);
        assert.equal(accept(reply(target, 'POST', 'ready')), true);
        resolveResponse(reply(target, 'POST', 'ready'));
      }};
    },
    async waitForFunction(predicate) {
      assert.equal(clicked, true);
      assert.equal(predicate(), false);
      controls['#analysis-action'].hidden = true;
      assert.equal(predicate(), false);
      controls['#analyse'].disabled = false;
      assert.equal(predicate(), true);
    },
  };
  await analyseForPreview(page, row, origin);
  for (const response of [reply(target, 'POST', 'processing'), reply(target, 'POST', 'ready', 'f'.repeat(32)),
                          reply(target, 'POST', 'ready', itemId, false)]) {
    await assert.rejects(analyseForPreview({
      waitForResponse: async () => response,
      locator: () => ({click: async () => {}}),
    }, row, origin), {code: 'ERR_ASSERTION'});
  }
  await waitForExactPreview({async waitForFunction(predicate, value) {
    assert.equal(value, expected);
    assert.equal(predicate(value), false);
    controls['#preview-text'].hidden = false;
    controls['#preview-text'].textContent = expected.trimEnd();
    assert.equal(predicate(value), false);
    controls['#preview-text'].textContent = expected;
    assert.equal(predicate(value), true);
  }}, expected);
})().catch(() => { process.exitCode = 1; });
"""
    result = invoke(["-e", code])
    assert result.returncode == 0
    assert result.stdout == result.stderr == b""
