/** View-only navigation. Never owns or infers Runtime execution permission. */
type Runtime = {
  provider_id: string;
  name?: Record<string, string>;
  provider_implemented?: boolean;
  platform_supported?: boolean;
  current_version?: string;
  service_site?: string;
  enabled?: boolean | null;
  default_model_id?: string;
  display_status?: { last_confirmed_enabled?: boolean };
  authentication?: { operation?: { status?: string }; failure_code?: string };
};
export function runtimeGroups(items: Runtime[], currentDefault: string | null, previous = new Map<string, boolean>()) {
  return items.map(item => {
    const knownOther = item.provider_implemented === false || item.platform_supported === false;
    const knownMain = item.provider_implemented === true && item.platform_supported === true;
    const main = item.provider_id === currentDefault || (knownOther ? false : knownMain ? true : previous.get(item.provider_id) ?? true);
    previous.set(item.provider_id, main);
    return { item, main };
  });
}
export function initializeSettingsNavigation() {
  const found = document.querySelector<HTMLElement>("[data-settings-shell]");
  if (!found) return;
  const shell: HTMLElement = found;
  const zh = shell.dataset.locale === "zh";
  const text = (cn: string, en: string) => zh ? cn : en;
  const list = shell.querySelector<HTMLElement>("[data-runtime-list]")!;
  const others = shell.querySelector<HTMLElement>("[data-other-runtimes]")!;
  const previous = new Map<string, boolean>();
  let items: Runtime[] = [], currentDefault: string | null = null;
  let active = new URL(location.href).searchParams.get("provider") || "";
  const getSection = (key: string | null) => key === "mail" || key === "history" ? key : "runtime";
  let section: string = getSection(new URL(location.href).searchParams.get("section"));
  let collapsed = history.state?.settingsCollapsed === true;
  const rows = new Map<string, HTMLElement>();
  const names = new Map([["workbuddy", "WorkBuddy"], ["codex", "Codex"]]);
  function updateRow(item: Runtime, row: HTMLElement) {
    const id = item.provider_id;
    const panel = row.querySelector<HTMLElement>("[data-provider-panel]")!;
    const open = id === active && !collapsed;
    const auth = item.authentication;
    const last = item.display_status?.last_confirmed_enabled;
    const status = item.enabled === true ? text("已启用", "Enabled") : item.enabled === false
      ? text("已停用", "Disabled") : last === true ? text("上次已启用，待核对", "Last enabled, pending verification")
      : last === false ? text("上次已停用，待核对", "Last disabled, pending verification")
      : text("启用状态待核对", "Enablement pending");
    const site = item.service_site === "china" ? text("国内站", "China") :
      item.service_site === "international" ? text("国际站", "International") : "";
    const operation = auth?.operation?.status;
    const activity = panel.dataset.updateActivity || panel.dataset.activity ||
      (operation && ["queued", "running", "waiting_authentication", "cancelling", "cleanup_pending"].includes(operation)
        ? text("操作进行中", "Operation in progress") : auth?.failure_code ? text("需处理", "Needs attention")
        : panel.dataset.dirty === "true" && !open ? text("有未保存的更改", "Unsaved changes") : "");
    const unavailable = item.provider_implemented === false ? text("尚未接入", "Not integrated")
      : item.platform_supported === false ? text("当前平台不支持", "Platform unsupported") : "";
    const label = names.get(id) || item.name?.[zh ? "zh" : "en"] || item.name?.en || id;
    function write(selector: string, value: string) {
      const node = row.querySelector<HTMLElement>(selector)!;
      if (node.textContent !== value) node.textContent = value;
      return node;
    }
    write("[data-runtime-name]", label);
    write("[data-runtime-status]", unavailable || [status, site, panel.dataset.login].filter(Boolean).join(" · "));
    write(".environment-model strong", item.default_model_id || text("尚未设置", "Not set"));
    write(".environment-meta", panel.dataset.effort || (item.current_version ? "SDK " + item.current_version : text("版本待核对", "Version pending")));
    write(".environment-activity", activity).hidden = !activity;
    row.querySelector<HTMLElement>(".environment-state svg")!.toggleAttribute("hidden", !!unavailable || item.enabled !== true || panel.dataset.authenticated !== "true");
    row.querySelector<HTMLElement>(".environment-default")!.hidden = id !== currentDefault;
    const expand = row.querySelector<HTMLButtonElement>("[data-expand]")!;
    expand.hidden = open;
    expand.setAttribute("aria-label", text("展开设置", "Edit settings") + " · " + label);
    expand.setAttribute("aria-expanded", String(open));
    row.querySelector<HTMLElement>("[data-reread]")!.hidden = !open || !!unavailable;
    row.classList.toggle("is-expanded", open);
    row.classList.toggle("is-unavailable", !!unavailable);
    const toggle = row.querySelector<HTMLButtonElement>("[data-runtime-tab]")!;
    toggle.setAttribute("aria-expanded", String(open));
    toggle.setAttribute("aria-controls", panel.id);
    panel.hidden = !open;
  }
  function updateURL(push = false) {
    const url = new URL(location.href); url.searchParams.set("section", section);
    if (active) url.searchParams.set("provider", active); else url.searchParams.delete("provider");
    if (url.href !== location.href || Boolean(history.state?.settingsCollapsed) !== collapsed)
      history[push ? "pushState" : "replaceState"]({...history.state, settingsCollapsed: collapsed}, "", url);
    document.querySelectorAll<HTMLAnchorElement>("[data-language-link]").forEach(link => {
      const alternate = new URL(link.href); alternate.search = url.search; link.href = alternate.href;
    });
    shell.querySelectorAll<HTMLAnchorElement>("[data-settings-section]").forEach(link => {
      const target = new URL(url); target.searchParams.set("section", link.dataset.settingsSection!); link.href = target.href;
    });
  }
  function requestRead(manual = false) {
    if (!collapsed && section === "runtime" && active)
      document.dispatchEvent(new CustomEvent("sapba:settings-read", {detail: {provider: active, manual}}));
  }
  function display() {
    const grouped = runtimeGroups(items, currentDefault, previous);
    if (items.length && !items.some(item => item.provider_id === active)) {
      active = items.find(item => item.provider_id === currentDefault)?.provider_id || grouped.find(entry => entry.main)?.item.provider_id || items[0].provider_id;
    }
    updateURL();
    shell.querySelectorAll<HTMLElement>("[data-settings-pane]").forEach(pane => { pane.hidden = pane.dataset.settingsPane !== section; });
    shell.querySelectorAll<HTMLElement>("[data-settings-section]").forEach(link => {
      if (link.dataset.settingsSection === section) link.setAttribute("aria-current", "page");
      else link.removeAttribute("aria-current");
    });
    for (const row of rows.values()) row.hidden = !items.some(item => item.provider_id === row.dataset.environment);
    for (const {item, main} of grouped) {
      const row = rows.get(item.provider_id);
      if (!row) continue;
      const parent = main ? list : others;
      if (parent !== row.parentElement) parent.append(row);
      updateRow(item, row);
    }
    const details = others.closest("details")!;
    details.hidden = !grouped.some(entry => !entry.main);
    if (!collapsed && grouped.some(entry => !entry.main && entry.item.provider_id === active)) details.open = true;
    document.dispatchEvent(new CustomEvent("sapba:settings-select", {detail: {provider: active, section, collapsed}}));
  }
  for (const group of [list, others]) {
    group.addEventListener("click", event => {
      const button = (event.target as Element).closest<HTMLButtonElement>("[data-expand],[data-runtime-tab],[data-reread]");
      if (!button) return;
      if (button.hasAttribute("data-reread")) { requestRead(true); return; }
      const row = button.closest<HTMLElement>("[data-environment]")!;
      const id = row.dataset.environment!;
      collapsed = id === active && !collapsed;
      active = id;
      updateURL(true); display(); requestRead();
      const toggle = row.querySelector<HTMLButtonElement>("[data-runtime-tab]")!;
      if (button.hidden) toggle.focus({preventScroll:true});
      if (!collapsed && (row.getBoundingClientRect().top < 0 || row.getBoundingClientRect().top > innerHeight / 2))
        row.scrollIntoView({block:"start"});
    });
    group.addEventListener("keydown", event => {
      if (!["ArrowDown", "ArrowUp", "ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
      const buttons = [...group.querySelectorAll<HTMLButtonElement>("[data-environment]:not([hidden]) [data-runtime-tab]")];
      const index = buttons.indexOf(event.target as HTMLButtonElement);
      if (index < 0) return;
      const direction = ["ArrowDown","ArrowRight"].includes(event.key) ? 1 : -1;
      const next = event.key === "Home" ? 0 : event.key === "End" ? buttons.length - 1 : (index + direction + buttons.length) % buttons.length;
      event.preventDefault(); buttons[next].focus();
    });
  }
  shell.querySelectorAll<HTMLAnchorElement>("[data-settings-section]").forEach(link => link.addEventListener("click", event => {
    if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
    event.preventDefault(); section = link.dataset.settingsSection!; updateURL(true); display(); requestRead();
  }));
  window.addEventListener("popstate", () => { collapsed = history.state?.settingsCollapsed === true; const params = new URL(location.href).searchParams; active = params.get("provider") || ""; section = getSection(params.get("section")); display(); requestRead(); });
  document.addEventListener("sapba:settings-state", ((event: CustomEvent) => {
    for (const row of shell.querySelectorAll<HTMLElement>("[data-environment]")) rows.set(row.dataset.environment!, row);
    items = event.detail.items; currentDefault = event.detail.defaultProviderId; display(); }) as EventListener);
  document.addEventListener("sapba:settings-activity", () => {
    for (const item of items) {
      const row = rows.get(item.provider_id);
      if (row) updateRow(item, row);
    }
  });
  display(); document.dispatchEvent(new CustomEvent("sapba:settings-request-state"));
}
