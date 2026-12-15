"""Room sends must survive refresh and project changes while the POST is pending."""

import subprocess
from pathlib import Path


def test_message_send_is_single_flight_per_project(tmp_path):
    source = (Path(__file__).parents[1] / "src/agentchatroom/web/app.js").read_text(encoding="utf-8")
    script = tmp_path / "send.cjs"
    script.write_text(
        source[:source.index("const elements =")]
        + r"""
const assert = require("node:assert/strict");
const requests = [];
const errors = [];
const handleError = error => errors.push(error);
function api(path, options) {
  assert.equal(options.method, "POST");
  return new Promise((resolve, reject) => requests.push({path, resolve, reject}));
}
let submit;
const elements = new Proxy({
  "message-form": {addEventListener(_, fn) {submit = () => fn({preventDefault() {}});}},
  "message-input": {focus() {}},
  onboarding: {classList: {add() {}}},
}, {get: (obj, id) => obj[id] ??= {}});
const noop = () => {};
const currentAgentRoster = noop, renderProjects = noop, renderAgents = noop,
  renderMetrics = noop, renderTasks = noop, renderTaskIntakes = noop, renderLeases = noop,
  renderReviews = noop, renderEvents = noop, renderManagement = noop;
"""
        + source[source.index("function renderAll()"):source.index("function setInnerHtmlIfChanged")]
        + source[source.index('elements["message-form"].addEventListener'):source.index('elements["login-form"].addEventListener')]
        + r"""
const button = elements["send-message-button"];
const input = elements["message-input"];
function select(id, draft) {
  state.projectId = id;
  state.snapshot = {project: {id}};
  if (draft) state.messageDrafts.set(id, draft);
  input.value = state.messageDrafts.get(id) || "";
  renderAll();
}
(async () => {
  select("a", "first");
  const first = submit();
  renderAll();
  assert.equal(button.disabled, true);
  select("b", "second");
  assert.equal(button.disabled, false);
  const second = submit();
  select("a");
  assert.equal(button.disabled, true);
  button.disabled = false; // A synthetic submit must still respect the request.
  const duplicate = submit();
  assert.deepEqual(requests.map(r => r.path), ["/api/v1/projects/a/messages", "/api/v1/projects/b/messages"]);
  await duplicate;
  select("a", "next draft");
  requests[1].reject(new Error("offline"));
  await second;
  assert.equal(errors.length, 1);
  assert.equal(button.disabled, true);
  requests[0].resolve();
  await first;
  assert.equal(button.disabled, false);
  assert.equal(input.value, "next draft");
  const next = submit();
  select("b");
  assert.equal(input.value, "second");
  const retry = submit();
  requests[2].resolve();
  await next;
  assert.equal(button.disabled, true);
  requests[3].resolve();
  await retry;
  assert.equal(input.value, "");
  assert.equal(button.disabled, false);
})().catch(error => {console.error(error); process.exitCode = 1;});
""",
        encoding="utf-8",
    )
    subprocess.run(["node", str(script)], check=True, timeout=15)
