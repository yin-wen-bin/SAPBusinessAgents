import { useEffect, useRef, useState, type ReactNode } from "react";
import { acceptanceIcons } from "../lib/acceptanceIcons";

export type VersionBump = "patch" | "minor" | "major";

type Labels = { createVersion: string; moreManagement: string; versionType: string; confirmCreate: string;
  close: string; cancel: string; agentId: string; patch: string; minor: string; major: string };

/** Both launchers only open a local dialog. Only the explicit submit may create a draft. */
export default function AgentDetailActions({ labels: t, agentId, canCreate, disabled, onCreate, onOpenManagement, children, error, notice }: {
  labels: Labels; agentId: string; canCreate: boolean; disabled: boolean; onCreate: (bump: VersionBump) => Promise<boolean>;
  onOpenManagement: () => void; children: ReactNode; error: string; notice: string;
}) {
  const [mode, setMode] = useState<"version" | "manage" | null>(null);
  const [bump, setBump] = useState<VersionBump>("patch");
  const dialog = useRef<HTMLDialogElement>(null);
  const submitting = useRef(false);
  const trigger = useRef<HTMLButtonElement | null>(null);
  useEffect(() => {
    const el = dialog.current;
    if (!mode || !el) return;
    el.showModal();
    if (mode === "version") el.querySelector("select")?.focus();
    return () => { if (el.open) el.close(); if (trigger.current?.isConnected) trigger.current.focus(); };
  }, [mode]);

  return <div className="agent-detail-actions">
    <button type="button" disabled={disabled || !canCreate} aria-haspopup="dialog" onClick={(e) => {
      trigger.current = e.currentTarget; setBump("patch"); setMode("version");
    }}>{t.createVersion}</button>
    <button type="button" className="agent-secondary-action" aria-haspopup="dialog" onClick={(e) => {
      trigger.current = e.currentTarget; onOpenManagement(); setMode("manage");
    }}>{t.moreManagement}<img className="agent-detail-chevron down" src={acceptanceIcons["chevron-right"]} alt="" /></button>
    {mode && <dialog ref={dialog} className="agent-detail-dialog" aria-labelledby="agent-detail-dialog-title"
      onCancel={(e) => { e.preventDefault(); setMode(null); }}>
      <h2 id="agent-detail-dialog-title">{mode === "version" ? t.versionType : t.moreManagement}</h2>
      {error && <p role="alert" className="agent-alert error">{error}</p>}
      {notice && <p role="status" className="agent-alert">{notice}</p>}
      {mode === "version" ? <form onSubmit={async (e) => {
        e.preventDefault();
        if (disabled || !canCreate || submitting.current) return;
        submitting.current = true;
        try { if (await onCreate(bump)) setMode(null); } finally { submitting.current = false; }
      }}>
        <select aria-label={t.versionType} value={bump} disabled={disabled || !canCreate}
          onChange={(e) => setBump(e.currentTarget.value as VersionBump)}>
          {(["patch", "minor", "major"] as const).map(key => <option key={key} value={key}>{t[key]}</option>)}
        </select>
        <footer><button type="button" className="agent-secondary-action" onClick={() => setMode(null)}>{t.cancel}</button>
          <button type="submit" disabled={disabled || !canCreate}>{t.confirmCreate}</button></footer>
      </form> : <>
        <p className="agent-detail-id">{t.agentId} <code>{agentId}</code></p>
        <fieldset className="agent-detail-gate" disabled={disabled}>{children}</fieldset>
        <footer><button type="button" className="agent-secondary-action" onClick={() => setMode(null)}>{t.close}</button></footer>
      </>}
    </dialog>}
  </div>;
}
