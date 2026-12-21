// Offline browser regression. The built page uses deterministic API fixtures.
import assert from "node:assert/strict";
import { mkdir, readFile, writeFile } from "node:fs/promises";
import { createRequire } from "node:module";
import path from "node:path";

const { chromium } = createRequire(import.meta.url)(process.env.SAPBA_PLAYWRIGHT_MODULE || "playwright");
const dist = path.resolve(process.env.SAPBA_BROWSER_DIST || "dist");
const output = path.resolve(process.env.SAPBA_BROWSER_REPORT || "../.local-data/plugin-management/browser");
await mkdir(output, { recursive: true });
const browser = await chromium.launch({ headless: true, channel: "msedge" });
const results = [];
try {
  for (const locale of ["zh", "en"]) for (const width of [1440, 768, 678, 390]) {
    const context = await browser.newContext({ viewport: { width, height: 1000 } });
    const page = await context.newPage();
    const errors = [];
    page.on("pageerror", (error) => errors.push(error.message));
    page.on("dialog", (dialog) => dialog.accept());
    await page.addInitScript(() => {
      const core = { plugin_id: "embedded-sap-odata", version: "2.0.0", name: { zh: "内嵌 SAP 只读连接器", en: "Embedded SAP Read-only Provider" },
        publisher: "SAPBusinessAgents", enabled: true, status: "ready", managed: false, can_disable: false,
        capabilities: [{ capability: "sap_read.v2", operations: ["health"] }], permissions: { sap_read: true }, health: { ok: true } };
      const definition = { plugin_id: "fixture-display", name: { zh: "显示样例", en: "Example display" },
        publisher: "SAPBusinessAgents", capabilities: [{ capability: "display.v1", operations: ["render"] }], permissions: { sap_read: true }, managed: true, configurable: true };
      const state = { installed: false, enabled: false, version: "1.0.0", rollback: null, busy: false, failNext: null, calls: [],
        settings: { mode: "compact" } };
      window.pluginFixture = state;
      const plugin = () => ({ ...definition, installed: true, enabled: state.enabled, version: state.version,
        rollback_version: state.rollback, status: state.enabled ? "ready" : "disabled", busy: state.busy, health: { ok: true }, can_disable: true });
      window.fetch = async (url, options = {}) => {
        const endpoint = new URL(url, location.href).pathname;
        const method = options.method || "GET";
        const body = options.body ? JSON.parse(options.body) : undefined;
        let value;
        if (method !== "GET") {
          state.calls.push({ endpoint, method, body, headers: options.headers });
          if (state.failNext && endpoint.endsWith("/installation")) {
            const code = state.failNext;
            state.failNext = null;
            return new Response(JSON.stringify({ detail: { code } }), { status: 409 });
          }
          if (endpoint.endsWith("/installation")) {
            if (method === "DELETE") { state.installed = false; state.enabled = false; }
            else {
              if (body.action === "upgrade" || body.action === "rollback") state.rollback = state.version;
              state.installed = true;
              state.version = body.version;
            }
            value = state.installed ? plugin() : { plugin_id: "fixture-display", installed: false };
          } else if (endpoint.endsWith("/fixture-display/enabled")) {
            state.enabled = body.enabled;
            value = plugin();
          } else if (endpoint.endsWith("/fixture-display/configuration")) {
            state.settings = body.values;
            value = { values: state.settings };
          } else if (endpoint.endsWith("/health")) value = { plugin: plugin(), health: { ok: true } };
          else if (endpoint.endsWith("/verify")) value = { ok: true };
          else if (endpoint.endsWith("/rescan")) value = { items: [core, ...(state.installed ? [plugin()] : [])], errors: [] };
          else throw new Error(`Unexpected fixture mutation ${method} ${endpoint}`);
        } else if (endpoint === "/api/plugins") value = [core, ...(state.installed ? [plugin()] : [])];
        else if (endpoint === "/api/plugins/local-releases") value = { items: ["1.0.0", "1.1.0"].map((version) => ({ ...definition, version })), errors: [] };
        else if (endpoint.endsWith("/fixture-display/configuration")) {
          if (!state.installed) throw new Error("Settings requested for an uninstalled plugin");
          value = { version: state.version, values: state.settings, overrides: state.settings };
        }

        else value = { items: [], next_offset: null };
        return new Response(JSON.stringify(value), { status: 200, headers: { "Content-Type": "application/json" } });
      };
    });
    await page.route("**/*", async (route) => {
      const url = new URL(route.request().url());
      if (url.origin !== "http://127.0.0.1:4339") return route.abort();
      const relative = url.pathname.replace(/^\/SAPBusinessAgents\//, "/");
      const file = path.resolve(dist, (relative.endsWith("/") ? relative + "index.html" : relative).replace(/^\//, ""));
      if (!file.startsWith(dist + path.sep)) return route.abort();
      try {
        const type = file.endsWith(".html") ? "text/html" : file.endsWith(".css") ? "text/css" : file.endsWith(".woff2") ? "font/woff2" : "text/javascript";
        return route.fulfill({ body: await readFile(file), contentType: type });
      } catch { return route.abort(); }
    });
    await page.goto(`http://127.0.0.1:4339/${locale}/plugins/`);
    const card = page.locator('[data-platform-plugin="fixture-display"]');
    const action = (name) => card.locator(`[data-plugin-action="${name}"]`);
    await action("install").waitFor();
    assert.equal(await page.locator('[data-platform-plugin="embedded-sap-odata"] [data-plugin-action="toggle"]').count(), 0);

    assert.equal(await page.evaluate(() => window.pluginFixture.calls.length), 0);
    await card.locator("[data-plugin-version]").selectOption("1.0.0");
    await action("install").click();
    await action("toggle").waitFor();
    assert.equal(await action("install").count(),0);
    assert.equal(await card.count(),1);


    await action("toggle").click();
    await page.waitForFunction(() => document.querySelector('[data-platform-plugin="fixture-display"] [data-plugin-state]')?.dataset.pluginState === "ready");
    assert.equal(await action("upgrade").isDisabled(), true);
    assert.equal(await action("uninstall").isDisabled(), true);

    await card.locator(".plugin-more summary").click();
    await action("health").click();
    await page.waitForFunction(() => window.pluginFixture.calls.some((call) => call.endpoint.endsWith("/health")));
    await page.waitForFunction(() => !document.querySelector('[data-platform-plugin="fixture-display"] [data-plugin-action="toggle"]').disabled);
    await action("toggle").click();
    await page.waitForFunction(() => document.querySelector('[data-platform-plugin="fixture-display"] [data-plugin-state]')?.dataset.pluginState === "disabled");
    await card.locator(".plugin-more summary").click();
    await action("upgrade").click();
    await page.waitForFunction(() => document.querySelector('[data-platform-plugin="fixture-display"] [data-plugin-current-version]')?.textContent === "1.1.0");
    await card.locator(".plugin-more summary").click();
    await action("rollback").click();
    await page.waitForFunction(() => document.querySelector('[data-platform-plugin="fixture-display"] [data-plugin-current-version]')?.textContent === "1.0.0");
    const togglesBeforeSave = await page.evaluate(() => window.pluginFixture.calls.filter((call) => call.endpoint.endsWith("/enabled")).length);
    await action("configure").press("Enter");
    await page.locator("[data-plugin-drawer] textarea").fill('{"mode":"detailed"}');
    await page.locator("[data-plugin-drawer] form button").click();
    await page.waitForFunction(() => window.pluginFixture.settings.mode === "detailed" && !document.querySelector(".plugin-json-form button").disabled);
    await page.keyboard.press("Escape");
    await page.locator("[data-plugin-drawer]").waitFor({state:"hidden"});
    assert.equal(await page.evaluate(() => window.pluginFixture.calls.filter((call) => call.endpoint.endsWith("/enabled")).length), togglesBeforeSave);
    assert.equal(await page.evaluate(() => window.pluginFixture.enabled), false);
    await page.evaluate(() => { window.pluginFixture.busy = true; });
    await page.locator("[data-platform-plugin-rescan]").click();
    await page.waitForFunction(() => document.querySelector('[data-platform-plugin="fixture-display"] [data-plugin-action="uninstall"]').disabled);
    await page.evaluate(() => { window.pluginFixture.busy = false; });
    await page.locator("[data-platform-plugin-rescan]").click();
    await page.waitForFunction(() => !document.querySelector('[data-platform-plugin="fixture-display"] [data-plugin-action="uninstall"]').disabled);
    await page.evaluate(() => { window.pluginFixture.failNext = "plugin_busy"; });
    await card.locator(".plugin-more summary").click();
    await action("uninstall").click();
    await page.waitForFunction(() => document.querySelector("[data-platform-plugin-status]").textContent.includes("plugin_busy"));
    assert.equal(await page.evaluate(() => window.pluginFixture.installed), true);
    await page.screenshot({ path: path.join(output, `${locale}-${width}-error.png`), fullPage: true });
    await card.locator(".plugin-more summary").click();
    await action("uninstall").click();
    await action("install").waitFor();



    assert.equal(await page.evaluate(() => window.pluginFixture.settings.mode), "detailed");
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth), false);
    const calls = await page.evaluate(() => window.pluginFixture.calls);
    assert(calls.every((call) => call.headers["X-SAPBA-Action"] === "plugin-lifecycle"));
    assert.deepEqual(errors, []);
    await page.screenshot({ path: path.join(output, `${locale}-${width}-complete.png`), fullPage: true });
    results.push({ locale, width, status: "passed", mode: "offline", assertions: "lifecycle controls, core protection, retained preferences, settings preserve enabled state, busy and error recovery", mutation_count: calls.length });
    await context.close();
  }
} finally {
  await browser.close();
  await writeFile(path.join(output, "results.json"), JSON.stringify({ mode: "offline", results }, null, 2));
}
console.log(JSON.stringify({ mode: "offline", passed: results.length }));
