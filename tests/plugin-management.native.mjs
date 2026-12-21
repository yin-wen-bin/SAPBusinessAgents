// Native acceptance against an owned API and built frontend. External services stay unconfigured.
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { execFile, spawn } from 'node:child_process';
import { createWriteStream } from 'node:fs';
import { mkdir, readFile, readdir, writeFile } from 'node:fs/promises';
import { createRequire } from 'node:module';
import path from 'node:path';
import { setTimeout as delay } from 'node:timers/promises';
import { promisify } from 'node:util';

const scenarios = [
  { id: 'plugins.native.catalog', operation: 'catalog', locale: 'zh', width: 1440,
    scenario: '中文桌面安装可信包并在刷新后核对状态' },
  { id: 'plugins.native.configuration', operation: 'configuration', locale: 'en', width: 1440,
    scenario: '英文桌面保存用户配置并验证升级回滚和重启保留' },
  { id: 'plugins.native.failure', operation: 'failure', locale: 'zh', width: 390,
    scenario: '中文窄屏处理撤销批准导致的升级失败并恢复' },
  { id: 'plugins.native.lifecycle', operation: 'lifecycle', locale: 'en', width: 390,
    scenario: '英文窄屏卸载和重启后重新安装并核对功能排除范围' },
];

if (process.argv[2] === '--cases') {
  console.log(JSON.stringify(scenarios.map(({ id, operation, scenario }) => ({
    id, feature: 'plugins', operation, scenario, kind: 'native', mode: 'simulated',
    assertions: ['four_core_plugins_protected', 'real_local_api_lifecycle_persists', 'disabled_before_version_changes',
      'user_settings_preserved', 'restart_and_uninstall_persist', 'localized_ui_has_no_overflow'],
    steps: ['Verify default extensions, core health and refusal of stop requests', 'Install approved 1.0.0 through UI', 'Enable and disable through UI',
      'Save user settings', 'Upgrade and roll back', 'Restart owned API',
      'Uninstall and restart owned API', 'Reinstall and inspect preserved settings'],
    impact_paths: ['src/sap_business_agents_platform/', 'config/plugin-packages/',
      'site/src/', 'tests/plugin-management.native.mjs'],
    depends_on: [], timeout_seconds: 300,
  })), null, 2));
  process.exit(0);
}

const config = JSON.parse((await readFile(process.argv[2], 'utf8')).replace(/^\uFEFF/, ''));
const { launch, task_id: taskId, task_directory: taskDirectory, repository, helper } = config;
const targetRoot = path.resolve(launch.cwd);
const expectedTarget = path.resolve(taskDirectory, 'targets', String(config.round), 'source');
assert.equal(targetRoot, expectedTarget, 'Native lifecycle target must belong to the test task');
assert.equal(path.resolve(launch.environment.SAPBA_DATA_ROOT), path.join(targetRoot, '.local-data'));
const evidenceRoot = path.join(taskDirectory, 'native', String(config.round));
await mkdir(evidenceRoot, { recursive: true });
const runFile = promisify(execFile);
const { chromium } = createRequire(import.meta.url)(process.env.SAPBA_PLAYWRIGHT_MODULE || 'playwright');
const processEnvironment = { ...process.env, ...launch.environment };
const responseLog = [];
const processes = new Set();
let apiProcess;
let browser;

async function helperCall(...args) {
  const result = await runFile(launch.python, [helper, ...args], {
    cwd: repository, env: process.env, windowsHide: true, timeout: 90000, maxBuffer: 8 * 1024 * 1024,
  });
  const payload = JSON.parse(result.stdout);
  assert.equal(payload.ok, true, `Test helper failed for ${args[0]}`);
  return payload.data;
}

function startProcess(command, args, logName) {
  const log = createWriteStream(path.join(evidenceRoot, logName), { flags: 'a' });
  const child = spawn(command, args, { cwd: targetRoot, env: processEnvironment, windowsHide: true,
    stdio: ['ignore', 'pipe', 'pipe'] });
  child.stdout.pipe(log, { end: false });
  child.stderr.pipe(log, { end: false });
  child.on('error', (error) => log.write(`${error.name}: ${error.message}\n`));
  child.on('close', () => { processes.delete(child); log.end(); });
  processes.add(child);
  return child;
}

async function stopProcess(child) {
  if (!child || child.exitCode !== null || !processes.has(child)) return;
  const stopped = new Promise((resolve) => child.once('exit', resolve));
  child.kill();
  await Promise.race([stopped, delay(10000).then(() => { throw new Error('Owned process failed to stop'); })]);
}

async function ready(url) {
  const deadline = Date.now() + 90000;
  while (Date.now() < deadline) {
    try {
      const response = await fetch(url, { signal: AbortSignal.timeout(5000) });
      if (response.ok) return;
    } catch { /* Owned server is still starting. */ }
    await delay(250);
  }
  throw new Error(`Owned server startup timed out at ${new URL(url).pathname}`);
}

async function startApi() {
  apiProcess = startProcess(launch.api_command[0], ['tests/plugin_fixture_server.py','--port',new URL(launch.api_url).port], 'api.log');
  await ready(`${launch.api_url}/api/plugins`);
}

async function restartApi() {
  await stopProcess(apiProcess);
  await startApi();
  await helperCall('bind-target', '--task', taskId, '--site-url', launch.site_url, '--api-url', launch.api_url);
}

async function api(route, method = 'GET', body) {
  const response = await fetch(`${launch.api_url}${route}`, {
    method, headers: { Origin: launch.site_url, 'Content-Type': 'application/json', 'X-SAPBA-Action': 'plugin-lifecycle' },
    ...(body === undefined ? {} : { body: JSON.stringify(body) }), signal: AbortSignal.timeout(30000),
  });
  const value = await response.json();
  responseLog.push({ route, method, status: response.status, value });
  return { status: response.status, value };
}

async function plugin() {
  const response = await api('/api/plugins');
  assert.equal(response.status, 200);
  return response.value.find((item) => item.plugin_id === 'fixture-display');
}

async function removePreviousInstallation() {
  const installed = await plugin();
  if (!installed) return;
  if (installed.enabled) assert.equal((await api('/api/plugins/fixture-display/enabled', 'PUT', { enabled: false })).status, 200);
  assert.equal((await api('/api/plugins/fixture-display/installation', 'DELETE')).status, 200);
}

const localRelease = { schema_version: '1.0', plugin_id: 'fixture-display', version: '1.1.0',
  interface_version: '1.0', defaults: { mode:"compact",refresh_seconds:45 } };
const releaseBytes = JSON.stringify(localRelease, null, 2) + '\n';
const approvals = { schema_version: 1, releases: [{ plugin_id: 'fixture-display', version: '1.1.0',
  sha256: createHash('sha256').update(releaseBytes).digest('hex') }] };
const pluginDirectory = path.join(targetRoot, '.local-data', 'plugins');
const approvalPath = path.join(pluginDirectory, 'approved-releases.json');
await mkdir(path.join(pluginDirectory, 'inbox'), { recursive: true });
await writeFile(path.join(pluginDirectory, 'inbox', 'fixture-display-1.1.0.json'), releaseBytes);
await writeFile(approvalPath, JSON.stringify(approvals, null, 2));

async function waitForPlugin(page, expectedVersion, enabled) {
  await waitForState(async () => {
    const item = await plugin();
    return expectedVersion === null ? !item : item?.version === expectedVersion && item.enabled === enabled;
  });
  if (expectedVersion === null) {
    await page.locator('[data-platform-plugin="fixture-display"] [data-plugin-state="available"]').waitFor();
  } else {
    await page.locator(`[data-platform-plugin="fixture-display"] [data-plugin-current-version]`)
      .filter({ hasText: expectedVersion }).waitFor();
  }
  await page.waitForFunction(() => !document.querySelector('[data-platform-plugin-rescan]')?.disabled);
}

async function waitForState(predicate) {
  const deadline = Date.now() + 30000;
  while (Date.now() < deadline) {
    if (await predicate()) return;
    await delay(100);
  }
  throw new Error('Expected persisted plugin state was not observed before the deadline');
}

async function performCase(scenario, evidenceDirectory) {
  await writeFile(approvalPath, JSON.stringify(approvals, null, 2));
  await removePreviousInstallation();
  const context = await browser.newContext({ viewport: { width: scenario.width, height: 1000 } });
  const page = await context.newPage();
  await page.addInitScript(() => {
    window.__pluginManagementInputs = [];
    document.addEventListener('input', (event) => {
      const input = event.target;
      if (input instanceof HTMLTextAreaElement && input.closest(".plugin-json-form")) {
        window.__pluginManagementInputs.push({ value: input.value, disabled: input.disabled });
      }
    });
  });
  const errors = [];
  const mutations = [];
  page.on('pageerror', (error) => errors.push(error.message));
  page.on('dialog', (dialog) => dialog.accept());
  page.on('response', async (response) => {
    const request = response.request();
    if (request.method() === 'GET' || !request.url().startsWith(launch.api_url + '/api/plugins/')) return;
    try { mutations.push({ method: request.method(), path: new URL(request.url()).pathname, request: request.postDataJSON(),
      status: response.status(), response: await response.json() }); } catch { /* Page may close after a completed request. */ }
  });
  const card = () => page.locator('[data-platform-plugin="fixture-display"]');
  const button = (name) => card().locator(`[data-plugin-action="${name}"]`);
  const more = () => card().locator('summary').click();
  const configure = async () => {
    await card().locator('[data-plugin-configure]').click();
    await page.locator(".plugin-json-form textarea:enabled").waitFor();
  };
  const close = async () => {
    await page.keyboard.press('Escape');
    await page.locator('[data-plugin-drawer]').waitFor({ state: 'hidden' });
  };
  const reload = async () => {
    await page.goto(`${launch.site_url}/${scenario.locale}/plugins/`);
    await card().waitFor();
  };
  try {
    await reload();
    assert.equal(await page.locator('[data-count="extensions"]').textContent(), '3');
    assert.equal(await page.locator('[data-count="core"]').textContent(), '4');
    assert.equal(await page.locator('[data-service="mail.v1"]').count(), 1);
    await page.locator('[data-section="core"]').click();
    const ids = ['business-agent-catalog', 'codex-runtime', 'embedded-sap-odata', 'sapskillhub'];
    for (const id of ids) {
      const core = page.locator('[data-platform-plugin="' + id + '"]');
      assert.deepEqual(await core.locator('button').evaluateAll(nodes => nodes.map(n => n.dataset.pluginAction).sort()), ['details', 'health']);
      const rejected = await api('/api/plugins/' + id + '/enabled', 'PUT', {enabled:false});
      assert.equal(rejected.status,409);
      assert.equal(rejected.value.detail.code,'plugin_protected');
    }
    const plugins = (await api('/api/plugins')).value;
    assert.equal(plugins.filter(p => p.enabled && !p.can_disable && ids.includes(p.plugin_id)).length,4);
    await page.screenshot({path:path.join(evidenceDirectory, 'core.png'), fullPage:true});
    await page.locator('[data-section="extensions"]').click();
    assert.equal(await card().locator('[data-plugin-state]').getAttribute('data-plugin-state'), 'available');
    await card().locator('[data-plugin-version]').selectOption('1.0.0');
    await button('install').click();
    await waitForPlugin(page, '1.0.0', false);
    await configure();
    await page.screenshot({ path: path.join(evidenceDirectory, 'installed.png'), fullPage: true });
    await close();

    await button('toggle').click();
    await waitForPlugin(page, '1.0.0', true);
    assert.equal(await button('uninstall').isDisabled(), true);
    assert.equal(await button('upgrade').isDisabled(), true);
    const rejected = await api('/api/plugins/fixture-display/installation', 'PUT', { action: 'upgrade', version: '1.1.0' });
    assert.equal(rejected.status, 409);
    assert.equal((await plugin()).version, '1.0.0');
    await more();
    await button('health').click();
    await page.waitForFunction(() => !document.querySelector('[data-platform-plugin-rescan]')?.disabled);
    assert.equal((await plugin()).enabled, true);
    await button('toggle').click();
    await waitForPlugin(page, '1.0.0', false);

    const model = "native-plugin-" + scenario.operation;
    const settings = JSON.stringify({mode:model,refresh_seconds:30});
    await configure();
    const modelInput = page.locator(".plugin-json-form textarea");
    await modelInput.fill(settings);
    assert.equal(await modelInput.inputValue(), settings);
    assert.equal(await page.evaluate((expected) => window.__pluginManagementInputs.some(e => e.value === expected), settings), true);
    await page.locator(".plugin-json-form button").click();
    await waitForState(async () => (await api("/api/plugins/fixture-display/configuration")).value.values?.mode === model);
    await page.locator(".plugin-json-form textarea:enabled").waitFor();
    await close();

    if (scenario.operation === 'failure') {
      await writeFile(approvalPath, JSON.stringify({ schema_version: 1, releases: [] }));
      await more();
      await button('upgrade').click();
      await page.waitForFunction(() => /操作失败|Operation failed/.test(document.querySelector('[data-platform-plugin-status]')?.textContent || ''));
      assert.equal((await plugin()).version, '1.0.0');
      await page.screenshot({ path: path.join(evidenceDirectory, 'rejected-upgrade.png'), fullPage: true });
      await writeFile(approvalPath, JSON.stringify(approvals, null, 2));
      await reload();
    }

    await more();
    await card().locator('[data-plugin-version]').selectOption('1.1.0');
    await button('upgrade').click();
    await waitForPlugin(page, '1.1.0', false);
    assert.equal((await plugin()).rollback_version, '1.0.0');
    assert.equal((await api('/api/plugins/fixture-display/configuration')).value.values.refresh_seconds, 30);
    await more();
    await button('rollback').click();
    await waitForPlugin(page, '1.0.0', false);
    await restartApi();
    await reload();
    await waitForPlugin(page, '1.0.0', false);
    assert.equal((await api('/api/plugins/fixture-display/configuration')).value.values.mode, model);

    await more();
    await button('uninstall').click();
    await waitForPlugin(page, null, false);
    for (const endpoint of ["/api/quality-reviews","/api/quality-evals","/api/plugins/quality-eval/settings"]) {
      assert.equal((await api(endpoint)).status,404);
    }
    await restartApi();
    await reload();
    await waitForPlugin(page, null, false);
    assert.equal(await page.locator(".plugin-json-form").isVisible(),false);
    assert.equal(await page.locator("[data-plugin-history]").count(),0);
    assert.equal(await page.locator("[data-drawer-tab=settings]").count(),0);
    await card().locator('[data-plugin-version]').selectOption('1.0.0');
    await button('install').click();
    await waitForPlugin(page, '1.0.0', false);
    const retained = (await api('/api/plugins/fixture-display/configuration')).value.values;
    assert.equal(retained.mode, model);
    await configure();
    assert.equal(JSON.parse(await modelInput.inputValue()).mode, model);
    await close();
    assert.equal(retained.refresh_seconds, 30);
    assert.equal((await api('/api/plugins/embedded-sap-odata/enabled', 'PUT', { enabled: false })).status, 409);
    assert.equal((await api('/api/plugins/embedded-sap-odata')).value.enabled, true);
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth), false);
    assert.deepEqual(errors, []);
    await page.screenshot({ path: path.join(evidenceDirectory, 'reinstalled.png'), fullPage: true });
    return { locale: scenario.locale, width: scenario.width, assertions: 'passed', mutations,
      acceptedInputs: await page.evaluate(() => window.__pluginManagementInputs),
      evidence_kind: 'real_isolated_local_backend', external_dependencies: 'unconfigured', errors };
  } catch (error) {
    await page.screenshot({ path: path.join(evidenceDirectory, 'failure.png'), fullPage: true }).catch(() => {});
    error.observations = { locale: scenario.locale, width: scenario.width, mutations, errors,
      currentModel: await page.locator('.plugin-json-form textarea').first().inputValue({timeout:500}).catch(() => null),
      acceptedInputs: await page.evaluate(() => window.__pluginManagementInputs).catch(() => []),
      message: error.message, stack: error.stack };
    throw error;
  } finally {
    await context.close();
  }
}

const outcomes = [];
try {
  const sitePort = new URL(launch.site_url).port;
  startProcess(launch.python, ['-m', 'http.server', sitePort, '--bind', '127.0.0.1',
    '--directory', path.join(targetRoot, 'site', 'dist')], 'site.log');
  await ready(`${launch.site_url}/__sapba_auto_test_target.json`);
  await startApi();
  await helperCall('bind-target', '--task', taskId, '--site-url', launch.site_url, '--api-url', launch.api_url);
  browser = await chromium.launch({ headless: true, channel: 'msedge' });
  for (const scenario of scenarios) {
    const claim = await helperCall('run-case', '--task', taskId, '--case', scenario.id);
    if (claim.status !== 'awaiting_native_execution') {
      const recorded = claim.result || claim;
      outcomes.push({ id: scenario.id, status: recorded.status, code: recorded.code });
      continue;
    }
    const evidenceDirectory = claim.evidence_directory;
    const responseOffset = responseLog.length;
    let status = 'passed';
    let code = 'plugin_lifecycle_verified';
    let observations;
    try { observations = await performCase(scenario, evidenceDirectory); }
    catch (error) {
      status = 'failed';
      code = 'plugin_native_assertion_failed';
      observations = error.observations || { message: error.message, stack: error.stack };
    }
    await writeFile(path.join(evidenceDirectory, 'observations.json'), JSON.stringify(observations, null, 2));
    await writeFile(path.join(evidenceDirectory, 'api-responses.json'), JSON.stringify(responseLog.slice(responseOffset), null, 2));
    const relative = path.relative(taskDirectory, evidenceDirectory).split(path.sep).join('/');
    const screenshots = (await readdir(evidenceDirectory)).filter((name) => name.endsWith('.png'));
    const result = { status, code, layer: 'frontend', evidence: [`${relative}/observations.json`, `${relative}/api-responses.json`,
      ...screenshots.map((name) => `${relative}/${name}`)] };
    const resultPath = path.join(evidenceDirectory, 'result.json');
    await writeFile(resultPath, JSON.stringify(result, null, 2));
    const recorded = await helperCall('finish-case', '--task', taskId, '--case', scenario.id, '--token', claim.ticket.token, '--result', resultPath);
    outcomes.push({ id: scenario.id, status: recorded.status, code: recorded.code, evidence: relative });
    console.log(JSON.stringify(outcomes.at(-1)));
  }
} finally {
  if (browser) await browser.close();
  await Promise.all([...processes].map(stopProcess));
  await writeFile(path.join(evidenceRoot, 'summary.json'), JSON.stringify(outcomes, null, 2));
}
if (outcomes.some((outcome) => outcome.status !== 'passed')) process.exitCode = 1;
