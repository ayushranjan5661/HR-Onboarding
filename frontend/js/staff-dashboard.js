// Master Admin KPI dashboard. Backend: app/routers/dashboard.py
// (GET /admin/dashboard?days=N, GET /admin/dashboard/candidates/{id}/journey).
// Charts are plain HTML/SVG: no chart library is loaded on these pages.

const PERIOD_OPTIONS = [[30, "30 days"], [90, "90 days"], [180, "6 months"], [365, "12 months"], [0, "All time"]];
const EVENT_KINDS = [
  ["", "All"], ["invited", "Invited"], ["sent", "Form sent"], ["submitted", "Submitted"],
  ["approved", "Approved"], ["rejected", "Rejected"], ["onboarded", "All forms filled"],
];

async function initDashboardPage() {
  requireAuth(["MASTER_ADMIN"]);
  mountUserChip();

  const state = { days: Number(sessionStorage.getItem("dashDays") || 90), data: null,
                  attentionFilter: "", eventKind: "", eventSearch: "", eventLimit: 25, geo: "states" };
  const root = document.getElementById("pageContent");
  root.innerHTML = `
    <div class="page-header">
      <h2>Onboarding Dashboard</h2>
      <div class="dash-toolbar">
        <div class="dash-period" role="group" aria-label="Period">
          ${PERIOD_OPTIONS.map(([d, l]) => `<button type="button" data-days="${d}">${l}</button>`).join("")}
        </div>
        <button class="btn btn-outline" id="refreshBtn">Refresh</button>
        <button class="btn btn-ai" id="aiReportBtn" title="A written analysis of the hiring data, with advice">&#10022; AI report</button>
      </div>
    </div>
    <div class="dash-updated" id="updated"></div>
    <div class="kpi-grid" id="kpis"></div>
    <div class="dash-row two">
      <section class="panel" id="trendPanel"></section>
      <section class="panel" id="funnelPanel"></section>
    </div>
    <section class="panel" id="turnPanel" style="margin-bottom:16px;"></section>
    <div class="dash-row half">
      <section class="panel" id="geoPanel"></section>
      <section class="panel" id="mixPanel"></section>
    </div>
    <section class="panel" id="attentionPanel" style="margin-bottom:16px;"></section>
    <section class="panel" id="workloadPanel" style="margin-bottom:16px;"></section>
    <div class="dash-row two">
      <section class="panel" id="activityPanel"></section>
      <section class="panel" id="healthPanel" style="align-self:start;"></section>
    </div>
    <div class="modal-backdrop hidden" id="journeyModal"><div class="modal journey" id="journeyBody"></div></div>
    <div class="modal-backdrop hidden dash" id="aiModal"><div class="modal ai-report" id="aiBody" role="dialog" aria-label="AI hiring report"></div></div>`;

  // Outside the app shell, so printing can hide the page and keep the report.
  document.body.appendChild(document.getElementById("aiModal"));

  const tip = document.createElement("div");
  tip.className = "dash-tip hidden";
  document.body.appendChild(tip);
  const showTip = (html, e) => {
    tip.innerHTML = html;
    tip.classList.remove("hidden");
    const x = Math.min(e.clientX + 14, window.innerWidth - tip.offsetWidth - 8);
    const y = Math.min(e.clientY + 14, window.innerHeight - tip.offsetHeight - 8);
    tip.style.left = `${x}px`;
    tip.style.top = `${y}px`;
  };
  const hideTip = () => tip.classList.add("hidden");

  const periodText = () => state.days ? `the last ${PERIOD_OPTIONS.find(p => p[0] === state.days)[1]}` : "all time";
  // Durations arrive in days; anything under a day reads better in hours / minutes.
  const fmtDays = d => {
    if (d == null) return "—";
    if (d * 1440 < 1) return "< 1 min";
    if (d < 1 / 24) return `${Math.round(d * 1440)} min`;
    if (d < 1) return `${Math.round(d * 240) / 10} h`;
    const v = Math.round(d * 10) / 10;
    return `${v} ${v === 1 ? "day" : "days"}`;
  };
  const fmtDaysHtml = d => fmtDays(d).replace(/ (\S+)$/, "<small> $1</small>");
  const num = n => (n ?? 0).toLocaleString();

  // ------------------------------------------------------------------ KPIs
  function delta(now, prev) {
    if (prev == null) return "";
    const diff = now - prev;
    if (diff === 0) return `<span>same as previous period</span>`;
    const cls = diff > 0 ? "delta-up" : "delta-down";
    return `<span class="${cls}">${diff > 0 ? "▲" : "▼"} ${Math.abs(diff)}</span> vs previous period (${prev})`;
  }

  function renderKpis(k, t) {
    const tiles = [
      { label: "Candidates invited", value: num(k.invited), sub: delta(k.invited, k.invited_prev) || "invited in this period" },
      { label: "All forms filled", value: num(k.onboarded), sub: delta(k.onboarded, k.onboarded_prev) || "in this period" },
      { label: "Success rate", value: k.success_rate_pct == null ? "—" : `${k.success_rate_pct}<small>%</small>`,
        sub: k.decided_in_cohort ? `of ${k.decided_in_cohort} decided candidates` : "no decisions yet" },
      { label: "Time to complete", value: fmtDaysHtml(k.median_days_to_onboard),
        sub: "median, invite → all forms filled" },
      { label: "Awaiting HR review", value: num(k.awaiting_hr_review),
        sub: k.overdue_reviews
          ? `<span class="status-pill critical">⚠ ${k.overdue_reviews} overdue</span> (over ${t.review_sla_days} days)`
          : `<span class="status-pill good">None overdue</span>` },
      { label: "In progress now", value: num(k.in_pipeline),
        sub: `${num(k.open_with_candidate)} forms with candidates` +
             (k.stuck ? ` · <span class="status-pill warning">${k.stuck} idle &gt; ${t.stuck_days} days</span>` : "") },
    ];
    document.getElementById("kpis").innerHTML = tiles.map(x => `
      <div class="kpi"><div class="kpi-label">${x.label}</div>
        <div class="kpi-value">${x.value}</div><div class="kpi-sub">${x.sub}</div></div>`).join("");
  }

  // ------------------------------------------------------------------ Trend (grouped bars)
  function renderTrend(trend) {
    const panel = document.getElementById("trendPanel");
    const pts = trend.points;
    const series = [
      { key: "invited", label: "Invited", color: "var(--series-1)" },
      { key: "onboarded", label: "All forms filled", color: "var(--series-2)" },
    ];
    panel.innerHTML = `
      <div class="panel-head">
        <div><h3>Invited vs all forms filled</h3>
          <p class="panel-sub">Candidates per ${trend.unit}, ${periodText()}</p></div>
        <div class="legend">${series.map(s => `<span><i class="box" style="--c:${s.color}"></i>${s.label}</span>`).join("")}</div>
      </div>
      <div id="trendChart"></div>`;
    if (!pts.some(p => p.invited || p.onboarded)) {
      document.getElementById("trendChart").innerHTML = `<div class="panel-empty">No invites or completed candidates in this period.</div>`;
      return;
    }
    const host = document.getElementById("trendChart");
    const W = Math.max(host.clientWidth, 320), H = 230;
    const m = { l: 34, r: 8, t: 10, b: 26 };
    const iw = W - m.l - m.r, ih = H - m.t - m.b;
    const maxV = Math.max(1, ...pts.flatMap(p => series.map(s => p[s.key])));
    const step = maxV <= 5 ? 1 : Math.ceil(maxV / 4);
    const top = Math.ceil(maxV / step) * step;
    // One band per week / month; the two bars sit side by side in its middle.
    const band = iw / pts.length;
    const x = i => m.l + band * (i + 0.5);
    const y = v => m.t + ih - (v / top) * ih;
    const barW = Math.max(2, Math.min(18, (band * 0.72) / series.length - 1));
    const label = p => {
      const d = new Date(p.start);
      return trend.unit === "month"
        ? d.toLocaleDateString([], { month: "short", year: "2-digit" })
        : d.toLocaleDateString([], { day: "numeric", month: "short" });
    };
    let grid = "";
    for (let v = 0; v <= top; v += step) {
      grid += `<line class="${v === 0 ? "baseline" : "gridline"}" x1="${m.l}" x2="${m.l + iw}" y1="${y(v)}" y2="${y(v)}"/>
               <text x="${m.l - 8}" y="${y(v) + 4}" text-anchor="end">${v}</text>`;
    }
    const every = Math.ceil(pts.length / Math.max(2, Math.floor(iw / 70)));
    const xticks = pts.map((p, i) => (i % every === 0 || i === pts.length - 1) && !(i !== pts.length - 1 && pts.length - 1 - i < every / 2)
      ? `<text x="${x(i)}" y="${H - 6}" text-anchor="middle">${escapeHtml(label(p))}</text>` : "").join("");
    // Grouped bars: weekly counts are separate events, so no line joins them. Zero = no bar.
    const bars = pts.map((p, i) => series.map((s, k) => {
      const v = p[s.key];
      if (!v) return "";
      const bx = x(i) - (series.length * (barW + 1)) / 2 + k * (barW + 1);
      return `<rect x="${bx.toFixed(1)}" y="${y(v).toFixed(1)}" width="${barW.toFixed(1)}"
                height="${(m.t + ih - y(v)).toFixed(1)}" rx="${Math.min(3, barW / 3).toFixed(1)}" fill="${s.color}"/>`;
    }).join("")).join("");
    host.innerHTML = `<svg class="chart-svg" viewBox="0 0 ${W} ${H}" height="${H}" role="img"
        aria-label="Invited candidates and candidates with all forms filled per ${trend.unit}">
      <rect id="xband" y="${m.t}" height="${ih}" width="${band.toFixed(1)}" fill="currentColor" opacity="0.06" visibility="hidden"/>
      ${grid}${xticks}${bars}
      <rect x="${m.l}" y="${m.t}" width="${iw}" height="${ih}" fill="transparent" id="hit"/>
    </svg>`;
    const svg = host.querySelector("svg");
    const hit = host.querySelector("#hit"), xb = host.querySelector("#xband");
    hit.addEventListener("mousemove", e => {
      const r = svg.getBoundingClientRect();
      const px = (e.clientX - r.left) * (W / r.width);
      const i = Math.max(0, Math.min(pts.length - 1, Math.floor((px - m.l) / band)));
      const p = pts[i];
      xb.setAttribute("x", (m.l + band * i).toFixed(1)); xb.setAttribute("visibility", "visible");
      const start = new Date(p.start);
      const head = trend.unit === "month" ? start.toLocaleDateString([], { month: "long", year: "numeric" })
                                          : `Week of ${start.toLocaleDateString()}`;
      showTip(`<div style="margin-bottom:4px;">${escapeHtml(head)}</div>` +
        series.map(s => `<div><i style="--c:${s.color}"></i>${s.label}: <b>${p[s.key]}</b></div>`).join("") +
        `<div style="opacity:.75;">Rejected: <b>${p.rejected}</b></div>`, e);
    });
    hit.addEventListener("mouseleave", () => { xb.setAttribute("visibility", "hidden"); hideTip(); });
  }

  // ------------------------------------------------------------------ Horizontal bars
  function hbars(items, { color = "var(--series-1)", total = null, tipText = null } = {}) {
    if (!items.length) return `<div class="panel-empty">No data for this period yet.</div>`;
    const max = Math.max(1, ...items.map(i => i.count));
    return `<div class="hbars">${items.map((it, idx) => {
      const share = total ? ` <small>${Math.round((100 * it.count) / total)}%</small>` : "";
      const tipHtml = tipText ? tipText(it) : `${escapeHtml(it.label)}: <b>${it.count}</b>${total ? ` (${Math.round((100 * it.count) / total)}%)` : ""}`;
      return `<div class="hbar" data-tip="${escapeHtml(tipHtml)}">
        <span class="hbar-label" title="${escapeHtml(it.label)}">${escapeHtml(it.label)}</span>
        <span class="hbar-track"><span class="hbar-fill" style="width:${(100 * it.count) / max}%;--c:${color}"></span></span>
        <span class="hbar-value">${num(it.count)}${share}</span></div>`;
    }).join("")}</div>`;
  }

  function renderFunnel(funnel, total) {
    const panel = document.getElementById("funnelPanel");
    const rows = funnel.map((s, i) => {
      const drop = i ? funnel[i - 1].count - s.count : 0;
      return `<div class="hbar" data-tip="${escapeHtml(`${s.label}: <b>${s.count}</b> (${s.pct_of_invited ?? 0}% of invited)` +
                  (i ? `<br>${s.pct_of_previous ?? 0}% of the step before` : ""))}">
          <span class="hbar-label">${escapeHtml(s.label)}</span>
          <span class="hbar-track"><span class="hbar-fill" style="width:${total ? (100 * s.count) / total : 0}%"></span></span>
          <span class="hbar-value">${num(s.count)}<small>${s.pct_of_invited ?? 0}%</small></span></div>` +
        (i && drop > 0 ? `<div class="funnel-drop">− ${drop} did not reach this step (yet)</div>` : "");
    }).join("");
    panel.innerHTML = `
      <div class="panel-head"><div><h3>Onboarding funnel</h3>
        <p class="panel-sub">Candidates invited in ${periodText()}, by furthest step reached</p></div></div>
      ${total ? `<div class="hbars">${rows}</div>` : `<div class="panel-empty">No candidates invited in this period.</div>`}
      <p class="panel-sub" style="margin-top:12px;">Consultants who fill only the Consultant form skip the documents step.</p>`;
  }

  // ------------------------------------------------------------------ Form turnaround
  function renderTurnaround(rows) {
    const panel = document.getElementById("turnPanel");
    const max = Math.max(1, ...rows.flatMap(r => [r.median_fill_days || 0, r.median_review_days || 0]));
    const bar = (v, n, color, who) => v == null
      ? `<div class="time-bar"><span class="track"></span><span class="val">—<small>no data</small></span></div>`
      : `<div class="time-bar" data-tip="${escapeHtml(`${who}: median <b>${fmtDays(v)}</b> over ${n} form${n === 1 ? "" : "s"}`)}">
           <span class="track"><span class="fill" style="width:${(100 * v) / max}%;--c:${color}"></span></span>
           <span class="val">${fmtDays(v)}<small>n = ${n}</small></span></div>`;
    panel.innerHTML = `
      <div class="panel-head">
        <div><h3>Form turnaround</h3>
          <p class="panel-sub">How long candidates take to fill each form after it is sent, and how long HR takes to review it (medians, ${periodText()})</p></div>
        <div class="legend"><span><i class="box" style="--c:var(--series-1)"></i>Candidate fill time</span>
          <span><i class="box" style="--c:var(--series-2)"></i>HR review time</span></div>
      </div>
      ${rows.length ? `<div style="overflow-x:auto;"><table>
        <thead><tr><th>Form</th><th class="num">Sent</th><th class="num">Submitted</th><th class="num">Approved</th>
          <th class="num">Rejected</th><th class="num">Open now</th><th class="num">Awaiting review</th>
          <th>Candidate fill time</th><th>HR review time</th></tr></thead>
        <tbody>${rows.map(r => `<tr>
          <td><strong>${escapeHtml(r.label)}</strong></td>
          <td class="num">${r.sent}</td><td class="num">${r.submitted}</td><td class="num">${r.approved}</td>
          <td class="num">${r.rejected}</td><td class="num">${r.open_now}</td>
          <td class="num">${r.awaiting_review_now ? `<strong>${r.awaiting_review_now}</strong>` : 0}</td>
          <td>${bar(r.median_fill_days, r.fill_samples, "var(--series-1)", "Candidate fill time")}</td>
          <td>${bar(r.median_review_days, r.review_samples, "var(--series-2)", "HR review time")}</td></tr>`).join("")}
        </tbody></table></div>`
        : `<div class="panel-empty">No forms were sent or submitted in this period.</div>`}
      <p class="panel-sub" style="margin-top:10px;">Send times are recorded from today onward; for older forms only the first form's send time (the invite) is known.</p>`;
  }

  // ------------------------------------------------------------------ Location / mix
  function renderGeo(loc) {
    const panel = document.getElementById("geoPanel");
    const list = state.geo === "states" ? loc.states : loc.cities;
    const located = loc.total - loc.unknown;
    panel.innerHTML = `
      <div class="panel-head">
        <div><h3>Where candidates join from</h3>
          <p class="panel-sub">Current location of candidates invited in ${periodText()}</p></div>
        <div class="chips" id="geoTabs">
          <button class="chip" data-geo="states" aria-pressed="${state.geo === "states"}">States</button>
          <button class="chip" data-geo="cities" aria-pressed="${state.geo === "cities"}">Top cities</button>
        </div>
      </div>
      ${hbars(list.slice(0, 12), { total: located || null })}
      <p class="panel-sub" style="margin-top:12px;">${located} of ${loc.total} located.
        ${loc.unknown ? `${loc.unknown} not given yet (location comes from the BGV address, else the CIF address or place).` : ""}</p>`;
    panel.querySelector("#geoTabs").onclick = e => {
      const b = e.target.closest("button[data-geo]");
      if (b) { state.geo = b.dataset.geo; renderGeo(loc); }
    };
  }

  function renderMix(d) {
    const sum = a => a.reduce((t, x) => t + x.count, 0);
    document.getElementById("mixPanel").innerHTML = `
      <div class="panel-head"><div><h3>Hiring source</h3>
        <p class="panel-sub">From the CIF "Source" answer, candidates invited in ${periodText()}</p></div></div>
      ${hbars(d.sources, { total: sum(d.sources) || null })}
      <div class="panel-head" style="margin-top:20px;"><div><h3>Candidate type</h3></div></div>
      ${hbars(d.types, { total: sum(d.types) || null })}`;
  }

  // ------------------------------------------------------------------ Needs attention
  function renderAttention(d) {
    const panel = document.getElementById("attentionPanel");
    const t = d.thresholds;
    const rows = d.attention.filter(r => !state.attentionFilter || r.waiting_on === state.attentionFilter);
    const hrCount = d.attention.filter(r => r.waiting_on === "HR").length;
    panel.innerHTML = `
      <div class="panel-head">
        <div><h3>Needs attention <span style="color:var(--muted);font-weight:600;">(${d.attention_total})</span></h3>
          <p class="panel-sub">In-progress candidates waiting too long: HR review over ${t.review_sla_days} days,
            a form unfilled over ${t.candidate_nudge_days} days, or no next step over ${t.next_step_days} days. Longest wait first.</p></div>
        <div class="chips" id="attTabs">
          <button class="chip" data-f="" aria-pressed="${!state.attentionFilter}">All</button>
          <button class="chip" data-f="HR" aria-pressed="${state.attentionFilter === "HR"}">Waiting on HR (${hrCount})</button>
          <button class="chip" data-f="Candidate" aria-pressed="${state.attentionFilter === "Candidate"}">Waiting on candidate (${d.attention.length - hrCount})</button>
        </div>
      </div>
      ${rows.length ? `<div style="overflow-x:auto;"><table>
        <thead><tr><th>Candidate</th><th>Stage</th><th>Waiting on</th><th>Next action</th><th class="num">Waiting</th><th>Owner</th></tr></thead>
        <tbody>${rows.map(r => `<tr>
          <td><button class="link-btn" data-journey="${r.candidate_id}">${escapeHtml(r.candidate)}</button>
              <div class="muted-text">${escapeHtml(r.type)}</div></td>
          <td>${escapeHtml(r.stage)}</td>
          <td><span class="who-badge ${r.waiting_on === "HR" ? "hr" : "candidate"}">${r.waiting_on === "HR" ? "⏳ HR" : "✉ Candidate"}</span></td>
          <td>${escapeHtml(r.action)}</td>
          <td class="num days-cell">${fmtDays(r.days)}</td>
          <td>${escapeHtml(r.owner)}</td></tr>`).join("")}</tbody></table></div>`
        : `<div class="panel-empty">Nothing is waiting too long. 🎉</div>`}`;
    panel.querySelector("#attTabs").onclick = e => {
      const b = e.target.closest("button[data-f]");
      if (b) { state.attentionFilter = b.dataset.f; renderAttention(d); }
    };
  }

  // ------------------------------------------------------------------ Workload / health
  function renderWorkload(rows) {
    document.getElementById("workloadPanel").innerHTML = `
      <div class="panel-head"><div><h3>HR team workload</h3>
        <p class="panel-sub">Open candidates and reviews per owner; all forms filled and review speed for ${periodText()}</p></div></div>
      ${rows.length ? `<div style="overflow-x:auto;"><table>
        <thead><tr><th>Owner</th><th class="num">In progress</th><th class="num">Awaiting review</th>
          <th class="num">Oldest wait</th><th class="num">Invited</th><th class="num">All forms filled</th><th class="num">Median review</th></tr></thead>
        <tbody>${rows.map(r => `<tr>
          <td><strong>${escapeHtml(r.name)}</strong>${r.role ? `<div class="muted-text">${escapeHtml(roleLabel(r.role))}${r.is_active ? "" : " · deactivated"}</div>` : ""}</td>
          <td class="num">${r.active}</td>
          <td class="num">${r.awaiting_review ? `<strong>${r.awaiting_review}</strong>` : 0}</td>
          <td class="num">${fmtDays(r.oldest_wait_days)}</td>
          <td class="num">${r.invited}</td><td class="num">${r.onboarded}</td>
          <td class="num">${fmtDays(r.median_review_days)}<div class="muted-text">${r.reviews_done} reviews</div></td>
        </tr>`).join("")}</tbody></table></div>` : `<div class="panel-empty">No HR staff yet.</div>`}`;
  }

  function renderHealth(d) {
    const ai = d.doc_checks;
    const aiTotal = Object.values(ai).reduce((a, b) => a + b, 0);
    const stagesTotal = d.stages.reduce((a, s) => a + s.count, 0);
    document.getElementById("healthPanel").innerHTML = `
      <div class="panel-head"><div><h3>Where they are now</h3>
        <p class="panel-sub">Current stage of candidates invited in ${periodText()}</p></div></div>
      ${hbars(d.stages.filter(s => s.count), { total: stagesTotal || null })}
      <div class="panel-head" style="margin-top:20px;"><div><h3>Document checks &amp; Zoho</h3>
        <p class="panel-sub">Uploads in ${periodText()}; Zoho across all candidates</p></div></div>
      <div class="mini-stats">
        <div class="mini-stat"><b>${num(ai.MATCH)}</b><span><span class="status-pill good">Matched</span> of ${num(aiTotal)} uploads</span></div>
        <div class="mini-stat"><b>${num((ai.MISMATCH || 0) + (ai.UNCERTAIN || 0))}</b><span><span class="status-pill warning">Mismatch / unsure</span> need a look</span></div>
        <div class="mini-stat"><b>${num(d.zoho.pushed)}</b><span>Candidates pushed to Zoho</span></div>
        <div class="mini-stat"><b>${num(d.zoho.with_error)}</b><span>${d.zoho.with_error ? `<span class="status-pill critical">With a sync error</span>` : "With a sync error"}</span></div>
        <div class="mini-stat" style="grid-column:1 / -1;"><b>${num(d.zoho.onboarded_not_pushed)}</b><span>All forms filled but not pushed to Zoho yet</span></div>
      </div>`;
  }

  // ------------------------------------------------------------------ Activity history
  function eventLine(e, withCandidate) {
    const who = withCandidate ? `<button class="link-btn" data-journey="${e.candidate_id}">${escapeHtml(e.candidate)}</button> — ` : "";
    const meta = [e.by ? `by ${escapeHtml(e.by)}` : "",
                  e.gap_days != null ? `<span class="gap-note">${fmtDays(e.gap_days)} after the previous step</span>` : ""]
      .filter(Boolean).join(" · ");
    return `<li class="k-${escapeHtml(e.kind)}"><span class="t-when">${fmtDateTime(e.at)}</span><span class="t-dot"></span>
      <div><div class="t-text">${who}${escapeHtml(e.text)}</div>${meta ? `<div class="t-meta">${meta}</div>` : ""}</div></li>`;
  }

  function renderActivity(d) {
    const panel = document.getElementById("activityPanel");
    const q = state.eventSearch.toLowerCase();
    const rows = d.activity.filter(e =>
      (!state.eventKind || e.kind === state.eventKind || (state.eventKind === "rejected" && e.kind === "rejected_candidate"))
      && (!q || e.candidate.toLowerCase().includes(q)));
    panel.innerHTML = `
      <div class="panel-head">
        <div><h3>Activity history</h3>
          <p class="panel-sub">Latest ${d.activity.length} of ${d.activity_total} events in ${periodText()}. Click a name for the full journey.</p></div>
        <div class="dash-toolbar">
          <input class="search-input" id="evSearch" placeholder="Search candidate" value="${escapeHtml(state.eventSearch)}">
          <div class="chips" id="evTabs">${EVENT_KINDS.map(([k, l]) =>
            `<button class="chip" data-k="${k}" aria-pressed="${state.eventKind === k}">${l}</button>`).join("")}</div>
        </div>
      </div>
      ${rows.length ? `<ul class="timeline">${rows.slice(0, state.eventLimit).map(e => eventLine(e, true)).join("")}</ul>`
                    : `<div class="panel-empty">No matching activity.</div>`}
      ${rows.length > state.eventLimit ? `<div style="text-align:center;margin-top:10px;"><button class="btn btn-outline btn-sm" id="evMore">Show more</button></div>` : ""}`;
    panel.querySelector("#evTabs").onclick = e => {
      const b = e.target.closest("button[data-k]");
      if (b) { state.eventKind = b.dataset.k; state.eventLimit = 25; renderActivity(d); }
    };
    const search = panel.querySelector("#evSearch");
    search.oninput = () => {
      state.eventSearch = search.value;
      const pos = search.selectionStart;
      renderActivity(d);
      const again = document.getElementById("evSearch");
      again.focus(); again.setSelectionRange(pos, pos);
    };
    const more = panel.querySelector("#evMore");
    if (more) more.onclick = () => { state.eventLimit += 25; renderActivity(d); };
  }

  // ------------------------------------------------------------------ Journey modal
  async function openJourney(id) {
    const body = document.getElementById("journeyBody");
    body.innerHTML = `<p style="color:var(--muted);">Loading…</p>`;
    openModal("journeyModal");
    const j = await apiFetch(`/admin/dashboard/candidates/${encodeURIComponent(id)}/journey`);
    const statusLabel = s => s.replaceAll("_", " ").toLowerCase().replace(/^./, c => c.toUpperCase());
    body.innerHTML = `
      <h3>${escapeHtml(j.name)}</h3>
      <div class="journey-head">
        <span>Type <b>${escapeHtml(j.type)}</b></span><span>Stage <b>${escapeHtml(j.stage)}</b></span>
        <span>Owner <b>${escapeHtml(j.owner)}</b></span><span>Invited <b>${fmtDate(j.invited_at)}</b></span>
        <span>${j.finished ? "Took" : "In progress for"} <b>${fmtDays(j.total_days)}</b></span>
      </div>
      ${j.rejection_reason ? `<p style="color:var(--danger);font-size:0.85rem;">Rejected: ${escapeHtml(j.rejection_reason)}</p>` : ""}
      <div style="overflow-x:auto;"><table>
        <thead><tr><th>Form</th><th>Status</th><th>Sent</th><th>Submitted</th><th>Reviewed</th>
          <th class="num">Fill time</th><th class="num">Review time</th></tr></thead>
        <tbody>${j.forms.map(f => `<tr>
          <td><strong>${escapeHtml(f.label)}</strong></td><td>${escapeHtml(statusLabel(f.status))}</td>
          <td>${fmtDateTime(f.sent_at)}</td><td>${fmtDateTime(f.submitted_at)}</td>
          <td>${fmtDateTime(f.reviewed_at)}${f.reviewed_by ? `<div class="muted-text">${escapeHtml(f.reviewed_by)}</div>` : ""}</td>
          <td class="num">${fmtDays(f.fill_days)}</td><td class="num">${fmtDays(f.review_days)}</td></tr>`).join("")}
        </tbody></table></div>
      <h3 style="margin-top:20px;">Timeline</h3>
      <ul class="timeline">${j.events.map(e => eventLine(e, false)).join("")}</ul>
      <div class="modal-actions">
        <a class="btn btn-outline" href="../hr-portal/candidate.html?id=${encodeURIComponent(j.candidate_id)}">Open candidate</a>
        <button class="btn btn-primary" id="journeyClose">Close</button>
      </div>`;
    body.querySelector("#journeyClose").onclick = () => closeModal("journeyModal");
  }

  // ------------------------------------------------------------------ AI hiring report (agent AG-05)
  // Group totals only reach the model; reports are saved so they reopen instantly.
  const AI_PERIODS = [[30, "30 days"], [60, "60 days"], [90, "90 days"], [0, "All time"]];
  const TRASH_ICON = '<svg viewBox="0 0 24 24" width="16" height="16" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 6h18"/><path d="M8 6V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"/><path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6"/><path d="M10 11v6M14 11v6"/></svg>';
  const ai = { list: [], current: null, busy: false, menuOpen: false, genOpen: false,
               days: AI_PERIODS.some(p => p[0] === state.days) ? state.days : 0 };
  const BY_TEXT = { llm: "Written by AI", rules: "Written by fixed rules (AI not used)",
                    paused: "Written by fixed rules (AI paused)" };
  const PRIORITY_CLS = { high: "critical", medium: "warning", low: "good" };
  const CONF_CLS = { high: "good", medium: "warning", low: "critical" };
  const periodName = d => d ? `${d} days` : "All time";
  const aiPeriodText = () => ai.days ? `the last ${ai.days} days` : "all time";

  function aiShell(inner) {
    const label = r => `${escapeHtml(fmtDateTime(r.created_at))} · ${escapeHtml(periodName(r.period_days))}`;
    const cur = ai.current && ai.list.find(r => r.id === ai.current.id);
    const rows = ai.list.map(r => `<div class="ai-pick-row${cur && cur.id === r.id ? " active" : ""}">
        <button type="button" class="ai-pick-open" data-ai-open="${r.id}">${label(r)}</button>
        <button type="button" class="ai-trash" data-ai-del="${r.id}" title="Delete this report" aria-label="Delete report ${label(r)}">${TRASH_ICON}</button>
      </div>`).join("");
    document.getElementById("aiBody").innerHTML = `
      <div class="ai-top no-print">
        <div><h3>AI hiring report</h3>
          <p class="panel-sub">Plain-English analysis of the hiring data with advice. Uses group totals only: no names or contact details.</p></div>
        <button class="ai-x" id="aiClose" aria-label="Close">&times;</button>
      </div>
      <div class="ai-controls no-print">
        <div class="ai-row">
          <div class="ai-pick" id="aiGen">
            <button class="btn btn-primary" id="aiGenerate" aria-haspopup="true" aria-expanded="${ai.genOpen}"
              ${ai.busy ? "disabled" : ""}>${ai.busy ? "Analysing…" : "Generate report <span class=\"ai-caret-w\">&#9662;</span>"}</button>
            <div class="ai-pick-menu ai-gen-menu${ai.genOpen && !ai.busy ? "" : " hidden"}" role="menu">
              <div class="ai-menu-title">Report period</div>
              ${AI_PERIODS.map(([d, l]) => `<button type="button" role="menuitem" class="ai-pick-open" data-ai-days="${d}">${l}</button>`).join("")}
            </div>
          </div>
        ${ai.list.length ? `
          <div class="ai-pick" id="aiPick">
            <button type="button" class="ai-pick-btn" id="aiPickBtn" aria-haspopup="true" aria-expanded="${ai.menuOpen}"
              ${ai.busy ? "disabled" : ""}>${cur ? label(cur) : "Choose a saved report"}<span class="ai-caret">&#9662;</span></button>
            <div class="ai-pick-menu${ai.menuOpen && !ai.busy ? "" : " hidden"}">${rows}</div>
          </div>
          <button class="btn btn-outline btn-danger-text" id="aiDeleteAll" ${ai.busy ? "disabled" : ""}>Delete all (${ai.list.length})</button>
          ${ai.current && !ai.busy ? `<span class="ai-spacer"></span>
            <button class="btn btn-outline" id="aiCopy">Copy text</button>
            <button class="btn btn-outline" id="aiPdf">Download PDF</button>` : ""}
        ` : ""}
        </div>
      </div>
      <div id="aiContent">${inner}</div>`;
    const q = sel => document.getElementById(sel);
    q("aiClose").onclick = () => closeModal("aiModal");
    // Generate report -> pick a period -> the report starts.
    q("aiGenerate").onclick = () => {
      ai.genOpen = !ai.genOpen;
      ai.menuOpen = false;
      q("aiGenerate").setAttribute("aria-expanded", String(ai.genOpen));
      document.querySelector(".ai-gen-menu").classList.toggle("hidden", !ai.genOpen);
      document.querySelector("#aiPick .ai-pick-menu")?.classList.add("hidden");
    };
    document.querySelectorAll("[data-ai-days]").forEach(b => b.onclick = () => {
      ai.days = Number(b.dataset.aiDays);
      ai.genOpen = false;
      generateAi().catch(aiError);
    });
    if (q("aiDeleteAll")) q("aiDeleteAll").onclick = () => deleteAll().catch(aiError);
    if (q("aiPickBtn")) q("aiPickBtn").onclick = () => {
      ai.menuOpen = !ai.menuOpen;
      ai.genOpen = false;
      document.querySelector(".ai-gen-menu").classList.add("hidden");
      q("aiPickBtn").setAttribute("aria-expanded", String(ai.menuOpen));
      // #aiPick scope: the first .ai-pick-menu on the page is the Generate menu.
      document.querySelector("#aiPick .ai-pick-menu").classList.toggle("hidden", !ai.menuOpen);
    };
    document.querySelectorAll("[data-ai-open]").forEach(b => b.onclick = () => {
      ai.menuOpen = false;
      document.querySelector("#aiPick .ai-pick-menu")?.classList.add("hidden");
      openSaved(b.dataset.aiOpen).catch(aiError);
    });
    document.querySelectorAll("[data-ai-del]").forEach(b => b.onclick = e => {
      e.stopPropagation();
      deleteOne(Number(b.dataset.aiDel)).catch(aiError);
    });
    if (q("aiCopy")) q("aiCopy").onclick = () => copyAi();
    if (q("aiPdf")) q("aiPdf").onclick = () => downloadAiPdf(q("aiPdf"));
  }

  // Branded PDF (LevelShift logo) built by the backend from the saved report.
  async function downloadAiPdf(btn) {
    const r = ai.current; if (!r) return;
    const original = btn.textContent;
    btn.disabled = true;
    btn.textContent = "Preparing…";
    try {
      const res = await fetch(`${API_BASE}/admin/dashboard/ai-reports/${encodeURIComponent(r.id)}/pdf`, {
        headers: { Authorization: `Bearer ${getToken()}` },
      });
      if (!res.ok) {
        const data = await res.json().catch(() => null);
        throw new Error((data && data.detail) || "Could not create the PDF");
      }
      const match = /filename="([^"]+)"/.exec(res.headers.get("Content-Disposition") || "");
      const url = URL.createObjectURL(await res.blob());
      const a = document.createElement("a");
      a.href = url;
      a.download = match ? match[1] : "LevelShift_AI_Hiring_Report.pdf";
      document.body.appendChild(a);
      a.click();
      a.remove();
      setTimeout(() => URL.revokeObjectURL(url), 10000);
    } catch (err) {
      alert(err.message);
    } finally {
      btn.disabled = false;
      btn.textContent = original;
    }
  }

  function aiError(err) {
    ai.busy = false;
    aiShell(`<div class="ai-empty"><p style="color:var(--danger);">${escapeHtml(err.message)}</p></div>`);
  }

  function reportHtml(r) {
    const rep = r.report, titles = r.section_titles || {};
    const conf = rep.confidence || {};
    const untraced = r.untraced_numbers || [];
    return `
      <div class="ai-meta">
        <span>${escapeHtml(periodName(r.period_days))}</span>
        <span>${escapeHtml(fmtDateTime(r.created_at))}${r.created_by ? ` · ${escapeHtml(r.created_by)}` : ""}</span>
        <span>${escapeHtml(BY_TEXT[r.generated_by] || r.generated_by)}</span>
        <span class="status-pill ${CONF_CLS[conf.level] || ""}">${escapeHtml((conf.level || "—").replace(/^./, c => c.toUpperCase()))} confidence</span>
      </div>
      <h2 class="ai-headline">${escapeHtml(rep.headline)}</h2>
      <div class="ai-block ai-summary">
        <h4>In short</h4>
        <ul>${(rep.summary || []).map(x => `<li>${escapeHtml(x)}</li>`).join("")}</ul>
      </div>
      <div class="ai-block">
        <h4>What to do next</h4>
        <ol class="ai-actions">${(rep.actions || []).map(a => `<li>
          <div><span class="status-pill ${PRIORITY_CLS[a.priority] || ""}">${escapeHtml(a.priority)}</span>
            <b>${escapeHtml(a.action)}</b></div>
          ${a.why ? `<div class="ai-why">${escapeHtml(a.why)}</div>` : ""}</li>`).join("")}</ol>
      </div>
      <div class="ai-grid">${Object.entries(rep.sections || {}).map(([k, sec]) => `
        <section class="ai-card">
          <h4>${escapeHtml(titles[k] || k)}</h4>
          <p class="ai-verdict">${escapeHtml(sec.verdict)}</p>
          <ul>${(sec.points || []).map(x => `<li>${escapeHtml(x)}</li>`).join("")}</ul>
        </section>`).join("")}</div>
      <div class="ai-foot">
        ${conf.reason ? `<p><b>How much to trust this:</b> ${escapeHtml(conf.reason)}</p>` : ""}
        ${r.note ? `<p>${escapeHtml(r.note)}</p>` : ""}
        ${untraced.length ? `<p class="ai-warn">Check before acting: these figures could not be traced to the data: ${untraced.map(escapeHtml).join(", ")}.</p>` : ""}
        <p>Groups with fewer than 3 candidates show counts only. "All forms filled" means the candidate completed every form.
          Advice is a starting point for a decision, not the decision.</p>
      </div>`;
  }

  function showReport(r) {
    ai.current = r;
    aiShell(reportHtml(r));
  }

  async function openSaved(id) {
    ai.current = await apiFetch(`/admin/dashboard/ai-reports/${encodeURIComponent(id)}`);
    showReport(ai.current);
  }

  async function openAi() {
    openModal("aiModal");
    aiShell(`<div class="ai-empty"><p>Loading…</p></div>`);
    ai.list = await apiFetch("/admin/dashboard/ai-reports");
    return showLatest();
  }

  function showLatest() {
    const latest = ai.list.find(r => r.period_days === ai.days) || ai.list[0];
    if (latest) return openSaved(latest.id);
    ai.current = null;
    aiShell(`<div class="ai-empty">
      <p><b>No saved report.</b></p>
      <p>Click <b>Generate report</b> and pick a period for a written analysis: invited vs all forms filled, which
        candidates to target (fresher, experienced, consultant), which months and places to hire in, where the
        process is slow, salary asks, and what to do next.</p></div>`);
  }

  // The bin deletes at once, no confirmation: the menu stays open so more can go.
  async function deleteOne(id) {
    await apiFetch(`/admin/dashboard/ai-reports/${encodeURIComponent(id)}`, { method: "DELETE" });
    ai.list = ai.list.filter(r => r.id !== id);
    ai.menuOpen = ai.list.length > 0;
    if (ai.current && ai.current.id === id) {
      ai.current = null;
      return showLatest();
    }
    aiShell(ai.current ? reportHtml(ai.current) : document.getElementById("aiContent").innerHTML);
  }

  async function deleteAll() {
    if (!confirm(`Delete all ${ai.list.length} saved reports? This cannot be undone.`)) return;
    await apiFetch("/admin/dashboard/ai-reports", { method: "DELETE" });
    ai.current = null;
    ai.list = [];
    ai.menuOpen = false;
    return showLatest();
  }

  async function generateAi() {
    ai.busy = true;
    aiShell(`<div class="ai-empty"><div class="ai-spin"></div>
      <p><b>Analysing the hiring data for ${escapeHtml(aiPeriodText())}…</b></p>
      <p>This usually takes 15–40 seconds.</p></div>`);
    try {
      const r = await apiFetch(`/admin/dashboard/ai-report?days=${ai.days}`, { method: "POST" });
      ai.busy = false;
      ai.list = await apiFetch("/admin/dashboard/ai-reports");
      showReport(r);
    } catch (err) { aiError(err); }
  }

  function copyAi() {
    const r = ai.current; if (!r) return;
    const rep = r.report, titles = r.section_titles || {};
    const lines = [`AI hiring report: ${periodName(r.period_days)} (${fmtDateTime(r.created_at)})`, "",
      rep.headline, "", "IN SHORT", ...(rep.summary || []).map(x => `- ${x}`), "",
      "WHAT TO DO NEXT", ...(rep.actions || []).map((a, i) => `${i + 1}. [${a.priority}] ${a.action}${a.why ? ` (${a.why})` : ""}`)];
    for (const [k, sec] of Object.entries(rep.sections || {})) {
      lines.push("", (titles[k] || k).toUpperCase(), sec.verdict, ...(sec.points || []).map(x => `- ${x}`));
    }
    if (rep.confidence?.reason) lines.push("", `Confidence: ${rep.confidence.level}. ${rep.confidence.reason}`);
    navigator.clipboard.writeText(lines.join("\n")).then(() => {
      const b = document.getElementById("aiCopy");
      if (b) { b.textContent = "Copied"; setTimeout(() => { b.textContent = "Copy text"; }, 1500); }
    }, () => alert("Could not copy. Select the text and copy it instead."));
  }

  // ------------------------------------------------------------------ Load + wiring
  function render() {
    const d = state.data;
    document.getElementById("updated").textContent =
      `Showing ${periodText()} · updated ${fmtDateTime(d.generated_at)}`;
    document.querySelectorAll(".dash-period button").forEach(b =>
      b.setAttribute("aria-pressed", String(Number(b.dataset.days) === state.days)));
    renderKpis(d.kpis, d.thresholds);
    renderTrend(d.trend);
    renderFunnel(d.funnel, d.kpis.invited);
    renderTurnaround(d.turnaround);
    renderGeo(d.locations);
    renderMix(d);
    renderAttention(d);
    renderWorkload(d.workload);
    renderHealth(d);
    renderActivity(d);
  }

  // Quick period clicks can return out of order: only the latest request renders.
  let loadSeq = 0;
  async function load() {
    const seq = ++loadSeq;
    const updated = document.getElementById("updated");
    updated.textContent = "Loading…";
    document.querySelectorAll(".dash-period button").forEach(b =>
      b.setAttribute("aria-pressed", String(Number(b.dataset.days) === state.days)));
    try {
      const data = await apiFetch(`/admin/dashboard?days=${state.days}`);
      if (seq !== loadSeq) return;
      state.data = data;
      render();
    } catch (err) {
      if (seq !== loadSeq) return;
      updated.textContent = state.data ? `Showing ${periodText()} · could not refresh` : "";
      throw err;
    }
  }

  root.querySelector(".dash-period").onclick = e => {
    const b = e.target.closest("button[data-days]");
    if (!b) return;
    state.days = Number(b.dataset.days);
    sessionStorage.setItem("dashDays", String(state.days));
    load().catch(err => alert(err.message));
  };
  document.getElementById("refreshBtn").onclick = () => load().catch(err => alert(err.message));
  document.getElementById("aiReportBtn").onclick = () => openAi().catch(aiError);
  document.getElementById("aiModal").addEventListener("click", e => {
    if (ai.menuOpen && !e.target.closest("#aiPick")) {
      ai.menuOpen = false;
      document.querySelector("#aiPick .ai-pick-menu")?.classList.add("hidden");
      document.getElementById("aiPickBtn")?.setAttribute("aria-expanded", "false");
    }
    if (ai.genOpen && !e.target.closest("#aiGen")) {
      ai.genOpen = false;
      document.querySelector(".ai-gen-menu")?.classList.add("hidden");
      document.getElementById("aiGenerate")?.setAttribute("aria-expanded", "false");
    }
    if (e.target.id === "aiModal" && !ai.busy) closeModal("aiModal");
  });
  root.addEventListener("click", e => {
    const b = e.target.closest("[data-journey]");
    if (b) openJourney(b.dataset.journey).catch(err => { closeModal("journeyModal"); alert(err.message); });
  });
  document.getElementById("journeyModal").addEventListener("click", e => {
    if (e.target.id === "journeyModal") closeModal("journeyModal");
  });
  document.addEventListener("keydown", e => {
    if (e.key !== "Escape") return;
    closeModal("journeyModal");
    if (!ai.busy) closeModal("aiModal");
  });
  // Shared hover tooltip for bars (data-tip holds escaped, trusted markup built above).
  root.addEventListener("mousemove", e => {
    const el = e.target.closest("[data-tip]");
    if (el) showTip(el.dataset.tip, e); else if (!e.target.closest("#hit")) hideTip();
  });
  root.addEventListener("mouseleave", hideTip);
  window.addEventListener("scroll", hideTip, { passive: true, capture: true });
  let resizeTimer;
  window.addEventListener("resize", () => {
    clearTimeout(resizeTimer);
    resizeTimer = setTimeout(() => state.data && renderTrend(state.data.trend), 150);
  });

  if (!PERIOD_OPTIONS.some(p => p[0] === state.days)) state.days = 90;
  await load();
}
