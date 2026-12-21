interface Plugin {
  plugin_id: string;
  version: string;
  name: Record<string, string>;
  publisher: string;
  enabled: boolean;
  managed?: boolean;
  configurable?: boolean;
  can_disable?: boolean;
  busy?: boolean;
  status: string;
  source?: string;
  rollback_version?: string | null;
  capabilities: { capability: string; operations: string[] }[];
  permissions: Record<string, boolean>;
  health?: { validation_issues?: {code: string; message?: string}[]; data?: {sdk_installed?: boolean}; ok?: boolean; code?: string; error?: { code?: string } } | null;
  error?: { code?: string; message?: string } | null;
}

interface Entry {
  plugin: Plugin;
  installed: boolean;
  releases: Plugin[];
  extension?: HTMLElement;
}

const node = <T extends keyof HTMLElementTagNameMap>(tag: T, text = "", className = "") => {
  const el = document.createElement(tag);
  el.textContent = text;
  if (className) el.className = className;
  return el;
};
const button = (text: string, onClick: () => void, className = "secondary-button") => {
  const el = node("button", text, className);
  el.type = "button";
  el.onclick = onClick;
  return el;
};
const compareVersions = (a: Plugin, b: Plugin) => b.version.localeCompare(a.version, "en", { numeric: true });
const protectedPlugin = (item: Plugin) => item.can_disable === false;
function healthOf(plugin: Plugin) {
  const issues = plugin.health?.validation_issues || [];
  if (issues.some(issue => ["sap_base_url_missing", "sap_credentials_missing"].includes(issue.code))
      || plugin.health?.data?.sdk_installed === false) return "unconfigured";
  if (plugin.status === "failed" || plugin.error) return "error";
  if (plugin.status === "degraded") return "partial";
  if (plugin.health?.ok === false) return "error";
  return plugin.health?.ok ? "normal" : "noHealth";
}
function stateOf({ plugin, installed, releases }: Entry) {
  if (!installed) return releases.length ? "available" : "unavailable";
  if (protectedPlugin(plugin)) return healthOf(plugin);
  if (plugin.busy) return "running";
  if (plugin.error || plugin.health?.ok === false || ["failed", "degraded"].includes(plugin.status)) return "error";
  return plugin.enabled ? "enabled" : "disabled";
}

export function initPluginManager(root: HTMLElement) {
  const copy = JSON.parse(root.dataset.copy!);
  const locale = root.dataset.locale!;
  const get = <T extends HTMLElement = HTMLElement>(selector: string) => root.querySelector<T>(selector)!;
  const list = get("[data-platform-plugin-list]");
  const status = get("[data-platform-plugin-status]");
  const rescan = get<HTMLButtonElement>("[data-platform-plugin-rescan]");
  const retry = get<HTMLButtonElement>("[data-retry]");
  const search = get<HTMLInputElement>("[data-plugin-search]");
  const filter = get<HTMLSelectElement>("[data-plugin-filter]");
  const mail = get("[data-plugin-manager]");
  const serviceCards = Array.from(mail.querySelectorAll<HTMLElement>("[data-service]"));
  let section = "";
  let mailRoute = "";
  const drawer = get<HTMLDialogElement>("[data-plugin-drawer]");
  const nav = get("[data-drawer-nav]");
  const extensions = new Map(Array.from(root.querySelectorAll<HTMLElement>("[data-plugin-extension]"),
    (el) => [el.dataset.pluginExtension!, el]));
  const presentations = new Map(Array.from(root.querySelectorAll<HTMLTemplateElement>("[data-presentation]"),
    (el) => [el.dataset.presentation!, el]));
  const entries = new Map<string, Entry>();
  const name = (p: Plugin) => p.name?.[locale] || p.name?.en || p.plugin_id;
  const request = async (path: string, method = "GET", body?: unknown) => {
    const response = await fetch(root.dataset.api + path, {
      method, headers: method === "GET" ? {} : { "X-SAPBA-Action": "plugin-lifecycle", "Content-Type": "application/json" },
      ...(body === undefined ? {} : { body: JSON.stringify(body) }),
    });
    const value = await response.json();
    if (!response.ok) throw new Error(value.detail?.code || (typeof value.detail === "string" ? value.detail : response.statusText));
    return value;
  };

  function showDetails({ plugin, installed, releases }: Entry) {
    const details = get("[data-plugin-details]");
    const metadata = node("dl");
    const row = (label: string, value: string) => metadata.append(node("dt", label), node("dd", value));
    if (installed) row(copy.version, plugin.version);
    if (releases.length) row(copy.availableVersion, releases.map((p) => p.version).join(", "));
    if (plugin.rollback_version) row(copy.rollbackVersion, plugin.rollback_version);
    if (plugin.publisher) row(copy.publisher, plugin.publisher);
    if (installed || releases.length) row(copy.source, plugin.source || (plugin.managed ? copy.localPackage : copy.builtIn));
    const { health } = plugin;
    if (installed) {
      row(copy.health, copy[healthOf(plugin)]);
      row(copy.status, protectedPlugin(plugin) ? copy.protected : copy.states[plugin.status] || plugin.status);
      const presentation = presentations.get(plugin.plugin_id);
      if (presentation?.dataset.description) row(copy.purpose, presentation.dataset.description);
      if (presentation?.dataset.dependency) row(copy.dependencies, presentation.dataset.dependency);
    }
    const caps = node("ul");
    for (const cap of plugin.capabilities || []) caps.append(node("li", cap.capability + " · " + cap.operations.join(", ")));
    const allowed = Object.keys(plugin.permissions || {}).filter((key) => plugin.permissions[key]);
    details.replaceChildren(metadata, node("h3", copy.capabilities), caps, node("h3", copy.permissions),
      node("p", allowed.map((key) => copy.permissionNames[key] || key).join(" · ") || copy.noPermissions));
    const diagnostic = plugin.error?.code || health?.error?.code || health?.code;
    for (const issue of health?.validation_issues || []) details.append(node("p", issue.message || issue.code));
    if (diagnostic) details.append(node("code", diagnostic));
    if (plugin.error?.message) details.append(node("p", plugin.error.message));
  }

  let currentUrl = location.href;
  let activeExtension: HTMLElement | undefined;
  let returnFocus: HTMLElement | null = null;
  let loaded = false;
  let pending = false;
  function closeDrawer() {
    activeExtension?.dispatchEvent(new Event("plugin-close"));
    activeExtension = undefined;
    if (drawer.open) {
      drawer.close();
      if (returnFocus?.isConnected) returnFocus.focus();
      else search.focus();
      returnFocus = null;
    }
  }
  function showDrawer(entry: Entry, requested: string | null) {
    const { plugin, installed, extension } = entry;
    if (activeExtension !== extension) closeDrawer();
    activeExtension = extension;
    for (const panel of extensions.values()) panel.hidden = panel !== extension;
    get("#plugin-drawer-title").textContent = name(plugin);
    get("[data-drawer-id]").textContent = plugin.plugin_id + (installed ? " · v" + plugin.version : "");
    const panels = Array.from(extension?.querySelectorAll<HTMLElement>("[data-view]") || []);
    const views = panels.filter((el) => installed || !el.hasAttribute("data-requires-install"))
      .map((el) => ({ id: el.dataset.view!, title: el.dataset.label! }));
    views.push({ id: "details", title: copy.details });
    const view = requested && views.some(({id}) => id === requested) ? requested : views[0].id;
    const refocus = nav.contains(document.activeElement);
    nav.replaceChildren(...views.map(({id, title}) => {
      const tab = button(title, () => openPlugin(plugin.plugin_id, id), "");
      tab.dataset.drawerTab = id;
      tab.setAttribute("aria-pressed", String(view === id));
      return tab;
    }));
    nav.hidden = views.length === 1;
    const details = get("[data-plugin-details]");
    details.hidden = view !== "details";
    if (!details.hidden) showDetails(entry);
    for (const panel of panels) panel.hidden = panel.dataset.view !== view;
    if (extension) {
      extension.hidden = !details.hidden;
      extension.dispatchEvent(new CustomEvent("plugin-view", { detail: { view, installed, enabled: plugin.enabled, busy: plugin.busy } }));
    }
    if (!drawer.open) {
      returnFocus = document.activeElement as HTMLElement;
      drawer.showModal();
    } else if (refocus) nav.querySelector<HTMLButtonElement>('[aria-pressed="true"]')?.focus();
    get(".plugin-drawer-body").scrollTop = 0;
  }
  function route(url: URL, mode: "push" | "restore" = "push") {
    const params = url.searchParams;
    const legacy = [...extensions].find(([, el]) => el.dataset.legacy === url.hash);
    const requested = params.get("plugin") || legacy?.[0];
    const id = loaded && requested && !entries.has(requested) ? undefined : requested;
    const target = id && entries.get(id);
    const core = target ? protectedPlugin(target.plugin) : !requested && ["core", "platform"].includes(params.get("tab") || "");
    const next = core ? "core" : "extensions";
    const leaving = activeExtension && activeExtension.dataset.pluginExtension !== id;
    if (leaving && activeExtension?.dataset.dirty && !window.confirm(copy.discard)) {
      if (mode === "restore") history.pushState(null, "", currentUrl);
      return;
    }
    if (mode === "push" && url.href !== currentUrl) history.pushState(null, "", url);
    currentUrl = url.href;
    for (const link of document.querySelectorAll<HTMLAnchorElement>("a[data-language-link]")) {
      const alternate = new URL(link.href);
      alternate.search = url.search;
      alternate.hash = url.hash;
      link.href = alternate.href;
    }
    if (!id) closeDrawer();
    if (section !== next) {
      section = next;
      search.value = "";
      filter.replaceChildren(new Option(copy.all, ""), ...(core
        ? ["normal", "partial", "unconfigured", "error", "noHealth"]
        : ["installed", "available", "enabled", "disabled", "running", "error", "unavailable", "connected", "unconfigured", "planned"]
      ).map(key => new Option(copy[key], key)));
      get("[data-core-hint]").hidden = !core;
      mail.hidden = core;
      for (const tab of root.querySelectorAll<HTMLElement>("[data-section]")) {
        tab.setAttribute("aria-pressed", String(tab.dataset.section === section));
      }
      render();
    }
    const panel = !id && !core && (params.get("tab") === "external" || params.get("capability") === "mail.v1");
    const nextMailRoute = panel ? url.search : core || id ? "hidden" : "summary";
    if (panel && serviceCards[0].hidden) {
      search.value = filter.value = "";
      render();
    }
    if (nextMailRoute !== mailRoute) {
      mailRoute = nextMailRoute;
      mail.dispatchEvent(new CustomEvent("mail-route", {detail:{core: core || Boolean(id), panel, params}}));
    }
    if (!loaded) {
      if (!pending) void reload();
      return;
    }
    if (id) {
      const entry = entries.get(id);
      if (entry) showDrawer(entry, params.get("view"));
      else { closeDrawer(); status.textContent = copy.unavailablePlugin; }
    }
  }
  function goTo(section: string, id?: string, view?: string) {
    const url = new URL(location.href);
    url.hash = "";
    url.searchParams.set("tab", section);
    url.searchParams.delete("capability");
    for (const [key, value] of [["plugin", id], ["view", view]] as const) {
      if (value) url.searchParams.set(key, value);
      else url.searchParams.delete(key);
    }
    route(url);
  }
  const openPlugin = (id: string, view: string) => goTo(section, id, view);
  const close = () => goTo(section);
  mail.addEventListener("mail-navigate", (event) => {
    const url = new URL(location.href);
    url.hash = "";
    url.searchParams.delete("plugin");
    url.searchParams.delete("view");
    url.searchParams.set("tab", "extensions");
    if ((event as CustomEvent).detail) url.searchParams.set("capability", "mail.v1");
    else url.searchParams.delete("capability");
    route(url);
  });
  get("[data-drawer-close]").onclick = close;
  drawer.addEventListener("cancel", (event) => { event.preventDefault(); close(); });
  drawer.addEventListener("click", (event) => {
    if (event.target === drawer && event.clientX < drawer.getBoundingClientRect().left) close();
  });
  window.addEventListener("beforeunload", (event) => {
    if (activeExtension?.dataset.dirty) event.preventDefault();
  });
  for (const tab of root.querySelectorAll<HTMLElement>("[data-section]")) tab.onclick = () => goTo(tab.dataset.section!);
  mail.addEventListener("mail-state", () => { if (loaded) filterServices(); });
  window.addEventListener("popstate", () => route(new URL(location.href), "restore"));
  window.addEventListener("hashchange", () => {
    if (location.href !== currentUrl) route(new URL(location.href), "restore");
  });

  function renderCard(entry: Entry) {
    const { plugin, installed, releases, extension } = entry;
    const id = plugin.plugin_id;
    const core = installed && protectedPlugin(plugin);
    const candidates = releases.filter((release) => !installed || compareVersions(release, plugin) < 0);
    const state = stateOf(entry);
    const card = node("article", "", "platform-plugin-card");
    card.dataset.platformPlugin = id;
    const heading = node("header");
    const icon = node("span", "", "plugin-symbol");
    const presentation = presentations.get(id) || presentations.get("")!;
    icon.append(presentation.content.cloneNode(true));
    const text = node("div");
    const category = core ? copy.protected : plugin.managed || !installed ? copy.optional : copy.builtIn;
    const meta = node("small", category);
    if (installed) {
      const version = node("span", plugin.version);
      version.dataset.pluginCurrentVersion = "";
      meta.append(" · v", version);
    }
    text.append(node("h2", name(plugin)), meta);
    const badge = node("span", "", "plugin-badge");
    badge.dataset.pluginState = installed ? plugin.status : state;
    badge.dataset.tone = state;
    const symbol = node("span", ({normal: "✓", partial: "◐", unconfigured: "!", noHealth: "○", enabled: "✓", disabled: "Ⅱ", available: "↓", running: "◷", error: "!", unavailable: "×"})[state]);
    symbol.setAttribute("aria-hidden", "true");
    badge.append(symbol, copy[state]);
    heading.append(icon, text, badge);
    card.append(heading, node("p", presentation.dataset.description || plugin.capabilities?.map((c) => c.capability).join(" · ") || id));
    if (installed && plugin.managed && candidates.length) card.append(node("small", copy.update + " " + candidates[0].version, "plugin-update"));
    const actions = node("footer");
    const base = "/api/plugins/" + encodeURIComponent(id);
    const blocked = Boolean(plugin.enabled || plugin.busy);
    const action = (key: string, label: string, work: () => Promise<unknown>, disabled = false) => {
      const el = button(label, () => {
        if (key === "uninstall" && !window.confirm(copy.uninstallConfirm)) return;
        void reload(work);
      });
      el.dataset.pluginAction = key;
      el.disabled = disabled || pending;
      return el;
    };
    const more = node("details", "", "plugin-more");
    const summary = node("summary", "•••", "secondary-button");
    summary.setAttribute("aria-label", copy.more);
    summary.title = copy.more;
    const menu = node("div");
    more.append(summary, menu);
    if (installed) {
      if (extension && !core) {
        const configure = button(copy.configure, () => openPlugin(id, "settings"), "secondary-button plugin-accent-button");
        configure.dataset.pluginConfigure = "";
        configure.dataset.pluginAction = "configure";
        actions.append(configure);
      }
      if (!core) {
        actions.append(action("toggle", plugin.enabled ? copy.disable : copy.enable,
          () => request(base + "/enabled", "PUT", { enabled: !plugin.enabled }), Boolean(plugin.busy && !plugin.enabled)));
      }
      (core ? actions : menu).append(action("health", copy.health, () => request(base + "/health", "POST")));
    }
    if (candidates.length && !core && (!installed || plugin.managed)) {
      const select = node("select");
      select.dataset.pluginVersion = "";
      select.setAttribute("aria-label", copy.availableVersion);
      for (const release of candidates) select.append(new Option("v" + release.version, release.version));
      const key = installed ? "upgrade" : "install";
      const install = action(key, copy[key], () => request(base + "/installation", "PUT", { action: key, version: select.value }), installed && blocked);
      if (!installed) install.classList.add("plugin-accent-button");
      (installed ? menu : actions).append(select, install);
    }
    if (installed && plugin.managed && !core) {
      if (plugin.rollback_version) {
        const rollback = action("rollback", copy.rollback + " · " + plugin.rollback_version,
          () => request(base + "/installation", "PUT", { action: "rollback", version: plugin.rollback_version }), blocked);
        rollback.dataset.pluginRollbackVersion = plugin.rollback_version;
        menu.append(rollback);
      }
      menu.append(action("uninstall", copy.uninstall, () => request(base + "/installation", "DELETE"), blocked));
      if (blocked) menu.append(node("small", plugin.busy ? copy.busy : copy.disableFirst));
    }
    const details = button(copy.details, () => openPlugin(id, "details"), "plugin-link");
    details.dataset.pluginAction = "details";
    actions.append(details);
    if (menu.childElementCount) actions.append(more);
    card.append(actions);
    return card;
  }
  function filterServices() {
    const core = section === "core";
    const query = search.value.trim().toLowerCase();
    const local = [...entries.values()].filter(e => protectedPlugin(e.plugin) === core).length;
    let count = list.childElementCount;
    for (const card of serviceCards) {
      const terms = (card.dataset.service + " " + card.querySelector("h2")?.textContent).toLowerCase();
      const selected = card.querySelector('[data-mail-toggle][aria-checked="true"]') && filter.value === "enabled";
      card.hidden = core || !terms.includes(query) || Boolean(filter.value && !selected && filter.value !== card.dataset.state);
      if (!card.hidden) count++;
    }
    const total = local + (core ? 0 : serviceCards.length);
    get('[data-count="core"]').textContent = String(core ? local : entries.size - local);
    get('[data-count="extensions"]').textContent = String((core ? entries.size - local : local) + serviceCards.length);
    get("[data-plugin-count]").textContent = count + " / " + total;
    get(".plugin-results").hidden = !query && !filter.value;
    const empty = get("[data-plugin-empty]");
    empty.hidden = !loaded || count > 0;
    empty.textContent = total ? copy.noMatch : copy.empty;
    mail.querySelector<HTMLElement>("[data-mail-panels]")!.hidden = serviceCards[0].hidden;
  }
  function render() {
    const query = search.value.trim().toLowerCase();
    const visible = [...entries.values()].filter((entry) => {
      const { plugin, installed } = entry;
      if (protectedPlugin(plugin) !== (section === "core")) return false;
      const terms = [plugin.plugin_id, ...Object.values(plugin.name || {})].join(" ").toLowerCase();
      return terms.includes(query) && (!filter.value || (filter.value === "installed" && installed) || filter.value === stateOf(entry));
    });
    list.replaceChildren(...visible.map(renderCard));
    filterServices();
  }
  function settingsPanel(plugin: Plugin) {
    const panel = node("section");
    panel.dataset.pluginExtension = plugin.plugin_id;
    const form = node("form", "", "plugin-json-form");
    form.dataset.view = "settings";
    form.dataset.label = copy.configure;
    form.dataset.requiresInstall = "";
    const info = node("p");
    info.setAttribute("role", "status");
    const area = node("textarea");
    area.setAttribute("aria-label", copy.configure + " · JSON");
    const save = node("button", locale === "zh" ? "保存配置" : "Save settings", "secondary-button");
    save.type = "submit";
    form.append(info, area, save);
    panel.append(form);
    panel.hidden = true;
    drawer.querySelector("[data-plugin-details]")!.after(panel);
    let generation = 0;
    let version = "";
    const path = "/api/plugins/" + encodeURIComponent(plugin.plugin_id) + "/configuration";
    panel.addEventListener("plugin-close", () => { generation++; delete panel.dataset.dirty; area.value = version = ""; });
    panel.addEventListener("plugin-view", async (event) => {
      const detail = (event as CustomEvent).detail;
      if (detail.view !== "settings" || !detail.installed || panel.dataset.dirty) return;
      const load = ++generation;
      area.disabled = save.disabled = true;
      info.textContent = copy.loading;
      try {
        const value = await request(path);
        if (load !== generation) return;
        version = value.version;
        area.value = JSON.stringify(value.overrides, null, 2);
        area.disabled = save.disabled = Boolean(detail.busy || detail.enabled);
        info.textContent = detail.busy ? copy.busy : detail.enabled ? copy.disableFirst : "";
      } catch { if (load === generation) info.textContent = copy.failed; }
    });
    area.oninput = () => { panel.dataset.dirty = "true"; };
    form.onsubmit = async (event) => {
      event.preventDefault();
      if (save.disabled || !version) return;
      const load = generation;
      save.disabled = area.disabled = true;
      try {
        const values = JSON.parse(area.value);
        await request(path, "PUT", {version, values});
        if (generation === load) { delete panel.dataset.dirty; info.textContent = copy.done; }
      } catch { if (generation === load) info.textContent = copy.failed; }
      finally { if (generation === load) save.disabled = area.disabled = false; }
    };
    return panel;
  }
  function setEntries(plugins: Plugin[], releases: Plugin[]) {
    entries.clear();
    for (const plugin of plugins) {
      if (plugin.configurable && plugin.managed && !protectedPlugin(plugin) && !extensions.has(plugin.plugin_id))
        extensions.set(plugin.plugin_id, settingsPanel(plugin));
      entries.set(plugin.plugin_id, { plugin, installed: true, releases: [], extension: extensions.get(plugin.plugin_id) });
    }
    for (const plugin of releases.sort(compareVersions)) {
      const id = plugin.plugin_id;
      if (!entries.has(id)) entries.set(id, { plugin, installed: false, releases: [], extension: extensions.get(id) });
      const versions = entries.get(id)!.releases;
      if (!versions.some((p) => p.version === plugin.version)) versions.push(plugin);
    }
    // Keep history reachable even if the package was removed from the local catalog.
    for (const [id, extension] of extensions) {
      if (entries.has(id) || !extension.dataset.name) continue;
      const plugin = { plugin_id: id, name: { [locale]: extension.dataset.name! }, version: "", publisher: "",
        enabled: false, status: "unavailable", capabilities: [], permissions: {} };
      entries.set(id, { plugin, installed: false, releases: [], extension });
    }
  }
  async function reload(work?: () => Promise<unknown>) {
    if (pending) return;
    pending = true;
    list.inert = true;
    rescan.disabled = true;
    retry.hidden = true;
    status.textContent = copy.loading;
    let message = "";
    try {
      if (work) {
        try { await work(); message = copy.done; }
        catch (error) { message = copy.failed + " " + String(error); }
      }
      const [plugins, releases] = await Promise.all([request("/api/plugins"), request("/api/plugins/local-releases")]);
      setEntries(plugins, releases.items);
      const errors = get("[data-platform-plugin-errors]");
      errors.replaceChildren(...(releases.errors || []).map((error: { source?: string; code?: string; error?: string }) =>
        node("li", [copy.scanErrors, error.source, error.code || error.error].filter(Boolean).join(" · "))));
      errors.hidden = !errors.childElementCount;
      loaded = true;
    } catch (error) {
      retry.hidden = false;
      message = copy.failed + " " + String(error);
    } finally {
      pending = false;
      list.inert = false;
      rescan.disabled = false;
      status.textContent = message;
      if (loaded) render();
      if (retry.hidden) route(new URL(location.href), "restore");
    }
  }
  search.oninput = filter.onchange = render;
  get("[data-plugin-clear]").onclick = () => { search.value = filter.value = ""; render(); search.focus(); };
  retry.onclick = () => void reload();
  rescan.onclick = () => void reload(() => request("/api/plugins/rescan", "POST"));
  document.addEventListener("click", (event) => {
    for (const menu of list.querySelectorAll<HTMLDetailsElement>("details[open]")) {
      if (!menu.contains(event.target as Node)) menu.open = false;
    }
  });
  list.addEventListener("keydown", (event) => {
    if (event.key !== "Escape") return;
    const menu = list.querySelector<HTMLDetailsElement>("details[open]");
    if (menu) { menu.open = false; menu.querySelector("summary")?.focus(); }
  });
  route(new URL(location.href), "restore");
}
