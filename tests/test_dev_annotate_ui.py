"""Exercise queue callbacks against rejected and stale asynchronous requests."""

import shutil
import subprocess
from pathlib import Path

import pytest


@pytest.mark.parametrize("scenario", ["network", "http", "dismissed", "refreshed"])
@pytest.mark.parametrize("button", ["Send", "Mark done", "Delete"])
def test_queue_request_completion(scenario, button):
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is required for annotation UI callbacks")
    script = Path(__file__).resolve().parents[1] / "scripts/dev_annotate_ui.js"
    harness = r"""
const fs = require('node:fs');
const assert = require('node:assert/strict');
const source = fs.readFileSync(process.argv[1], 'utf8');
const scenario = process.argv[2], button = process.argv[3];
class Element {
  constructor() { this.children = []; this.style = {}; }
  append(...nodes) { this.children.push(...nodes); }
  appendChild(node) { this.append(node); }
  replaceChildren() { this.children = []; }
  setAttribute() {}
}
let panelGeneration = 0, queueOpen = false, composerClosed = 0;
const queueEl = new Element();
const document = {createElement: () => new Element()};
const API_BASE = '/__dev/annotations';
const toasts = [];
function showToast(message) { toasts.push(message); }
function syncResizeListener() {}
function updateBarButtons() {}
function ensureOverlay() {}
function syncOverlayLayer() {}
function stopPicking() {}
function closeComposer() { composerClosed++; }
function buildTargetRow() { return new Element(); }
function positionPanel() {}
async function refreshState() { return {items: [{id: 'one', status: 'queued', note: 'note'}]}; }
let complete;
const pending = new Promise(resolve => { complete = resolve; });
async function fetch() {
  if (scenario === 'network') throw new Error('offline');
  if (scenario === 'http') return {ok: false, json: async () => ({error: 'request failed'})};
  await pending;
  return {ok: true};
}
eval(source.slice(source.indexOf('  function closeQueue()'), source.indexOf('  function hideSetupButtons(')));
function descendants(el) { return [el, ...el.children.flatMap(descendants)]; }
(async () => {
  await openQueue();
  const control = descendants(queueEl).find(el => el.textContent === button);
  assert.ok(control);
  const operation = control.onclick();
  if (scenario === 'dismissed') { closeQueue(); complete(); }
  if (scenario === 'refreshed') { await openQueue(); complete(); }
  await operation;
  assert.equal(Boolean(control.disabled), false, 'pending control restored');
  if (scenario === 'dismissed') {
    assert.equal(queueOpen, false, 'dismissed queue stays closed');
    assert.equal(composerClosed, 1, 'new composer is untouched');
  } else if (scenario === 'refreshed') {
    assert.equal(queueOpen, true);
    assert.equal(composerClosed, 3, 'pending action refreshes the active queue');
    if (button === 'Send') assert.ok(toasts.includes('Delivered to active target'));
  } else {
    assert.ok(toasts.length, 'request failure shown');
    assert.equal(composerClosed, 1, 'failed request does not refresh');
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
    result = subprocess.run(
        [node, "-e", harness, str(script), scenario, button],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr
