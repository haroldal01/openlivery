"use client";

import { FormEvent, useCallback, useEffect, useRef, useState } from "react";
import { ArrowUpRight, CheckCircle2, ChevronLeft, ChevronRight, Info, LoaderCircle, MessageCircle, RefreshCw, Smartphone } from "lucide-react";
import { api, messageFrom } from "@/lib/api";
import { useLanguage, type I18nKey } from "@/lib/i18n";
import { Alert } from "@/components/ui";
import type { WhatsAppCloudChannel } from "@/types";
import { accountName, whatsappCloudState, whatsappCloudStatusLabel } from "@/lib/channels";
import styles from "./kapso-connection.module.css";

type AgentChoice = { id: string; name: string };
type KapsoNumber = { phone_number_id: string; display_phone_number: string | null; display_name: string | null; status: string | null; linked: boolean };
type KapsoNumbers = { data: KapsoNumber[]; next_page: number | null };
export function KapsoConnection({ base, agents, channels, onRefresh, agency = false, canManage = true }: {
  base: string; agents: AgentChoice[]; channels: WhatsAppCloudChannel[]; onRefresh: () => Promise<unknown>; agency?: boolean; canManage?: boolean;
}) {
  const { t } = useLanguage();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [mode, setMode] = useState<"setup" | "existing">("setup");
  const [numbers, setNumbers] = useState<KapsoNumbers | null>(null);
  const [page, setPage] = useState(1);
  const [phone, setPhone] = useState("");
  const heading = useRef<HTMLHeadingElement>(null);
  const checked = useRef(false);
  const [confirming, setConfirming] = useState(false);
  const lines = channels.filter((line) => line.provider === "kapso");
  const availableNumbers = numbers?.data.filter((number) =>
    !number.linked && !channels.some((line) => line.phone_number_id === number.phone_number_id),
  ) ?? [];
  const canImport = agents.length > 0 && availableNumbers.some((number) => number.phone_number_id === phone);
  useEffect(() => {
    heading.current?.focus();
  }, []);
  const lineName = (line: WhatsAppCloudChannel, index: number) =>
    accountName(line, t("clients.whatsappCloud.numberFallback", { n: index + 1 }));
  const verify = useCallback(async (id: string, returned = false) => {
    setBusy(true); setError(""); setConfirming(returned);
    try {
      await api(`${base}/kapso/channels/${id}/refresh`, { method: "POST" });
      await onRefresh();
    } catch (err) { setError(messageFrom(err)); } finally { setBusy(false); setConfirming(false); }
  }, [base, onRefresh]);
  useEffect(() => {
    if (!canManage || checked.current) return;
    const query = new URLSearchParams(window.location.search);
    const setupId = query.get("setup_link_id");
    const returnLine = query.get("kapso_line");
    const line = channels.find((item) => item.id === returnLine && item.kapso_setup_link_id === setupId);
    if (!setupId || !line) return;
    checked.current = true;
    const failed = query.get("kapso_return") === "failure" || query.has("error_code");
    void verify(line.id, !failed).then(() => { if (failed) setError(t("crm.setupFailure")); });
  }, [canManage, channels, verify, t]);
  async function openSetup(payload: Record<string, FormDataEntryValue | null>) {
    setBusy(true); setError("");
    try {
      const result = await api<{ url: string }>(`${base}/kapso/setup-link`, { method: "POST", body: JSON.stringify(payload) });
      window.location.assign(result.url);
    } catch (err) { setError(messageFrom(err)); setBusy(false); }
  }
  function connect(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    void openSetup(Object.fromEntries(new FormData(event.currentTarget)));
  }
  async function loadNumbers(nextPage = 1) {
    setBusy(true); setError(""); setNotice(""); setPhone("");
    try {
      const result = await api<KapsoNumbers>(`${base}/kapso/phone-numbers?page=${nextPage}`);
      setNumbers(result); setPage(nextPage);
    } catch (err) { setNumbers(null); setError(messageFrom(err)); }
    finally { setBusy(false); }
  }
  async function importNumber(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy || !canImport) return;
    setBusy(true); setError(""); setNotice("");
    const data = new FormData(event.currentTarget);
    try {
      const saved = await api<WhatsAppCloudChannel>(`${base}/kapso/import`, { method: "POST", body: JSON.stringify({
        phone_number_id: phone, agent_id: data.get("agent_id"), label: data.get("label"),
      }) });
      setPhone("");
      setNumbers((current) => current && { ...current, data: current.data.filter((number) => number.phone_number_id !== phone) });
      await onRefresh();
      setNotice(t(saved.status === "connected" && saved.kapso_webhook_id ? "crm.imported" : "crm.importedPending"));
    } catch (err) {
      setError(messageFrom(err));
      // A saved line remains visible if webhook registration needs a retry.
      await onRefresh().catch(() => undefined);
    } finally { setBusy(false); }
  }
  return <section className={`crm-panel ${styles.panel}`} aria-busy={busy}>
    <header className={styles.header}>
      <span className={styles.mark}><MessageCircle size={25} aria-hidden="true" /></span>
      <div><span className={styles.eyebrow}>Kapso · WhatsApp Business</span><h2 ref={heading} tabIndex={-1}>{t("crm.connect")}</h2><p>{t("crm.connectHint")}</p></div>
    </header>
    <div className={styles.feedback} aria-live="polite" aria-atomic="true">
      {busy && <p className={styles.working}><LoaderCircle size={16} className="spin" aria-hidden="true" />{t(confirming ? "crm.confirming" : "crm.connectionWorking")}</p>}
      {notice && <Alert type="success">{notice}</Alert>}
    </div>
    {error && <div role="alert"><Alert>{error}</Alert></div>}
    {lines.length > 0 && <div className={styles.lines}>
      <h3>{t("crm.yourNumbers")}</h3>
      {lines.map((line, index) => {
        const state = whatsappCloudState(line);
        const association = line.kapso_issue === "association";
        const canResume = line.kapso_connection_type && (!line.phone_number_id || association);
        const resume = () => openSetup({ channel_id: line.id, agent_id: line.agent_id, connection_type: line.kapso_connection_type });
        return <article key={line.id} className={styles.line}>
        <div className={styles.lineHeading}>
          <span className={styles.phoneIcon}><Smartphone size={20} aria-hidden="true" /></span>
          <div><strong>{lineName(line, index)}</strong><small>{line.phone_number || "—"}{line.coexistence ? " · WhatsApp Business" : ""}</small></div>
          <span className={`${styles.status} ${state === "connected" ? styles.connected : styles.pending}`}>{state === "connected" && <CheckCircle2 size={13} aria-hidden="true" />}{whatsappCloudStatusLabel(state, t, line)}</span>
        </div>
        <div className={styles.lineDetails}>
          <span className={`${styles.status} ${line.kapso_webhook_id ? styles.connected : styles.pending}`}>{line.kapso_webhook_id && <CheckCircle2 size={13} aria-hidden="true" />}{t(line.kapso_webhook_id ? "crm.webhookReady" : "crm.webhookPending")}</span>
          {!line.kapso_connection_type && <small>{t("crm.fundingLabel")}: {t(`crm.funding.${["funded", "pending", "not_funded", "revoked"].includes(line.kapso_funding?.status || "") ? line.kapso_funding.status : "unknown"}` as I18nKey)}</small>}
          {canManage && <button type="button" className="button secondary" disabled={busy} onClick={() => verify(line.id)}><RefreshCw size={15} aria-hidden="true" /> {t("crm.verify")}</button>}
          {canManage && canResume && <button type="button" className="button secondary" disabled={busy} onClick={resume}>
            {t(association && line.phone_number_id ? "crm.reconnect" : line.kapso_setup_expired || line.kapso_issue === "setup_failed" ? "crm.renewSetup" : "crm.resumeSetup")}
          </button>}
          {association && <a className="button secondary" href="https://app.kapso.ai" target="_blank" rel="noreferrer">{t("crm.openKapso")}</a>}
          {line.kapso_issue === "billing" && <a className="button secondary" href="https://business.facebook.com/wa/manage/" target="_blank" rel="noreferrer">{t("crm.metaBilling")}</a>}
        </div>
        {association ? <p>{t("crm.reviewAssociation")}</p>
          : line.kapso_issue === "billing" ? <p>{t("crm.reviewBilling")}</p>
          : line.kapso_connection_type && state === "pending" ? <p>{t("crm.awaitingMeta")}</p>
          : line.kapso_connection_type && state === "connected" && !line.kapso_delivery_at ? <p>{t("crm.testDelivery")}</p> : null}
        {line.last_error && <Alert>{line.last_error}</Alert>}
      </article>; })}
    </div>}
    {canManage && <div className={styles.layout}>
      <div className={styles.configuration}>
        {agency && <div className={`segmented ${styles.methods}`} role="group" aria-label={t("crm.connectionMethod")}>
          <button type="button" className={mode === "setup" ? "active" : ""} disabled={busy} aria-pressed={mode === "setup"} onClick={() => { setMode("setup"); setError(""); setNotice(""); }}>{t("crm.newConnection")}</button>
          <button type="button" className={mode === "existing" ? "active" : ""} disabled={busy} aria-pressed={mode === "existing"} onClick={() => { setMode("existing"); void loadNumbers(); }}>{t("crm.useExisting")}</button>
        </div>}
        <div className={styles.formHeading}><h3>{t(agency && mode === "existing" ? "crm.existingNumber" : "crm.connectionDetails")}</h3><p>{t("crm.connectionDetailsHint")}</p></div>
        {agency && mode === "existing" ? <>
          <div className={styles.numberTools}>
            <button type="button" className="button secondary" disabled={busy} onClick={() => loadNumbers(page)}><RefreshCw size={15} aria-hidden="true" /> {t("crm.loadNumbers")}</button>
            <div>
              {numbers && page > 1 && <button type="button" className="button secondary" disabled={busy} onClick={() => loadNumbers(page - 1)} aria-label={t("crm.previousNumbers")}><ChevronLeft size={16} aria-hidden="true" /></button>}
              {numbers?.next_page && <button type="button" className="button secondary" disabled={busy} onClick={() => loadNumbers(numbers.next_page!)} aria-label={t("crm.nextNumbers")}><ChevronRight size={16} aria-hidden="true" /></button>}
            </div>
          </div>
          {numbers && !availableNumbers.length && <p className={styles.empty} role="status">{t("crm.noKapsoNumbers")}</p>}
          <form className="crm-grid" onSubmit={importNumber}>
            <label className="crm-wide">{t("crm.existingNumber")}<select name="phone_number_id" required value={phone} disabled={busy || !availableNumbers.length} onChange={(event) => setPhone(event.target.value)}>
              <option value="">{t("crm.selectNumber")}</option>
              {availableNumbers.map((number, index) => <option key={number.phone_number_id} value={number.phone_number_id}>{number.display_phone_number || t("clients.whatsappCloud.numberFallback", { n: index + 1 })}{number.display_name ? ` · ${number.display_name}` : ""} · {t(number.status === "CONNECTED" ? "crm.configured" : "clients.whatsappCloud.setupPending")}</option>)}
            </select></label>
            <label>{t("crm.agent")}<select name="agent_id" required disabled={busy || !agents.length}>{agents.map((agent) => <option key={agent.id} value={agent.id}>{agent.name}</option>)}</select></label>
            <label>{t("crm.label")}<input name="label" maxLength={80} disabled={busy} placeholder={t("crm.inboxPlaceholder")} /></label>
            {!agents.length && <div className="crm-wide"><Alert>{t("crm.noAgents")}</Alert></div>}
            <div className={`crm-form-actions ${styles.actions}`}><button type="submit" className="button primary" disabled={busy || !canImport}>{busy ? <LoaderCircle size={16} className="spin" /> : <CheckCircle2 size={16} aria-hidden="true" />} {t("crm.linkNumber")}</button></div>
          </form>
        </> : <form className="crm-grid" onSubmit={connect}>
          <label className="crm-wide">{t("crm.connectionMethod")}<select name="connection_type" disabled={busy}>
            <option value="coexistence">{t("crm.coexistence")}</option>
            <option value="dedicated">{t("crm.dedicated")}</option>
          </select></label>
          <div className={`crm-wide ${styles.billing}`}><Info size={17} aria-hidden="true" /><p>{t("crm.billingDisclosure")}</p></div>
          <label>{t("crm.agent")}<select name="agent_id" required disabled={busy || !agents.length}>{agents.map((agent) => <option key={agent.id} value={agent.id}>{agent.name}</option>)}</select></label>
          <label>{t("crm.label")}<input name="label" maxLength={80} disabled={busy} placeholder={t("crm.inboxPlaceholder")} /></label>
          {!agents.length && <div className="crm-wide"><Alert>{t("crm.noAgents")}</Alert></div>}
          <div className={`crm-form-actions ${styles.actions}`}><button type="submit" className="button primary" disabled={busy || !agents.length}>{busy ? <LoaderCircle size={16} className="spin" /> : <ArrowUpRight size={17} aria-hidden="true" />} {t("crm.openSetup")}</button></div>
        </form>}
      </div>
      <aside className={styles.guide}>
        <h3>{t("crm.connectionGuide")}</h3>
        {agency && mode === "existing" ? <p>{t("crm.importHint")}</p> : <ol role="list">
          <li><strong>{t("crm.agent")}</strong><p>{t("crm.agentStep")}</p></li>
          <li><strong>{t("crm.openSetup")}</strong><p>{t("crm.authorizeStep")}</p></li>
          <li><strong>{t("crm.verify")}</strong><p>{t("crm.verifyStep")}</p></li>
        </ol>}
      </aside>
    </div>}
  </section>;
}
