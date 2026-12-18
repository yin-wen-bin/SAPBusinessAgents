export type ResourceState = {
  data: any[]; loading: boolean; loaded: boolean; error: string; updatedAt: number | null;
};

/** Fold only at a sentence boundary; both parts are slices of the saved description. */
export function detailDescription(text: string, locale: "zh" | "en"): [string, string] {
  if (!text || typeof Intl.Segmenter !== "function") return [text, ""];
  const first = new Intl.Segmenter(locale, { granularity: "sentence" }).segment(text).containing(0);
  if (!first) return [text, ""];
  const rest = text.slice(first.segment.length);
  return rest.trim() ? [first.segment, rest] : [text, ""];
}

/** An explicitly authored "Label: text" may be styled as a heading; never infer one from the prose. */
export function authoredDetailLabel(text: string): [string, string] {
  const match = /^([\p{L}][\p{L}\p{M} \t-]{0,27}(?:：|:(?=\s)))([\s\S]+)$/u.exec(text);
  return match && match[2].trim() ? [match[1], match[2]] : ["", text];
}

export class ListResource {
  state: ResourceState = { data: [], loading: false, loaded: false, error: "", updatedAt: null };
  private generation = 0;
  private controller?: AbortController;
  private pending?: Promise<void>;
  private fetcher: (signal: AbortSignal) => Promise<any[]>;
  private changed: (state: ResourceState) => void;
  private timeoutMs: number;
  constructor(fetcher: (signal: AbortSignal) => Promise<any[]>, changed: (state: ResourceState) => void,
    options: { timeoutMs?: number } = {}) {
    this.fetcher = fetcher; this.changed = changed;
    this.timeoutMs = Number.isFinite(options.timeoutMs) && Number(options.timeoutMs) > 0 ? Number(options.timeoutMs) : 15000;
  }
  refresh(force = false): Promise<void> {
    if (this.pending && !force) return this.pending;
    this.controller?.abort();
    const generation = ++this.generation;
    const controller = new AbortController();
    this.controller = controller;
    const signal = controller.signal;
    this.state = { ...this.state, loading: true };
    this.changed(this.state);
    const task = async () => {
      let timer: ReturnType<typeof setTimeout> | undefined;
      let aborted: (() => void) | undefined;
      try {
        if (signal.aborted) return;
        const cancellation = new Promise<never>((_, reject) => {
          aborted = () => reject(new Error("List request cancelled"));
          signal.addEventListener("abort", aborted, { once: true });
        });
        const timeout = new Promise<never>((_, reject) => {
          timer = setTimeout(() => {
            reject(new Error("List request timed out. Retry."));
            controller.abort();
          }, this.timeoutMs);
        });
        const data = await Promise.race([this.fetcher(signal), cancellation, timeout]);
        if (!Array.isArray(data)) throw new Error("Invalid list response");
        if (generation !== this.generation) return;
        this.state = { data, loading: false, loaded: true, error: "", updatedAt: Date.now() };
      } catch (error: any) {
        if (generation !== this.generation) return;
        this.state = { ...this.state, loading: false, error: error?.message || "Load failed" };
      } finally {
        clearTimeout(timer);
        if (aborted) signal.removeEventListener("abort", aborted);
        if (generation === this.generation) {
          this.pending = undefined;
          this.changed(this.state);
        }
      }
    };
    // Keep the pending handle set even for a synchronous fetcher failure.
    this.pending = Promise.resolve().then(task);
    return this.pending;
  }
  dispose() {
    ++this.generation;
    this.controller?.abort();
    this.pending = undefined;
    this.state = { ...this.state, loading: false };
  }
}

export function acceptanceState(item: any): string {
  if (item.sync_error) return "UNRECORDED";
  const verdict = String(item.validation?.verdict || "").toUpperCase();
  if (verdict === "PENDING" || item.validation?.status === "running") return "PENDING";
  return ["PASS", "PARTIAL", "BLOCKED", "FAIL", "INCONCLUSIVE", "NOT_TESTED"].includes(verdict) ? verdict : "UNRECORDED";
}

export function managementRows(catalog: any[], drafts: any[], locale: string) {
  const local = (value: any) => String(value?.[locale] || value?.zh || value?.en || value || "");
  return [
    ...catalog.map((item) => ({ ...item, kind: "agent", rowKey: `agent:${item.id}`, state: item.publication_evidence === "legacy_runnable" && item.lifecycle?.state === "active" ? "legacy_runnable" : item.publication_evidence === "template" ? "template" : item.publication_evidence === "needs_review" ? "publication_needs_review" : item.lifecycle?.state || "unknown" })),
    ...drafts.map((item) => ({ ...item, kind: "draft", rowKey: `draft:${item.draft_id}`, state: "unpublished" })),
  ].map((item) => ({ ...item, acceptance: acceptanceState(item) })).sort((a, b) =>
    String(a.module || "").localeCompare(String(b.module || "")) ||
    local(a.title).localeCompare(local(b.title), locale) ||
    Number(a.kind === "draft") - Number(b.kind === "draft") ||
    (a.kind === "draft" ? String(b.updated_at || "").localeCompare(String(a.updated_at || "")) : 0) ||
    a.rowKey.localeCompare(b.rowKey)
  );
}

export function filterManagementRows(rows: any[], filters: { module: string; state: string; acceptance: string }) {
  return rows.filter((item) =>
    (!filters.module || (item.module || "unknown") === filters.module) &&
    (!filters.state || item.state === filters.state || (filters.state === "active" && item.state === "legacy_runnable")) &&
    (!filters.acceptance || item.acceptance === filters.acceptance)
  );
}

export function pollingDelay(failures: number): number { return Math.min(30000, 5000 * 2 ** failures); }
