const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const source = fs.readFileSync(path.join(__dirname, '../src/agentchatroom/web/app.js'), 'utf8');
const start = source.indexOf('async function renderIssuedHttpConfig(');
const end = source.indexOf('\n}', start) + 2;
assert.ok(start >= 0 && end > start);
const ids = ['token-config-copy', 'token-config-heading', 'token-config-hint',
  'token-config-value', 'token-config-path', 'token-config-projects'];
const elements = Object.fromEntries(ids.map(id => [id, {textContent: '', disabled: false}]));
const calls = [];
const setup = {
  profiles: {generic: {config_path_hint: 'Client MCP settings',
    onboarding_modes: {reconnect: {http: 'recover'}}}},
  format: 'legacy-client', mode: 'first_setup', projectName: 'Target',
  projectCredentials: [{name: 'Target', token: 'acr.disposable.test'}],
};
const context = {
  state: {issuedHttpSetup: setup}, elements,
  loadIssuedServerPrompt: async (_setup, profile, mode) => calls.push({profile, mode}),
};
vm.createContext(context);
vm.runInContext(source.slice(start, end), context);
(async () => {
  await context.renderIssuedHttpConfig();
  assert.deepEqual(calls.pop(), {profile: 'generic', mode: 'first_setup'});
  setup.mode = 'add_project';
  setup.incremental = true;
  await context.renderIssuedHttpConfig();
  assert.deepEqual(calls.pop(), {profile: 'generic', mode: 'add_project'});
  setup.mode = 'reconnect';
  await context.renderIssuedHttpConfig();
  assert.equal(elements['token-config-value'].textContent, 'recover');
  assert.equal(calls.length, 0);
  console.log('generic HTTP onboarding modes passed');
})().catch(error => { console.error(error); process.exitCode = 1; });
