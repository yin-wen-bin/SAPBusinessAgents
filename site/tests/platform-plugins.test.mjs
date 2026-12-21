import test from "node:test";
import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import path from "node:path";

test("plugin pages expose platform management with mail and without review services", async () => {
  for (const locale of ["zh", "en"]) {
    const html = await readFile(path.join(process.env.SAPBA_BROWSER_DIST || "dist", locale, "plugins", "index.html"), "utf8");
    assert.match(html, /data-platform-plugins/);
    assert.match(html, /data-section="extensions" aria-pressed="true"/);
    assert.match(html, /data-section="core" aria-pressed="false"/);
    assert.match(html, /<dialog[^>]*data-plugin-drawer/);
    assert.doesNotMatch(html, /quality-eval|data-quality-|quality-title|data-plugin-advanced/);
    assert.match(html, /data-mail-manage/);
    assert.doesNotMatch(html, /data-mail-advanced|id="mail-advanced"|mailOperationsForTool/);
    assert.match(html, /data-custom-mail/);
    assert.match(html, /data-mail-app[^>]*aria-describedby="mail-service-status"[^>]*disabled/);
    assert.match(html, /id="mail-service-status"[^>]*role="status"/);
    assert.match(html, /data-retry-catalog/);
    assert.match(html, /data-more-apps[^>]*hidden/);
    assert.match(html, /connections\?capability=mail\.v1/);
    assert.match(html, /data-core-hint/);
    assert.match(html, /data-platform-plugin-list/);
    assert.match(html, /data-plugin-manager/);
    assert.doesNotMatch(html, /<option value="off">/);
    assert.match(html, locale === "zh" ? /系统核心插件/ : /System core plugins/);
  }
});
