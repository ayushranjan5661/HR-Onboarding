// AI agent controls (Master Admin only): pause switch, rate-limit use and
// config version for each agent, plus their pause/resume history.
// Backend: app/routers/agents.py, app/agent_control/.

async function initAgentsPage() {
  requireAuth(["MASTER_ADMIN"]);
  mountUserChip();

  const root = document.getElementById("pageContent");
  root.innerHTML = `
    <div class="page-header">
      <h2>AI Agents</h2>
      <button class="btn btn-outline" id="refreshBtn">Refresh</button>
    </div>
    <p style="color:var(--muted);font-size:0.88rem;margin-top:-10px;">
      Pausing an agent stops it at once: nothing is decided or suggested by AI, and every case goes to a person.
      An agent also pauses itself when it makes more calls than its rate limit allows; resume it here after checking why.
    </p>
    <div id="layerWarn"></div>
    <div class="card" id="agentsCard"></div>
    <h3 style="margin:28px 0 10px;">Pause and resume history</h3>
    <div class="card" id="historyCard"></div>`;

  function row(a) {
    const minutes = Math.round(a.window_s / 60);
    const status = a.paused
      ? `<span class="badge badge-inactive">Paused</span>`
      : `<span class="badge badge-active">Running</span>`;
    const why = a.paused && a.reason
      ? `<div class="muted-text">${escapeHtml(a.reason)}${a.changed_by ? ` · ${escapeHtml(a.changed_by)}` : ""}</div>` : "";
    const btn = a.paused
      ? `<button class="btn btn-primary btn-sm" data-act="resume" data-id="${escapeHtml(a.agent_id)}">Resume</button>`
      : `<button class="btn btn-danger btn-sm" data-act="pause" data-id="${escapeHtml(a.agent_id)}">Pause</button>`;
    return `<tr>
      <td><strong>${escapeHtml(a.name)}</strong><div class="muted-text">${escapeHtml(a.agent_id)} · v${escapeHtml(a.config_version)}</div></td>
      <td>${escapeHtml(a.agent_type)}<div class="muted-text">risk ${escapeHtml(a.risk_tier)} · ${escapeHtml(a.data_class)}</div></td>
      <td>${status}${why}</td>
      <td style="white-space:nowrap;">${a.calls_in_window} / ${a.max_calls}<div class="muted-text">calls per ${minutes} min</div></td>
      <td style="color:var(--muted);font-size:0.85rem;">${escapeHtml(a.paused_behaviour)}</td>
      <td>${btn}</td>
    </tr>`;
  }

  async function load() {
    const [agents, history] = await Promise.all([
      apiFetch("/admin/agents"), apiFetch("/admin/agents/audit")]);
    document.getElementById("layerWarn").innerHTML = agents.length && !agents[0].safety_layer_installed
      ? `<div class="card" style="border-color:var(--danger);color:var(--danger);">
           The safety layer did not install on the server, so pausing has no effect. Check the server log for "[agent_control]".</div>`
      : "";
    document.getElementById("agentsCard").innerHTML = `<table class="cards">
      <thead><tr><th>Agent</th><th>Type</th><th>Status</th><th>Rate limit</th><th>While paused</th><th></th></tr></thead>
      <tbody>${agents.map(row).join("")}</tbody></table>`;
    renderAudit(document.getElementById("historyCard"), history);
  }

  async function act(kind, id) {
    const name = id;
    if (kind === "pause") {
      const ok = await confirmDialog({
        title: `Pause ${name}?`,
        html: `<p>The agent stops at once and every case goes to a person until you resume it.</p>
               <label style="margin-top:12px;">Reason (kept in the audit trail)</label>
               <input type="text" id="agentReason" maxlength="300" autocomplete="off">`,
        confirmLabel: "Pause agent",
      });
      if (!ok) return;
      const reason = (document.getElementById("agentReason")?.value || "").trim();
      if (reason.length < 3) { alert("Please give a reason (at least 3 characters)."); return; }
      await apiFetch(`/admin/agents/${encodeURIComponent(id)}/pause`,
        { method: "POST", body: JSON.stringify({ reason }) });
    } else {
      const ok = await confirmDialog({
        title: `Resume ${name}?`,
        html: `<p>The agent starts working on new cases again. Work held back while it was paused is picked up.</p>`,
        confirmLabel: "Resume agent", danger: false,
      });
      if (!ok) return;
      await apiFetch(`/admin/agents/${encodeURIComponent(id)}/resume`,
        { method: "POST", body: JSON.stringify({ reason: "Resumed by Master Admin" }) });
    }
    await load();
  }

  document.getElementById("agentsCard").addEventListener("click", e => {
    const b = e.target.closest("button[data-act]");
    if (b) act(b.dataset.act, b.dataset.id).catch(err => alert(err.message));
  });
  document.getElementById("refreshBtn").onclick = () => load().catch(err => alert(err.message));
  await load();
}
