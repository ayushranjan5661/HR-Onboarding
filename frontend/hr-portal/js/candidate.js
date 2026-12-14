requireAuth();   // every staff role reaches this page; the server scopes what it returns
document.getElementById("whoami").textContent = getName();
document.getElementById("whoamiAvatar").textContent = getName().charAt(0).toUpperCase();
applyRoleNav();  // send Managers / Super Admin back to their own candidate list

const candidateId = new URLSearchParams(window.location.search).get("id");
let currentData = null;
// What HR has opened for the candidate to correct, plus what may be opened.
// Populated by loadEditAccess(); render() reads it, so it is fetched first.
let editAccess = { submitted: {}, grantable: {}, permissions: [] };
// Whole-form edit mode, tracked per card and limited to one card at a time.
// PROFILE fields are shown inside the CIF card, so they follow CIF's mode.
const editModes = { CIF: false, DOCUMENT_COLLECTION: false, REFERENCE_CHECK: false,
                    BGV: false, ONDEMAND: false };

const FORM_TITLES = {
  CIF: "Candidate Details (CIF)",
  DOCUMENT_COLLECTION: "Document Collection Form",
  REFERENCE_CHECK: "Referee Check Form",
  DECLARATION: "Declaration Form for Pending Documents",
  BGV: "Background Verification Form",
  ONDEMAND: "Consultant Form",
};
// The CIF card is static markup; the follow-up cards are built by render().
const FORM_CARD_ID = { CIF: "cifCard", DOCUMENT_COLLECTION: "card-DOCUMENT_COLLECTION",
                       REFERENCE_CHECK: "card-REFERENCE_CHECK",
                       DECLARATION: "card-DECLARATION", BGV: "card-BGV",
                       ONDEMAND: "card-ONDEMAND" };
const FORM_DOCS_ID = { CIF: "cifDocs", DOCUMENT_COLLECTION: "docs-DOCUMENT_COLLECTION",
                       REFERENCE_CHECK: "docs-REFERENCE_CHECK",
                       DECLARATION: "docs-DECLARATION", BGV: "docs-BGV",
                       ONDEMAND: "docs-ONDEMAND" };
const TYPE_LABELS = { FRESHER: "Fresher / Trainee", ONDEMAND: "Consultant" };
// Consultant sub-types; mirrors CONSULTANT_TYPES in backend/app/form_definitions.py.
const CONSULTANT_TYPES = {
  C2C_FULLTIME: "Corp to Corp (Full Time)",
  C2C_ONDEMAND: "Corp to Corp (On Demand)",
  FULLTIME: "Full Time Consultant",
  ONDEMAND: "On Demand Consultant",
};
// Mirrors models.CIF_CONSULTANT_TYPES: these fill the CIF, then Document
// Collection, then the Consultant form. Other consultant types: Consultant form only.
const CIF_CONSULTANT_TYPES = new Set(["FULLTIME"]);
const isCifConsultant = c => c.candidate_type === "ONDEMAND" && CIF_CONSULTANT_TYPES.has(c.consultant_type)
  && c.submissions.some(s => s.form_type === "CIF");   // none: Full Time from before this flow

async function saveConsultantType(sel) {
  const previous = currentData.consultant_type || "ONDEMAND";
  sel.disabled = true;
  try {
    const res = await apiFetch(`/hr/candidates/${currentData.id}/consultant-type`, {
      method: "POST", body: JSON.stringify({ consultant_type: sel.value }),
    });
    // The type can change which forms the candidate fills, so reload it all.
    await load();
    await showAlert(res.detail, { title: "Consultant type saved" });
  } catch (err) {
    sel.value = previous;
    await showAlert(err.message, { title: "Could not save", danger: true });
  } finally {
    sel.disabled = false;
  }
}

// Inline editors for the candidate's name and email (their Login ID), one row each.
const IDENTITY_FIELDS = {
  name: { label: "Name", type: "text", maxlength: 150, placeholder: "Full name" },
  email: { label: "Login ID", type: "email", maxlength: 255, placeholder: "Email" },
};
const identityRowHtml = {};

function cancelIdentity(field) {
  document.getElementById(`identityRow-${field}`).innerHTML = identityRowHtml[field];
}

function editIdentity(field) {
  const f = IDENTITY_FIELDS[field];
  const row = document.getElementById(`identityRow-${field}`);
  identityRowHtml[field] = row.innerHTML;
  row.innerHTML = `
    <div class="fname">${f.label}</div>
    <div class="fval">
      <input id="identityInput-${field}" type="${f.type}" maxlength="${f.maxlength}"
        value="${escapeHtml(currentData[field])}" placeholder="${f.placeholder}"
        style="padding:6px 10px;border:1px solid #d1d5db;border-radius:6px;min-width:260px;"
        onkeydown="if (event.key === 'Enter') saveIdentity('${field}');
                   if (event.key === 'Escape') cancelIdentity('${field}');">
    </div>
    <div class="field-actions">
      <button class="btn btn-small" id="identitySave-${field}" onclick="saveIdentity('${field}')">Save</button>
      <button class="btn btn-outline btn-small" onclick="cancelIdentity('${field}')">Cancel</button>
    </div>`;
  document.getElementById(`identityInput-${field}`).focus();
}

async function saveIdentity(field) {
  const value = document.getElementById(`identityInput-${field}`).value.trim();
  if (!value) {
    await showAlert(`${IDENTITY_FIELDS[field].label} cannot be empty.`,
                    { title: "Could not save", danger: true });
    return;
  }
  const name = field === "name" ? value : currentData.name;
  const email = field === "email" ? value : currentData.email;
  if (email.toLowerCase() !== (currentData.email || "").toLowerCase()) {
    const ok = await showConfirm(
      `The candidate will sign in with ${email} instead of ${currentData.email}. ` +
      "Their password and login link stay the same. Records already in Zoho are not changed.",
      { title: "Change login email?", confirmText: "Change email" });
    if (!ok) return;
  }
  const btn = document.getElementById(`identitySave-${field}`);
  btn.disabled = true;
  try {
    const res = await apiFetch(`/hr/candidates/${currentData.id}/identity`, {
      method: "POST", body: JSON.stringify({ name, email }),
    });
    currentData.name = res.name;
    currentData.email = res.email;
    render();
    loadAudit().catch(() => {});
    await showAlert(res.detail, { title: "Candidate updated" });
  } catch (err) {
    btn.disabled = false;
    await showAlert(err.message, { title: "Could not save", danger: true });
  }
}

// Values long enough that a single-line input is unusable.
const LONG_TEXT_FIELDS = new Set([
  "current_address", "permanent_address", "skills_technologies",
  "technical_certifications", "understanding_of_levelshift", "aspirations",
  "other_offers", "declaration_place", "message_to_hiring_team",
]);

// label: the server's stage_label (last submitted form + status), if given.
function badge(stage, label) {
  return `<span class="badge badge-${stage.toLowerCase()}">${escapeHtml(label || stage.replaceAll("_", " "))}</span>`;
}

// Escapes quotes too, so values are safe inside attributes (title=, href=), not just text.
function escapeHtml(str) {
  return String(str ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
}

// Replaces native confirm() with an in-page modal — native dialogs are
// positioned by the browser/OS, not the page, so they can't be centered or
// styled and end up landing wherever the browser feels like. Returns a
// Promise<boolean>, so call sites just `if (!await showConfirm(...)) return;`
// in place of the old `if (!confirm(...)) return;`.
function showConfirm(message, { title = "Please confirm", confirmText = "Confirm", danger = false } = {}) {
  const modal = document.getElementById("confirmModal");
  const okBtn = document.getElementById("confirmOkBtn");
  const cancelBtn = document.getElementById("confirmCancelBtn");
  document.getElementById("confirmTitle").textContent = title;
  document.getElementById("confirmMessage").textContent = message;
  okBtn.textContent = confirmText;
  okBtn.className = `btn ${danger ? "btn-danger" : "btn-primary"}`;
  modal.classList.remove("hidden");
  okBtn.focus();

  return new Promise((resolve) => {
    function done(result) {
      modal.classList.add("hidden");
      okBtn.removeEventListener("click", onOk);
      cancelBtn.removeEventListener("click", onCancel);
      document.removeEventListener("keydown", onKey);
      resolve(result);
    }
    function onOk() { done(true); }
    function onCancel() { done(false); }
    // Enter confirms, Escape cancels; a focused Cancel keeps its own Enter.
    function onKey(e) {
      if (e.key === "Escape") { e.preventDefault(); done(false); }
      else if (e.key === "Enter" && e.target !== cancelBtn) { e.preventDefault(); done(true); }
    }
    okBtn.addEventListener("click", onOk);
    cancelBtn.addEventListener("click", onCancel);
    document.addEventListener("keydown", onKey);
  });
}

// Same centred modal, one button: the replacement for native alert(), which
// the browser renders at the top of the viewport with a "127.0.0.1:5500 says"
// prefix. Resolves once dismissed, so callers can `await` it.
function showAlert(message, { title = "Done", okText = "OK", danger = false } = {}) {
  const modal = document.getElementById("confirmModal");
  const okBtn = document.getElementById("confirmOkBtn");
  const cancelBtn = document.getElementById("confirmCancelBtn");
  document.getElementById("confirmTitle").textContent = title;
  document.getElementById("confirmMessage").textContent = message;
  okBtn.textContent = okText;
  okBtn.className = `btn ${danger ? "btn-danger" : "btn-primary"}`;
  cancelBtn.classList.add("hidden");          // nothing to cancel — just acknowledge
  modal.classList.remove("hidden");

  return new Promise((resolve) => {
    function done() {
      modal.classList.add("hidden");
      cancelBtn.classList.remove("hidden");   // restore it for the next showConfirm
      okBtn.removeEventListener("click", done);
      document.removeEventListener("keydown", onKey);
      resolve();
    }
    function onKey(e) {
      if (e.key === "Enter" || e.key === "Escape") { e.preventDefault(); done(); }
    }
    okBtn.addEventListener("click", done);
    document.addEventListener("keydown", onKey);
    okBtn.focus();
  });
}

// Errors are not awaited at the call sites: the modal goes up while the page
// restores button state behind it, exactly as native alert() allowed.
function showError(message) {
  return showAlert(message, { title: "Something went wrong", danger: true });
}

// One field row: value stored in a relational column. Every form is edited as
// a whole (one Edit button in the card header) rather than field by field, so
// a row is either read-only text or — with `opts.editing` — an input.
function fieldRow(form, field, value, opts = {}) {
  const { editing = false, label = labelFor(field) } = opts;
  const hasValue = value !== null && value !== undefined && value !== "";
  if (editing) {
    const v = escapeHtml(String(value ?? ""));
    const attrs = `class="edit-input" data-edit-form="${form}" data-edit-field="${field}" data-orig="${v}"`
      + (isDateField(field) ? " data-date" : "");
    return `
      <div class="field-row">
        <div class="fname">${escapeHtml(label)}</div>
        <div class="fval">${LONG_TEXT_FIELDS.has(field)
          ? `<textarea rows="2" ${attrs}>${v}</textarea>`
          : `<input type="text" ${attrs} value="${v}">`}</div>
      </div>`;
  }
  return `
    <div class="field-row">
      <div class="fname">${escapeHtml(label)}</div>
      <div class="fval ${hasValue ? "" : "empty"}">${hasValue ? escapeHtml(String(value)) : "Not provided"}</div>
    </div>`;
}

function fieldRows(form, fieldList, data, opts = {}) {
  if (!fieldList.length) return "";   // e.g. Document Collection — uploads only
  if (!data) return "<p style='color:#6b7280'>Not submitted yet.</p>";
  return fieldList.map(f => fieldRow(form, f, data[f], opts)).join("");
}

// Reference Check: candidate details, then each reference in its own box.
const REF_BOX_LABELS = { name: "Referee Name", title: "Title", email: "Referee Mail ID",
                         phone: "Referee Phone No." };
function refCheckRows(data, opts = {}) {
  if (!data) return "<p style='color:#6b7280'>Not submitted yet.</p>";
  const rows = list => list.map(f => fieldRow("REFERENCE_CHECK", f, data[f], opts)).join("");
  const box = n => `
    <div class="ref-box">
      <h4>Referee Detail ${n}</h4>
      ${Object.entries(REF_BOX_LABELS).map(([k, label]) =>
        fieldRow("REFERENCE_CHECK", `ref${n}_${k}`, data[`ref${n}_${k}`], { ...opts, label })).join("")}
      ${opts.editing ? "" : refereeFeedbackBlock((opts.referee || []).find(r => r.ref_index === n))}
    </div>`;
  return rows(["candidate_name", "reference_check_date", "position_applied_for",
               "message_to_hiring_team", "declaration_accepted"])
    + box(1) + box(2);
}

// Under each reference: the link to their own feedback form, and the answers
// once they submit it (see backend app/referee_links.py).
const REFEREE_QUESTIONS = [
  ["relationship_with_candidate", "Relationship with the candidate"],
  ["candidate_strengths", "Strengths"],
  ["candidate_development_areas", "Development areas"],
];
const REFEREE_RATINGS = [
  ["rating_reliability", "Reliability"], ["rating_punctuality", "Punctuality"],
  ["rating_attendance", "Attendance"], ["rating_professionalism", "Professionalism"],
];
function refereeFeedbackBlock(fb) {
  if (!fb) return "";
  const url = escapeHtml(fb.form_url);
  const link = `
    <div class="referee-link">
      <span class="fname">Referee Form Link</span>
      <a href="${url}" target="_blank" rel="noopener">${url}</a>
      <button class="btn btn-outline btn-small" type="button"
              data-url="${url}" onclick="copyRefereeLink(this, this.dataset.url)">Copy Link</button>
    </div>`;
  if (!fb.submitted) {
    return link + `<div class="referee-status">Waiting for the referee to submit feedback.</div>`;
  }
  const a = fb.answers || {};
  const row = (label, v) => `
    <div class="field-row">
      <div class="fname">${escapeHtml(label)}</div>
      <div class="fval ${v ? "" : "empty"}">${v ? escapeHtml(String(v)) : "Not provided"}</div>
    </div>`;
  const when = fb.submitted_at ? new Date(fb.submitted_at).toLocaleString() : "";
  return link + `
    <div class="referee-feedback">
      <h5>Referee Feedback <span class="badge badge-approved">SUBMITTED</span>
        ${when ? `<small>${escapeHtml(when)}</small>` : ""}</h5>
      ${REFEREE_QUESTIONS.map(([k, label]) => row(label, a[k])).join("")}
      ${REFEREE_RATINGS.map(([k, label]) => row(`${label} (1-4)`, a[k])).join("")}
      ${row("Additional comments", a.additional_comments)}
    </div>`;
}

// The PDF endpoint needs the Authorization header, so fetch it as a blob and
// hand it to the browser as a download.
async function downloadReferencePdf(btn) {
  return downloadPdf(btn, "reference-check", "Referee_Check.pdf");
}

async function downloadDeclarationPdf(btn) {
  return downloadPdf(btn, "declaration", "Declaration Form for Pending Documents.pdf");
}

// The Document Collection's key documents: had now, or promised by a date.
// Mirrors DOC_PENDING_DOCS in backend/app/form_definitions.py.
const PENDING_DOCS = [
  ["semester_marksheets", "Individual semester mark statements"],
  ["consolidated_provisional", "Consolidated mark statement & Provisional certificate"],
  ["degree_certificate", "Degree Certificate"],
  ["pan_card", "PAN Card"],
  ["relieving_experience", "Relieving Letter & Experience Letter"],
];

function pendingDocsTable(c) {
  const d = c.declaration_details;
  if (!d) return "";
  const rows = PENDING_DOCS.filter(([k]) => d[`${k}_pending`]).map(([k, label]) => {
    const pending = d[`${k}_pending`] === "Yes";
    const extra = k === "semester_marksheets" && pending && d.pending_semesters
      ? ` <span style="color:#6b7280;">(${escapeHtml(d.pending_semesters)})</span>` : "";
    return `<tr><td>${escapeHtml(label)}${extra}</td>
      <td><span class="badge ${pending ? "badge-submitted" : "badge-approved"}">${pending ? "Pending" : "Uploaded"}</span></td>
      <td>${pending ? escapeHtml(toDisplayDate(d[`${k}_expected_date`]) || "-") : ""}</td></tr>`;
  });
  if (!rows.length) return "";
  const anyPending = PENDING_DOCS.some(([k]) => d[`${k}_pending`] === "Yes");
  return `<div class="pending-docs" style="margin:12px 0;">
      <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;">
        <h4 style="margin:0;">Key documents${anyPending ? " &mdash; declaration" : ""}</h4>
        ${anyPending ? `<button class="btn btn-outline btn-small" onclick="downloadDeclarationPdf(this)">Declaration PDF</button>` : ""}
      </div>
      <div style="overflow-x:auto;margin-top:8px;">
        <table>
          <thead><tr><th>Document</th><th>Status</th><th>Expected by</th></tr></thead>
          <tbody>${rows.join("")}</tbody>
        </table>
      </div>
      ${anyPending ? `<p style="color:#6b7280;font-size:0.82rem;margin:6px 0 0;">Accepted the undertaking on ${escapeHtml(d.declaration_date || "-")}. Publishing the documents to Zoho also writes these to the New Joiner Documents Track.</p>` : ""}
    </div>`;
}

// Where the pending documents stand in Zoho's New Joiner Documents Track.
function declarationZohoLine(c) {
  const d = c.declaration_details;
  const pending = d && PENDING_DOCS.some(([k]) => d[`${k}_pending`] === "Yes");
  if (c.zoho_decl_record_id) {
    const when = c.zoho_decl_synced_at ? ` (${new Date(c.zoho_decl_synced_at).toLocaleString()})` : "";
    return `<p style="color:#6b7280;font-size:0.88rem;">Pending documents: New Joiner Documents Track record <code>${escapeHtml(c.zoho_decl_record_id)}</code>, last synced${when}.</p>`
      + (c.zoho_decl_last_error ? `<div style="color:var(--danger);font-size:0.85rem;">Last New Joiner Documents Track write failed: ${escapeHtml(c.zoho_decl_last_error)}</div>` : "");
  }
  if (c.zoho_decl_last_error) {
    return `<div style="color:var(--danger);font-size:0.85rem;">New Joiner Documents Track write failed: ${escapeHtml(c.zoho_decl_last_error)}</div>`;
  }
  return pending
    ? `<p style="color:#6b7280;font-size:0.88rem;">The candidate has pending documents: publishing also creates their New Joiner Documents Track record.</p>`
    : "";
}

async function downloadDocCollectionPdf(btn) {
  return downloadPdf(btn, "document-collection", "Document_Collection.pdf");
}

async function downloadOnDemandPdf(btn) {
  return downloadPdf(btn, "ondemand", "Consultant Form.pdf");
}

async function downloadCifPdf(btn) {
  return downloadPdf(btn, "cif", "CIF.pdf");
}

async function downloadPdf(btn, path, fallbackName) {
  const original = btn.textContent;
  btn.disabled = true;
  btn.textContent = "Preparing…";
  try {
    const res = await fetch(`${API_BASE}/hr/candidates/${candidateId}/${path}/pdf`, {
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
    a.download = match ? match[1] : fallbackName;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 10000);
  } catch (err) {
    await showAlert(err.message, { title: "Download failed" });
  } finally {
    btn.disabled = false;
    btn.textContent = original;
  }
}

async function copyRefereeLink(btn, url) {
  try {
    await navigator.clipboard.writeText(url);
    const original = btn.textContent;
    btn.textContent = "Copied!";
    setTimeout(() => { btn.textContent = original; }, 1500);
  } catch {
    window.prompt("Copy the referee form link:", url);
  }
}

// Repeating-row table (education / employment / references). In edit mode every
// cell becomes an input; the per-row Delete button is shown only when
// `opts.showDelete` is set, so the read-only CIF view stays free of buttons.
function rowTable(title, tableName, columns, rows, opts = {}) {
  const { editing = false, showDelete = false, computed = [] } = opts;
  const header = `<h4 style="margin:16px 0 4px;font-size:0.85rem;color:#6b7280;">${title.toUpperCase()}</h4>`;
  if (!rows || !rows.length) {
    return `${header}<div class="fval empty" style="padding:4px 0 8px;">No entries provided</div>`;
  }
  const cell = (r, c) => {
    const v = escapeHtml(String(r[c] ?? ""));
    return editing
      ? `<input type="text" class="edit-input" data-row-table="${tableName}" data-row-id="${r.id}"
          data-row-col="${c}" data-orig="${v}" ${isDateField(c) ? "data-date" : ""} value="${v}">`
      : v;
  };
  // Derived columns (e.g. how long a job ran) are read-only even in edit
  // mode — they restate the row's own dates, so there is nothing to type.
  const derivedCell = (r, spec) => {
    const v = spec.value(r);
    return v ? escapeHtml(v) : `<span class="fval empty">&mdash;</span>`;
  };
  const hasActionCol = editing || showDelete;
  return `${header}
    <div style="overflow-x:auto;margin-bottom:8px;">
      <table>
        <thead><tr>${columns.map(c => `<th>${labelFor(c)}</th>`).join("")}${
          computed.map(spec => `<th>${escapeHtml(spec.label)}</th>`).join("")}${
          hasActionCol ? "<th></th>" : ""}</tr></thead>
        <tbody>${rows.map(r => `
          <tr style="cursor:default;">
            ${columns.map(c => `<td>${cell(r, c)}</td>`).join("")}
            ${computed.map(spec => `<td>${derivedCell(r, spec)}</td>`).join("")}
            ${hasActionCol ? `<td>${showDelete
              ? `<button class="btn btn-outline btn-small" onclick="deleteRow('${tableName}', ${r.id})">Delete</button>`
              : ""}</td>` : ""}
          </tr>`).join("")}
        </tbody>
      </table>
    </div>`;
}

// How long each job ran, from the row's own From/To dates.
const TENURE_COLUMN = {
  label: "Duration",
  value: r => humanizeMonths(monthSpan(r.from_date, r.to_date, r.currently_working)),
};


// The five BGV verification sections, each a repeating table with per-row delete.
function bgvTables(c, opts = {}) {
  const tables = c.bgv_tables || {};
  return Object.keys(BGV_TABLE_TITLES).map(key =>
    rowTable(BGV_TABLE_TITLES[key], key, BGV_TABLE_COLUMNS[key], tables[key], opts)
  ).join("");
}

// Checklist: for every expected upload on this form, show whether the
// candidate submitted it — with a download button when they did. In edit mode
// each row also gets a file picker (replace / attach) and a Remove button;
// files upload immediately, since a <input type=file> selection can't be held
// across the re-render that Save triggers.
function docActions(formType, fieldKey, doc, editing, fileAvailable = true) {
  const buttons = [];
  if (doc && fileAvailable) {
    buttons.push(`<button class="btn btn-outline btn-small" onclick="viewDoc(event, ${doc.id})">View</button>`);
    // Download is a read-mode action — edit mode is for changing the file, not
    // taking a copy of it, so the row stays down to View / Replace / Remove.
    if (!editing) {
      buttons.push(`<button class="btn btn-outline btn-small" onclick="downloadDoc(event, ${doc.id})">Download</button>`);
    }
  }
  if (editing) {
    const inputId = `docUpload_${formType}_${fieldKey}`;
    buttons.push(`
      <input type="file" id="${inputId}" class="hidden"
        accept="image/jpeg,image/png,image/gif,image/webp,application/pdf,.doc,.docx"
        onchange="uploadDoc('${formType}', '${fieldKey}', this)">
      <button class="btn btn-outline btn-small"
        onclick="document.getElementById('${inputId}').click()">${doc ? "Replace" : "Attach"}</button>`);
    if (doc) {
      buttons.push(`<button class="btn btn-outline btn-small" onclick="removeDoc('${formType}', ${doc.id})">Remove</button>`);
    }
  }
  return buttons.length ? `<div class="field-actions">${buttons.join("")}</div>` : "";
}

// What the OCR document check made of the file (score 0-100). A MATCH is
// shown quietly; anything else is the reason this line exists — a PAN card
// in the Aadhaar slot should be obvious from the checklist, not from opening
// the file.
const _DOC_CHECK_STYLE = {
  MATCH:     { cls: "match",    icon: "✅", label: "Verified" },
  UNCERTAIN: { cls: "uncertain", icon: "⚠️", label: "Please verify" },
  MISMATCH:  { cls: "mismatch", icon: "❌", label: "Wrong document?" },
};

// Splits on `sep` only outside parentheses — evidence labels such as
// "Class 10 (SSC / SSLC / …)" carry their own brackets.
function _splitTopLevel(text, sep) {
  const parts = [];
  let depth = 0, start = 0;
  for (let i = 0; i < text.length; i++) {
    const ch = text[i];
    if (ch === "(") depth++;
    else if (ch === ")") depth = Math.max(0, depth - 1);
    else if (depth === 0 && text.startsWith(sep, i)) {
      parts.push(text.slice(start, i));
      start = i + sep.length;
      i += sep.length - 1;
    }
  }
  parts.push(text.slice(start));
  return parts;
}

// The stored note reads "Looks like X (score 85%: sign; sign; sign)." —
// pull the signs out into chips and drop the inline score, which is shown
// once as a pill instead. Brackets are matched by depth, not by the first
// ")", since the signs can contain their own. Notes written before the
// "; " separator used ", ".
function _splitDocNote(note) {
  let evidence = [];
  let message = note;
  const re = /\s*\(score\s+\d+%/g;
  let m;
  while ((m = re.exec(message))) {
    let depth = 1, i = m.index + m[0].length;
    for (; i < message.length && depth; i++) {
      if (message[i] === "(") depth++;
      else if (message[i] === ")") depth--;
    }
    const inner = message.slice(m.index + m[0].length, depth ? i : i - 1);
    if (!evidence.length && inner.startsWith(":")) {
      const signs = inner.slice(1).trim();
      evidence = _splitTopLevel(signs, signs.includes("; ") ? "; " : ", ")
        .map(s => s.replace(/^only\s+/, "").trim()).filter(Boolean);
    }
    message = message.slice(0, m.index) + message.slice(i);
    re.lastIndex = m.index;
  }
  message = message
    .replace(/\s*\(\d+%\)/g, "")
    .replace(/\s+([.,])/g, "$1")
    .trim();
  return { message, evidence };
}

function docCheckBadge(doc) {
  const style = _DOC_CHECK_STYLE[doc.ai_status];
  if (!style) {
    // Uploaded before the check existed, or the file could not be read.
    // Say so rather than leave a gap HR might read as "fine".
    if (doc.ai_status == null && docCheckPolling) {
      return `<div class="doc-check doc-check--none">
        <div class="doc-check__head"><span>⏳</span><strong>Checking…</strong></div>
        <div class="doc-check__msg">The result appears here automatically.</div></div>`;
    }
    const why = doc.ai_status === "UNVERIFIED" ? escapeHtml(doc.ai_note || "Could not be checked.")
                                                : "Not checked yet — use “Re-check documents”.";
    return `<div class="doc-check doc-check--none">
      <div class="doc-check__head"><span>◌</span><strong>Not checked</strong></div>
      <div class="doc-check__msg">${why}</div></div>`;
  }
  const { message, evidence } = _splitDocNote(doc.ai_note || "");
  const score = doc.ai_confidence != null
    ? `<span class="doc-check__score">${doc.ai_confidence}% match</span>` : "";
  const chips = evidence.length
    ? `<div class="doc-check__found"><span class="doc-check__found-label">Found:</span>${
        evidence.map(e => `<span class="doc-check__chip">${escapeHtml(e)}</span>`).join("")}</div>`
    : "";
  return `<div class="doc-check doc-check--${style.cls}">
    <div class="doc-check__head"><span>${style.icon}</span><strong>${style.label}</strong>${score}</div>
    ${message ? `<div class="doc-check__msg">${escapeHtml(message)}</div>` : ""}
    ${chips}</div>`;
}

// ---- Live updates ----
// The page watches the candidate record so HR never has to press F5: when the
// candidate submits or edits a form, or a background document check lands,
// the page redraws itself. Faster while document checks are pending (they
// land seconds-to-minutes after a submit).
//
// A redraw would wipe whatever HR is in the middle of, so while HR is busy
// (a card in edit mode, a dialog open, focus in a field, or a field typed
// into but not saved) a "Candidate updated" banner offers the reload instead.
const LIVE_POLL_MS = 10000;
const LIVE_POLL_PENDING_MS = 5000;
const DOC_POLL_MAX_MS = 10 * 60 * 1000;   // stop saying "Checking…" after this
let docCheckPolling = false;
let docPollStarted = 0;
let liveTimer = null;
let serverSnapshot = null;   // JSON of the last record drawn from the server

function hasPendingDocChecks(docs) {
  return (docs || []).some(d => d.ai_status == null && d.file_available !== false);
}

// Call before drawing fresh data, so pending badges read "Checking…" at once.
function armDocCheckPoll() {
  docCheckPolling = !!currentData && hasPendingDocChecks(currentData.documents);
  docPollStarted = Date.now();
}

function hrIsBusy() {
  if (Object.values(editModes).some(Boolean)) return true;
  if (document.querySelector(".modal-backdrop:not(.hidden)")) return true;
  const a = document.activeElement;
  if (a && (a.isContentEditable || ["INPUT", "TEXTAREA", "SELECT"].includes(a.tagName))) return true;
  // Typed into but not saved (value differs from what the page drew).
  for (const el of document.querySelectorAll("textarea, input")) {
    if (el.type === "file" || el.type === "hidden") continue;
    if (el.type === "checkbox" || el.type === "radio") {
      if (el.checked !== el.defaultChecked) return true;
    } else if (el.value !== el.defaultValue) return true;
  }
  return false;
}

function showUpdateBanner(show) {
  let bar = document.getElementById("liveUpdateBanner");
  if (!show) { if (bar) bar.remove(); return; }
  if (bar) return;
  bar = document.createElement("div");
  bar.id = "liveUpdateBanner";
  bar.style.cssText = "position:fixed;top:12px;left:50%;transform:translateX(-50%);z-index:900;"
    + "background:#1f2937;color:#fff;padding:10px 16px;border-radius:8px;"
    + "box-shadow:0 4px 14px rgba(0,0,0,.25);display:flex;gap:12px;align-items:center;font-size:0.9rem;";
  bar.innerHTML = `<span>This candidate's record has been updated.</span>
    <button type="button" class="btn btn-small" id="liveUpdateReload">Reload</button>`;
  document.body.appendChild(bar);
  bar.querySelector("#liveUpdateReload").addEventListener("click", async () => {
    if (hrIsBusy() && !(await showConfirm(
        "Reloading discards changes you have not saved on this page. Reload anyway?"))) return;
    Object.keys(editModes).forEach(k => { editModes[k] = false; });
    await load();
  });
}

// Redraw from fresh data, keeping HR's place on the page.
function applyFreshRecord(fresh) {
  const y = window.scrollY;
  currentData = fresh;
  serverSnapshot = JSON.stringify(fresh);
  armDocCheckPoll();
  render();
  loadAudit().catch(() => {});
  window.scrollTo(0, y);
  showUpdateBanner(false);
}

function scheduleLivePoll() {
  clearTimeout(liveTimer);
  if (docCheckPolling && Date.now() - docPollStarted > DOC_POLL_MAX_MS) {
    docCheckPolling = false;   // badges fall back to "use Re-check documents"
    if (!hrIsBusy()) applyFreshRecord(currentData);
  }
  liveTimer = setTimeout(livePollTick, docCheckPolling ? LIVE_POLL_PENDING_MS : LIVE_POLL_MS);
}

async function livePollTick() {
  try {
    if (!document.hidden && currentData) {
      const fresh = await apiFetch(`/hr/candidates/${candidateId}`);
      if (JSON.stringify(fresh) !== serverSnapshot) {
        if (hrIsBusy()) showUpdateBanner(true);
        else applyFreshRecord(fresh);
      }
    }
  } catch (err) { /* transient — try again next tick */ }
  scheduleLivePoll();
}

// Re-run the OCR check over every document this candidate has on record —
// for uploads that predate the check, or after the rules were tuned.
async function recheckDocs(btn) {
  const original = btn.textContent;
  btn.disabled = true;
  btn.textContent = "Checking…";
  try {
    const res = await apiFetch(`/hr/candidates/${candidateId}/documents/recheck`, { method: "POST" });
    await load();
    await showAlert(res.detail, { title: "Documents re-checked" });
  } catch (err) {
    await showError("Could not re-check documents: " + err.message);
  } finally {
    btn.disabled = false;
    btn.textContent = original;
  }
}

function renderDocs(allDocs, formType, opts = {}) {
  const { editing = false } = opts;
  const expected = FORM_FILE_FIELDS[formType] || [];
  if (!expected.length) return "";
  const docs = allDocs.filter(d => d.form_type === formType);
  const rows = expected.map(fieldKey => {
    const doc = docs.find(d => d.field_key === fieldKey);
    if (doc && doc.file_available === false) {
      // Recorded as submitted, but the file is gone from the server.
      return `
        <div class="field-row">
          <div class="fname">${labelFor(fieldKey)}</div>
          <div class="fval" style="color:#b45309;">⚠️ File missing on server — ${escapeHtml(doc.original_filename)}
            <div style="color:#6b7280;font-size:0.8rem;">Ask the candidate to upload this again.</div>
          </div>
          ${docActions(formType, fieldKey, doc, editing, false)}
        </div>`;
    }
    if (doc) {
      return `
        <div class="field-row">
          <div class="fname">${labelFor(fieldKey)}</div>
          <div class="fval">✅ Submitted — ${escapeHtml(doc.original_filename)}${docCheckBadge(doc)}</div>
          ${docActions(formType, fieldKey, doc, editing)}
        </div>`;
    }
    return `
      <div class="field-row">
        <div class="fname">${labelFor(fieldKey)}</div>
        <div class="fval empty">❌ Not submitted</div>
        ${docActions(formType, fieldKey, null, editing)}
      </div>`;
  }).join("");
  // Heading and the re-check action share one row; the button is a sibling
  // of the heading, not inside it, so heading styles never swallow it.
  return `
    <div style="display:flex;justify-content:space-between;align-items:center;gap:12px;margin:16px 0 4px;">
      <h4 style="margin:0;font-size:0.85rem;color:#6b7280;">UPLOADED DOCUMENTS</h4>
      <button type="button" class="btn btn-outline btn-small" onclick="recheckDocs(this)"
        title="Run the OCR document check again on every file this candidate has uploaded">
        ↻ Re-check documents</button>
    </div>${rows}`;
}


// The download endpoint needs an Authorization header, so a plain <img src>
// or <a href> can't reach it. Fetch the bytes once and render from a blob URL.
let currentPreviewUrl = null;

// Images and PDFs render inline; anything else can only be opened or saved.
function renderPreview(body, type, url) {
  if (type.startsWith("image/")) {
    body.innerHTML = `<img src="${url}" alt="" style="max-width:100%;max-height:100%;object-fit:contain;">`;
  } else if (type === "application/pdf") {
    body.innerHTML = `<iframe src="${url}" style="width:100%;height:100%;border:0;"></iframe>`;
  } else {
    body.innerHTML = `<div style="text-align:center;color:#6b7280;padding:20px;">
      This file type can't be previewed in the browser${type ? " (" + escapeHtml(type) + ")" : ""}.<br>
      Use <strong>Open in new tab</strong> instead.</div>`;
  }
}

async function fetchDocBlob(docId) {
  const res = await fetch(`${API_BASE}/hr/documents/${docId}/download`, {
    headers: { Authorization: `Bearer ${getToken()}` },
  });
  if (!res.ok) throw new Error("Could not load this file");
  return res.blob();
}

function releasePreview() {
  if (currentPreviewUrl) {
    URL.revokeObjectURL(currentPreviewUrl);
    currentPreviewUrl = null;
  }
}

function closeViewModal() {
  document.getElementById("viewModal").classList.add("hidden");
  document.getElementById("viewBody").innerHTML = "";
  releasePreview();
}

// Clicking the dark backdrop (but not the dialog) closes the preview.
document.getElementById("viewModal").addEventListener("click", (e) => {
  if (e.target.id === "viewModal") closeViewModal();
});

async function viewDoc(e, docId) {
  e.preventDefault();
  const doc = currentData.documents.find(d => d.id === docId);
  const body = document.getElementById("viewBody");
  document.getElementById("viewTitle").textContent =
    `${labelFor(doc ? doc.field_key : "")} — ${doc ? doc.original_filename : ""}`;
  document.getElementById("viewModal").classList.remove("hidden");
  body.innerHTML = "<span style='color:#6b7280'>Loading…</span>";

  try {
    releasePreview();
    const blob = await fetchDocBlob(docId);
    const type = (doc && doc.content_type) || blob.type || "";
    currentPreviewUrl = URL.createObjectURL(blob);

    renderPreview(body, type, currentPreviewUrl);

    document.getElementById("viewNewTabBtn").onclick = () => window.open(currentPreviewUrl, "_blank");
    // Same rule as the row buttons: no download offered while the form the
    // document belongs to is being edited.
    const dlBtn = document.getElementById("viewDownloadBtn");
    dlBtn.classList.toggle("hidden", !!(doc && editModes[doc.form_type]));
    dlBtn.onclick = (ev) => downloadDoc(ev, docId);
  } catch (err) {
    body.innerHTML = `<div style="color:#b91c1c;padding:20px;">${escapeHtml(err.message)}</div>`;
  }
}

async function downloadDoc(e, docId) {
  e.preventDefault();
  const doc = currentData.documents.find(d => d.id === docId);
  try {
    const blob = await fetchDocBlob(docId);
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url; a.download = doc ? doc.original_filename : `document-${docId}`; a.click();
    // Revoking synchronously can abort the save on large files — the browser
    // may still be reading from the blob URL when click() returns.
    setTimeout(() => URL.revokeObjectURL(url), 60_000);
  } catch (err) {
    showError(err.message);
  }
}

async function load() {
  // Surface failures on the page. Without this the heading sits on
  // "Loading..." forever and the cause is invisible.
  if (!candidateId) {
    showLoadError("No candidate selected — this page needs an ?id= in the URL.");
    return;
  }
  try {
    currentData = await apiFetch(`/hr/candidates/${candidateId}`);
  } catch (err) {
    showLoadError(err.message);
    return;
  }
  // Which cards get an "Allow Candidate Edit" button comes from edit-access,
  // so it has to be in hand before the first render. A failure here must not
  // blank out the candidate record — just draw it without the grant controls.
  try {
    editAccess = await apiFetch(`/hr/candidates/${candidateId}/edit-access`);
  } catch (err) { /* leave editAccess as-is */ }
  serverSnapshot = JSON.stringify(currentData);
  armDocCheckPoll();
  render();
  showUpdateBanner(false);
  scheduleLivePoll();
  loadAudit().catch(() => {});
}

function showLoadError(message) {
  document.getElementById("candName").textContent = "Could not load candidate";
  document.getElementById("candStage").innerHTML = "";
  document.getElementById("credentialsCard").classList.add("hidden");
  document.getElementById("welcomeEmailCard").classList.add("hidden");
  document.getElementById("decisionCard").classList.add("hidden");
  document.getElementById("cifCard").classList.add("hidden");
  document.getElementById("auditCard").classList.add("hidden");
  document.getElementById("zohoCard").classList.add("hidden");
  document.getElementById("zohoCandCard").classList.add("hidden");
  document.getElementById("openAccessBanner").innerHTML = "";
  document.getElementById("followupForms").innerHTML = "";
  document.getElementById("bgvForm").innerHTML = "";
  const notice = document.getElementById("rejectedNotice");
  notice.classList.remove("hidden");
  notice.innerHTML = `<strong style="color:#b91c1c;">${escapeHtml(message)}</strong>
    <div style="margin-top:8px;color:#6b7280;font-size:0.88rem;">
      The candidate may have been deleted. <a href="${roleCandidatesPage()}">Back to all candidates</a>
    </div>`;
}

function render() {
  const c = currentData;
  // showLoadError hides these; a later successful load must bring them back.
  for (const id of ["credentialsCard", "cifCard", "auditCard"]) {
    document.getElementById(id).classList.remove("hidden");
  }
  document.getElementById("candName").textContent = `${c.name} — ${c.email}`;
  const typeLabel = TYPE_LABELS[c.candidate_type] || "Permanent";
  // On-Demand Consultants have no CIF: their one form is a card below.
  const onDemand = c.candidate_type === "ONDEMAND";
  // Full Time Consultants fill the CIF and Document Collection first.
  const cifConsultant = isCifConsultant(c);
  const consultantOnly = onDemand && !cifConsultant;
  document.getElementById("cifCard").classList.toggle("hidden", consultantOnly);
  document.getElementById("candStage").innerHTML =
    `<span class="badge badge-pending" style="margin-right:6px;">${typeLabel}</span>` + badge(c.stage, c.stage_label);

  // Login credentials issued to this candidate (HR-owned; candidate cannot change them)
  document.getElementById("credentialsBody").innerHTML = `
    ${onDemand ? `<div class="field-row"><div class="fname">Consultant Type</div>
      <div class="fval"><select id="consultantTypeSel" onchange="saveConsultantType(this)"
        style="padding:6px 10px;border:1px solid #d1d5db;border-radius:6px;">
        ${Object.entries(CONSULTANT_TYPES).map(([k, v]) =>
          `<option value="${k}"${(c.consultant_type || "ONDEMAND") === k ? " selected" : ""}>${v}</option>`).join("")}
      </select></div></div>` : ""}
    <div class="field-row" id="identityRow-name"><div class="fname">Name</div>
      <div class="fval">${escapeHtml(c.name)}</div>
      <div class="field-actions">
        <button class="btn btn-outline btn-small" onclick="editIdentity('name')">Edit</button>
      </div>
    </div>
    <div class="field-row" id="identityRow-email"><div class="fname">Login ID</div>
      <div class="fval"><code>${escapeHtml(c.email)}</code></div>
      <div class="field-actions">
        <button class="btn btn-outline btn-small" onclick="editIdentity('email')">Edit</button>
      </div>
    </div>
    <div class="field-row"><div class="fname">Password</div>
      <div class="fval" id="pwdCell">${c.temp_password
        ? `<code>${escapeHtml(c.temp_password)}</code>`
        : `<span style="color:#6b7280;">Not on record for this candidate.</span>`}</div></div>
    <div class="field-row"><div class="fname">Login Link</div>
      <div class="fval"><a class="link-truncate" href="${escapeHtml(c.login_url || "")}"
        target="_blank" rel="noopener noreferrer"
        title="${escapeHtml(c.login_url || "")}">${escapeHtml(c.login_url || "—")}</a>
        ${linkExpiryNote(c.login_link_expires_at)}</div>
      <div class="field-actions">
        <button class="btn btn-outline btn-small" onclick="copyLoginLink(this)">Copy Link</button>
        <button class="btn btn-outline btn-small" onclick="regenerateLink()">New Link</button>
      </div>
    </div>
    <div style="color:#6b7280;font-size:0.82rem;padding-top:8px;">
      The login link signs the candidate straight into their form — treat it like a password.
      "New Link" issues a fresh one and immediately kills the old one.
    </div>`;

  // Rejected candidates don't need onboarding mail.
  document.getElementById("welcomeEmailCard").classList.toggle("hidden", c.stage === "REJECTED");
  // Document Collection opens only once the CIF is approved (see sendGate).
  const docsOpen = c.stage === "APPROVED_FOR_BGV" || c.stage === "ONBOARDING_COMPLETE";
  // Reference Check opens only once the documents are approved (see sendGate).
  const docSub = c.submissions.find(s => s.form_type === "DOCUMENT_COLLECTION");
  // Reference Check is a Fresher / Trainee form only.
  const refsOpen = c.candidate_type === "FRESHER" && docsOpen && docSub?.status === "APPROVED";
  applyEmailDraftVisibility();
  const emailOpts = consultantOnly ? { templates: ["ONDEMAND"], template: "ONDEMAND" }
    : cifConsultant ? {
      templates: ["CIF", ...(docsOpen ? ["DOCUMENT_COLLECTION", "ONDEMAND"] : [])],
      template: docSub?.status === "APPROVED" && c.stage === "APPROVED_FOR_BGV" ? "ONDEMAND"
        : c.stage === "APPROVED_FOR_BGV" ? "DOCUMENT_COLLECTION" : "CIF",
    } : {
    templates: ["CIF", ...(docsOpen ? ["DOCUMENT_COLLECTION"] : []),
                ...(refsOpen ? ["REFERENCE_CHECK"] : []),
                // Once the candidate has named their references, HR can mail each one.
                ...[1, 2].filter(n => c.candidate_type === "FRESHER"
                                       && (c.ref_check_details || {})[`ref${n}_email`])
                         .map(n => `REFERENCE_${n}`)],
    template: refsOpen && c.stage === "APPROVED_FOR_BGV" ? "REFERENCE_CHECK"
      : c.stage === "APPROVED_FOR_BGV" ? "DOCUMENT_COLLECTION" : "CIF",
  };
  const drawEmail = () => {
    const box = document.getElementById("welcomeEmailBody");
    c.ref_ai = refAi.result;
    c.ref_ai_loading = refAi.loading;
    // Keep whichever template HR is looking at when the AI answer arrives.
    const shown = box.dataset.weTemplate;
    renderWelcomeEmailDraft(box, c, emailOpts.templates.includes(shown)
      ? { ...emailOpts, template: shown } : emailOpts);
  };
  drawEmail();
  loadReferenceAi(c, drawEmail);

  // Decision card only when awaiting the final-interview decision
  // On-Demand decides from Approve / Reject on its own form card instead.
  document.getElementById("decisionCard").classList.toggle("hidden",
    consultantOnly || c.stage !== "CIF_SUBMITTED");

  const notice = document.getElementById("rejectedNotice");
  if (c.stage === "REJECTED") {
    notice.classList.remove("hidden");
    notice.innerHTML = `<strong style="color:#b91c1c;">Application Rejected.</strong>
      ${c.rejection_reason ? `<div style="margin-top:6px;color:#6b7280;">Reason: ${escapeHtml(c.rejection_reason)}</div>` : ""}`;
  } else {
    notice.classList.add("hidden");
  }

  // ---- Profile (shared identity fields; shown inside the CIF card) ----
  // No per-field buttons here — the CIF card has one Edit button for the whole form.
  const cifOpts = { editing: editModes.CIF };
  document.getElementById("profileFields").innerHTML = fieldRows("PROFILE", PROFILE_FIELDS, c.profile || {}, cifOpts);
  // The CIF card is static markup, so its title bar is filled in here: the
  // same Send / Withdraw controls the follow-up cards get, plus a NOT SENT
  // badge that says why a sent form has gone quiet on the candidate's side.
  const cifSub = c.submissions.find(s => s.form_type === "CIF");
  const cifPdfControl = c.cif_details && !editModes.CIF
    ? `<button class="btn btn-outline btn-small" onclick="downloadCifPdf(this)">Download PDF</button>` : "";
  document.getElementById("actions-CIF").innerHTML =
    cifPdfControl + (editModes.CIF ? "" : accessControls("CIF", cifSub, c)) + formEditControls("CIF");
  document.getElementById("cifBadge").innerHTML =
    cifSub && cifSub.status === "LOCKED"
      ? `<span class="badge badge-locked">NOT SENT</span>` : "";
  renderOpenAccess();

  // ---- AI Summary & Flags: only once the candidate has actually submitted a CIF.
  // Generated once per page visit (not on every re-render, e.g. after a field
  // edit elsewhere) so an unrelated edit doesn't trigger another LLM call.
  document.getElementById("insightsCard").classList.toggle("hidden", !c.cif_details);
  if (c.cif_details && !insightsLoaded) {
    insightsLoaded = true;
    loadInsights();
  }

  // ---- CIF: flat fields + repeating tables + uploads ----
  const cifRowOpts = { editing: editModes.CIF, showDelete: editModes.CIF };
  let cifHtml = fieldRows("CIF", CIF_FIELDS, c.cif_details, cifOpts);
  if (c.cif_details) {
    for (const [section, label] of Object.entries(EDUCATION_SECTION_LABELS)) {
      cifHtml += rowTable(label, "education", EDUCATION_COLUMNS, (c.education || {})[section], cifRowOpts);
    }
    cifHtml += rowTable("Employment Details", "employment", EMPLOYMENT_COLUMNS, c.employment,
                         { ...cifRowOpts, computed: [TENURE_COLUMN] });
    cifHtml += rowTable("References", "references", REFERENCE_COLUMNS, c.references, cifRowOpts);
  }
  document.getElementById("cifExtraFields").innerHTML = cifHtml;
  document.getElementById("cifDocs").innerHTML = renderDocs(c.documents, "CIF", cifOpts);

  // ---- Follow-up forms (BGV / Document Collection) ----
  document.getElementById("followupForms").innerHTML = "";
  document.getElementById("bgvForm").innerHTML = "";
  // Sequential order: Document Collection, then Reference Check, then BGV.
  // BGV renders into #bgvForm, the last slot on the page.
  const formSlot = type => document.getElementById(type === "BGV" ? "bgvForm" : "followupForms");
  const followupConfig = {
    DOCUMENT_COLLECTION: { title: FORM_TITLES.DOCUMENT_COLLECTION, fields: DOC_FIELDS, data: c.doc_details },
    REFERENCE_CHECK: { title: FORM_TITLES.REFERENCE_CHECK, fields: REF_CHECK_FIELDS, data: c.ref_check_details },
    BGV: { title: FORM_TITLES.BGV, fields: BGV_FIELDS, data: c.bgv_details },
    ONDEMAND: { title: FORM_TITLES.ONDEMAND, fields: ONDEMAND_FIELDS, data: c.ondemand_details },
  };
  Object.entries(followupConfig).forEach(([type, cfg]) => {
    const sub = c.submissions.find(s => s.form_type === type);
    if (!sub) return;
    if (sub.status === "LOCKED") {
      const gate = sendGate(type, c);
      const wrap = document.createElement("div");
      wrap.className = "card section-card collapsed";
      wrap.style.opacity = gate.canSend ? "1" : "0.7";
      wrap.innerHTML = `<div class="section-title collapsible" onclick="toggleCollapse(this)">
          <h3>${cfg.title} <span class="badge badge-locked">NOT SENT</span></h3>
          <div class="section-title-actions" onclick="event.stopPropagation()">
            ${accessControls(type, sub, c)}
          </div>
          <span class="chevron">&#9660;</span></div>
        <p style="color:#6b7280;">${gate.canSend
          ? "The candidate cannot see this form until you send it. If you do not need it, "
            + "you can mark the onboarding complete without it."
          : escapeHtml(gate.reason)}</p>`;
      formSlot(type).appendChild(wrap);
      return;
    }
    const canReview = sub.status === "SUBMITTED" || sub.status === "UNDER_REVIEW";
    const submitted = sub.status !== "PENDING";
    const editing = editModes[type];
    const wrap = document.createElement("div");
    wrap.id = FORM_CARD_ID[type];
    // An On-Demand form awaiting the decision opens, so HR reviews before deciding.
    wrap.className = "card section-card"
      + (type === "ONDEMAND" && canReview && c.stage === "CIF_SUBMITTED" ? "" : " collapsed");
    // Approve/Reject live in the title bar, beside Edit: these cards render
    // collapsed, and a decision button inside the body could only be reached
    // by opening the card first.
    // On-Demand's Approve / Reject are the candidate decision (complete the
    // onboarding, or close the application), so they reuse the decision buttons.
    const reviewControls = !canReview || editing ? ""
      : type === "ONDEMAND" && !cifConsultant ? (c.stage === "CIF_SUBMITTED" ? `
      <button class="btn btn-success btn-small" onclick="document.getElementById('approveBtn').click()">Approve</button>
      <button class="btn btn-danger btn-small" onclick="document.getElementById('rejectBtn').click()">Reject</button>` : "")
      : `
      <button class="btn btn-success btn-small" onclick="reviewSubmission(${sub.id}, 'APPROVED')">Approve</button>
      <button class="btn btn-danger btn-small" onclick="reviewSubmission(${sub.id}, 'REJECTED')">Reject</button>`;
    // The PDF is only generated once both referees have submitted feedback.
    const pendingRefs = pendingReferees(c);
    const pdfControl = type === "REFERENCE_CHECK" && submitted && !editing && cfg.data
      ? (pendingRefs.length
          ? `<button class="btn btn-outline btn-small" disabled title="${escapeHtml(
              `Available once both referees submit feedback (waiting for ${pendingRefs.map(n => `Referee ${n}`).join(" and ")})`)}">Download PDF</button>`
          : `<button class="btn btn-outline btn-small" onclick="downloadReferencePdf(this)">Download PDF</button>`)
      : type === "DOCUMENT_COLLECTION" && submitted && !editing
        ? `<button class="btn btn-outline btn-small" onclick="downloadDocCollectionPdf(this)">Download PDF</button>`
      : type === "ONDEMAND" && submitted && !editing && cfg.data
        ? `<button class="btn btn-outline btn-small" onclick="downloadOnDemandPdf(this)">Download PDF</button>`
        : "";
    wrap.innerHTML = `
      <div class="section-title collapsible" onclick="toggleCollapse(this)">
        <h3>${cfg.title} <span class="badge badge-${sub.status.toLowerCase()}">${sub.status.replaceAll("_"," ")}</span></h3>
        <div class="section-title-actions" onclick="event.stopPropagation()">
          ${pdfControl}${submitted ? formEditControls(type) : ""}${reviewControls}${accessControls(type, sub, c)}
        </div>
        <span class="chevron">&#9660;</span>
      </div>
      ${!submitted ? "<p style='color:#6b7280'>Waiting for candidate to submit.</p>" :
        (type === "REFERENCE_CHECK" ? refCheckRows(cfg.data, { editing, referee: c.referee_feedback })
                                    : fieldRows(type, cfg.fields, cfg.data, { editing }))
          + (type === "BGV" ? bgvTables(c, { editing, showDelete: editing }) : "")
          + (type === "DOCUMENT_COLLECTION" ? pendingDocsTable(c) : "")
          + `<div id="${FORM_DOCS_ID[type]}">${renderDocs(c.documents, type, { editing })}</div>`}
    `;
    formSlot(type).appendChild(wrap);
  });

  // A card under edit must stay open: render() rebuilds the follow-up cards
  // collapsed, and collapsing the form someone is typing in would hide it.
  Object.keys(editModes).forEach(form => {
    if (!editModes[form]) return;
    const card = document.getElementById(FORM_CARD_ID[form]);
    if (card) card.classList.remove("collapsed");
  });

  // ---- Mark onboarding complete: documents approved is the only requirement ----
  // BGV is optional, so the card appears as soon as the documents pass and
  // says where BGV stands rather than waiting for it.
  // On-Demand has no documents stage: an approved On-Demand form is enough.
  const odSub = c.submissions.find(s => s.form_type === "ONDEMAND");
  if (c.stage === "APPROVED_FOR_BGV" && cifConsultant) {
    // Full Time Consultants finish on their Consultant form, sent after the documents.
    if (odSub && odSub.status === "APPROVED") {
      const wrap = document.createElement("div");
      wrap.className = "card section-card";
      wrap.innerHTML = `<div class="section-title"><h3>Onboarding</h3></div>
        <p style="color:#6b7280;">The CIF, Document Collection and Consultant form are approved.</p>
        <button class="btn btn-success" onclick="markComplete()">All Forms Filled</button>`;
      document.getElementById("followupForms").appendChild(wrap);
    }
  } else if (c.stage === "APPROVED_FOR_BGV" && onDemand) {
    const wrap = document.createElement("div");
    wrap.className = "card section-card";
    wrap.innerHTML = `<div class="section-title"><h3>Onboarding</h3></div>
      <p style="color:#6b7280;">The Consultant form is approved.</p>
      <button class="btn btn-success" onclick="markComplete()">All Forms Filled</button>`;
    document.getElementById("followupForms").appendChild(wrap);
  } else if (c.stage === "APPROVED_FOR_BGV") {
    const doc = c.submissions.find(s => s.form_type === "DOCUMENT_COLLECTION");
    if (doc && doc.status === "APPROVED") {
      const bgv = c.submissions.find(s => s.form_type === "BGV");
      const bgvNote =
        !bgv || bgv.status === "LOCKED"
          ? "BGV has not been sent. Complete the onboarding now if you do not need it."
        : bgv.status === "APPROVED"
          ? "BGV is approved."
          : `BGV is ${bgv.status.replaceAll("_", " ").toLowerCase()}. `
            + "You can still complete the onboarding without it.";
      const wrap = document.createElement("div");
      wrap.className = "card section-card";
      wrap.innerHTML = `<div class="section-title"><h3>Onboarding Completion</h3></div>
        <p style="color:#6b7280;">Document Collection is approved. ${bgvNote}</p>
        <button class="btn btn-success" onclick="markComplete()">All Forms Filled</button>`;
      document.getElementById("followupForms").appendChild(wrap);
    }
  }

  // ---- Zoho People publish ----
  // The Zoho maps are built from the CIF, which On-Demand Consultants never fill.
  // Full Time Consultants fill the CIF, so their CIF and documents go too.
  const zohoEligible = !consultantOnly
    && (c.stage === "APPROVED_FOR_BGV" || c.stage === "ONBOARDING_COMPLETE");
  document.getElementById("zohoCard").classList.toggle("hidden", !zohoEligible);
  document.getElementById("zohoCandCard").classList.toggle("hidden", !zohoEligible);
  // The Referee Check PDF and the pending documents (New Joiner Documents
  // Track) go up with the Documents push.
  document.getElementById("zohoDocCard").classList.toggle("hidden", !zohoEligible);
  if (zohoEligible) {
    renderZoho(c, "confirmation");
    renderZoho(c, "candidate");
    renderZoho(c, "documents");
  }
  // On-Demand Consultants go to Zoho's Consultant Tracker instead.
  document.getElementById("zohoOdCard").classList.toggle("hidden", !onDemand);
  if (onDemand) renderZoho(c, "ondemand");

  // Edit-mode date cells are rebuilt on every render, so re-wire them here.
  attachDateInputs();
}

// The two Zoho forms HR can publish to — see backend zoho_push.TARGETS.
// `prefix` is the field prefix of that target's sync state on the candidate.
const ZOHO_TARGETS = {
  confirmation: {
    prefix: "zoho_", bodyId: "zohoBody", btnId: "zohoPushBtn",
    path: "zoho/push", label: "Zoho Candidate Information Form",
  },
  candidate: {
    prefix: "zoho_cand_", bodyId: "zohoCandBody", btnId: "zohoCandPushBtn",
    path: "zoho/candidate-form/push", label: "Zoho Candidate Onboarding Form",
  },
  // Document Collection uploads + CIF / Declaration PDFs into Zoho's
  // "Documents Collection" (Experienced) or "... - Trainee" (Fresher); then the
  // documents the candidate will submit later into "New Joiner Documents Track".
  documents: {
    prefix: "zoho_doc_", bodyId: "zohoDocBody", btnId: "zohoDocPushBtn",
    path: "zoho/documents/push", label: "Zoho Documents Collection Form",
    confirmNew: "Upload this candidate's Document Collection files, with the CIF and "
      + "Declaration PDFs (and the Referee Check PDF for trainees), to Zoho's Documents "
      + "Collection form? Documents they will submit later go to the New Joiner Documents "
      + "Track as Required, with their expected dates.",
    confirmAgain: "Re-upload the latest documents to the Zoho Documents Collection record? "
      + "Each document sent replaces the one in Zoho. The New Joiner Documents Track is "
      + "updated too: a pending document uploaded since then becomes Submitted.",
  },
  // Consultant form into Zoho's Consultant Tracker (a record, not a draft).
  ondemand: {
    prefix: "zoho_od_", bodyId: "zohoOdBody", btnId: "zohoOdPushBtn",
    path: "zoho/ondemand/push", label: "Zoho Consultant Tracker",
    confirmNew: "Create a Zoho Consultant Tracker record from this Consultant form, "
      + "with the Aadhar, PAN, photo, Resume, SOW, NDA and MSA uploads and the form PDF (as Other Documents)? "
      + "Mandatory fields it has no data for are skipped; fill them in Zoho.",
    confirmAgain: "Update the Zoho Consultant Tracker record with the latest Consultant form?",
  },
};

// Referees (1, 2) with no feedback yet; mirrors reference_pdf.pending_referees.
function pendingReferees(c) {
  const done = new Set((c.referee_feedback || []).filter(r => r.submitted).map(r => r.ref_index));
  return [1, 2].filter(n => !done.has(n));
}

function renderZoho(c, target) {
  const t = ZOHO_TARGETS[target];
  const recordId = c[t.prefix + "record_id"];
  const status = c[t.prefix + "status"];
  const syncedAt = c[t.prefix + "synced_at"];
  const lastError = c[t.prefix + "last_error"];
  const pushed = !!recordId;
  const statusLine = !pushed
    ? `Not yet published to ${t.label}.`
    : `Zoho record <code>${escapeHtml(recordId)}</code> — `
      + (status === "DRAFT"
          ? "created as a draft there; open it in Zoho to review before treating it as final."
          : "last synced")
      + (syncedAt ? ` (${new Date(syncedAt).toLocaleString()}).` : ".");
  const errorLine = lastError
    ? `<div style="color:var(--danger);margin-top:6px;font-size:0.85rem;">Last attempt failed: ${escapeHtml(lastError)}</div>`
    : "";
  const noDecl = target === "ondemand" && !c.ondemand_details;
  const waitLine = noDecl
    ? `<p style="color:#92400e;font-size:0.85rem;">Waiting for the candidate to submit the On-Demand Candidate form.</p>`
    : "";
  // The pending documents ride on the Documents push, into their own form.
  const declLine = target === "documents" ? declarationZohoLine(c) : "";
  // Full Time / Corp to Corp (Full Time) consultants: Pre-Induction record
  // first (its own button), then the documents into the Consultant Tracker.
  const twoStep = target === "ondemand" && OD_PRE_INDUCTION_TYPES.has(c.consultant_type || "ONDEMAND");
  const preId = c.zoho_od_pre_induction_id || c.zoho_od_pre_record_id;
  const preLine = !twoStep ? ""
    : `<p style="color:#6b7280;font-size:0.88rem;">${preId
        ? `Pre-Induction record <code>${escapeHtml(preId)}</code> created in Zoho.`
        : "Step 1: create the Pre-Induction record. Step 2: upload the documents to it."}</p>`;
  const preBtn = !twoStep ? ""
    : `<button class="btn ${preId ? "btn-outline" : "btn-primary"}" id="zohoOdPreBtn"
         onclick="createConsultantPreInduction()"${noDecl || preId ? " disabled" : ""}>
         ${preId ? "Pre-Induction Record Created" : "Create Pre-Induction Record"}
       </button> `;
  const pushLabel = twoStep
    ? (pushed ? "Re-upload Documents" : "Upload Documents")
    : (pushed ? `Re-sync to ${t.label}` : `Publish to ${t.label}`);
  document.getElementById(t.bodyId).innerHTML = `
    <p style="color:#6b7280;font-size:0.88rem;">${statusLine}</p>
    ${preLine}${errorLine}${waitLine}${declLine}
    ${preBtn}<button class="btn btn-primary" id="${t.btnId}" onclick="pushToZoho('${target}')"${noDecl || (twoStep && !preId) ? " disabled" : ""}>
      ${pushLabel}
    </button>`;
}

const OD_PRE_INDUCTION_TYPES = new Set(["FULLTIME", "C2C_FULLTIME"]);

async function createConsultantPreInduction() {
  const btn = document.getElementById("zohoOdPreBtn");
  if (!await showConfirm("Create this consultant's Zoho Pre-Induction record (name, email, "
        + "contact, blood group, photo, consultant type)? Mandatory fields it has no data for "
        + "are skipped. If Zoho already has one for this email, that one is used.",
        { title: "Create Pre-Induction Record", confirmText: "Create" })) return;
  btn.disabled = true;
  btn.textContent = "Creating…";
  try {
    const result = await apiFetch(`/hr/candidates/${candidateId}/zoho/ondemand/pre-induction`,
      { method: "POST", body: "{}" });
    await load();
    await showAlert(result.detail, { title: "Pre-Induction record" });
  } catch (err) {
    await load();
    if (err.status === 428) return promptZohoConnect(err.message);
    await showAlert(err.message, { title: "Zoho push failed", danger: true });
  }
}

async function pushToZoho(target = "confirmation") {
  const t = ZOHO_TARGETS[target];
  const btn = document.getElementById(t.btnId);
  // Documents: the Zoho record is found by the candidate's own email.
  const zohoEmail = target === "documents" ? ((currentData && currentData.email) || "").trim() : "";
  let alreadyPushed = !!(currentData && currentData[t.prefix + "record_id"]);
  let msg;
  if (zohoEmail) {
    // Show HR which Zoho record the email points at before anything is written.
    btn.disabled = true;
    btn.textContent = "Finding record…";
    let rec;
    try {
      rec = await apiFetch(`/hr/candidates/${candidateId}/zoho/documents/lookup?email=`
        + encodeURIComponent(zohoEmail));
    } catch (err) {
      btn.disabled = false;
      btn.textContent = alreadyPushed ? `Re-sync to ${t.label}` : `Publish to ${t.label}`;
      if (err.status === 428) return promptZohoConnect(err.message);
      return showAlert(err.message, { title: "Zoho record not found", danger: true });
    }
    btn.disabled = false;
    btn.textContent = alreadyPushed ? `Re-sync to ${t.label}` : `Publish to ${t.label}`;
    alreadyPushed = rec.action === "update";
    const who = `${rec.name || "(no name)"}, ${rec.email}`;
    const pidNote = rec.pre_induction_id ? ` (Pre-Induction ID ${rec.pre_induction_id})` : "";
    msg = (rec.action === "create_pre_induction"
        ? `No Pre-Induction record in Zoho for ${rec.email}. It will be created first for `
          + `${rec.name || "(no name)"} (name, mail, contact and photo; the Zoho team fills `
          + "DOJ, Designation etc. later), then the Documents Collection record linked to it."
        : rec.action === "update" && rec.needs_link
        ? `Found Zoho Documents Collection record ${rec.record_id}: ${who}. It has no Pre-Induction `
          + (rec.pre_record_id
            ? `link yet; it will be linked to Pre-Induction record${pidNote}.`
            : "record yet; one will be created first and linked to it.")
        : rec.action === "update"
        ? `Found Zoho Documents Collection record ${rec.record_id}${pidNote}: ${who}.`
        : `No Documents Collection record yet. Found the Pre-Induction record${pidNote}: ${who}. `
          + "A new Documents Collection record will be created and linked to it.")
      + (rec.email_matches ? ""
        : " WARNING: this email is not one this candidate gave us. Make sure it is the right person.")
      + (rec.action === "update" ? " Upload this candidate's documents to that record?"
        : " Create it with this candidate's documents?");
  } else {
    msg = (alreadyPushed ? t.confirmAgain : t.confirmNew) || (alreadyPushed
      ? `Push this candidate's latest data to the existing ${t.label} record?`
      : `Create this candidate as a draft record in ${t.label}? You'll be able to `
        + "review it there before treating it as final.");
  }
  if (!await showConfirm(msg, {
        title: `Publish to ${t.label}`,
        confirmText: alreadyPushed ? "Re-sync" : "Publish",
      })) return;
  return sendZohoPush(t, btn, zohoEmail ? { zoho_email: zohoEmail } : {});
}

async function sendZohoPush(t, btn, body) {
  btn.disabled = true;
  btn.textContent = "Publishing…";
  try {
    const result = await apiFetch(`/hr/candidates/${candidateId}/${t.path}`, {
      method: "POST", body: JSON.stringify(body),
    });
    await load();
    await showAlert(result.detail, { title: `Published to ${t.label}` });
  } catch (err) {
    if (err.status === 428) {   // this user has not connected their Zoho account
      await load();
      return promptZohoConnect(err.message);
    }
    await showAlert(err.message, { title: "Zoho push failed", danger: true });
    await load();
  }
}

async function regenerateLink() {
  if (!currentData) return;
  if (!await showConfirm("The link already sent to this candidate will stop working immediately.",
      { title: "Issue a new login link?", confirmText: "Issue New Link" })) return;
  try {
    await apiFetch(`/hr/candidates/${candidateId}/regenerate-link`, { method: "POST" });
    await load();
    await showAlert("The welcome email draft now carries the new link — send it to the candidate. The old one no longer works.",
                     { title: "New link issued" });
  } catch (err) {
    showError(err.message);
  }
}

// The AI reading of the candidate's "Message to Hiring Team", which tailors
// the two reference mails. Fetched once per message, not on every re-render.
const refAi = { message: null, loading: false, result: null };

async function loadReferenceAi(c, redraw) {
  const message = ((c.ref_check_details || {}).message_to_hiring_team || "").trim();
  if (!message || refAi.message === message) return;
  refAi.message = message;
  refAi.loading = true;
  refAi.result = null;
  redraw();
  try {
    refAi.result = await apiFetch(`/hr/candidates/${candidateId}/reference-email-ai`);
  } catch (err) {
    refAi.result = { error: err.message };
  }
  refAi.loading = false;
  redraw();
}

// Email draft card can be collapsed; the choice is remembered per browser.
const EMAIL_DRAFT_HIDDEN_KEY = "hr.emailDraftHidden";

let emailDraftIsHidden = (() => {
  try { return localStorage.getItem(EMAIL_DRAFT_HIDDEN_KEY) === "1"; } catch { return false; }
})();

function applyEmailDraftVisibility() {
  document.getElementById("welcomeEmailCard").classList.toggle("collapsed", emailDraftIsHidden);
  document.getElementById("emailDraftToggle").setAttribute("aria-expanded", String(!emailDraftIsHidden));
}

function toggleEmailDraft() {
  emailDraftIsHidden = !emailDraftIsHidden;
  try { localStorage.setItem(EMAIL_DRAFT_HIDDEN_KEY, emailDraftIsHidden ? "1" : "0"); } catch {}
  applyEmailDraftVisibility();
}

// Copies the login link only — that's the one thing HR sends the candidate.
// key picks another link, e.g. "declaration_url" for the Declaration form.
async function copyLoginLink(btn, key = "login_url") {
  if (!currentData) return;
  const original = btn.textContent;
  try {
    await navigator.clipboard.writeText(currentData[key]);
    btn.textContent = "Copied!";
  } catch {
    // Clipboard API needs a secure context; fall back to a selectable prompt.
    window.prompt("Copy the link:", currentData[key]);
    return;
  }
  setTimeout(() => { btn.textContent = original; }, 1500);
}

// "This link will expire on 30/10/2026 at 9:28 AM." The login and Declaration
// links each have their own expiry and their own "New Link".
// `lead` goes in front on the same line, e.g. "Works once you send the form."
function linkExpiryNote(expiresAt, lead = "") {
  const exp = expiresAt ? new Date(expiresAt) : null;
  if (!exp || isNaN(exp)) {
    return lead ? `<div style="color:#6b7280;font-size:0.8rem;font-weight:600;">${lead}</div>` : "";
  }
  const when = `${toDisplayDate(`${exp.getFullYear()}-${String(exp.getMonth() + 1).padStart(2, "0")}-${
    String(exp.getDate()).padStart(2, "0")}`)} at ${
    exp.toLocaleTimeString(undefined, { hour: "numeric", minute: "2-digit" })}`;
  return exp < new Date()
    ? `<div style="color:#b91c1c;font-size:0.8rem;font-weight:600;">${lead ? lead + " " : ""}This link expired on ${when}. Click "New Link" to issue a fresh one.</div>`
    : `<div style="color:#6b7280;font-size:0.8rem;font-weight:600;">${lead ? lead + " " : ""}This link will expire on ${when}.</div>`;
}

// Values HR has reopened on one form and the candidate has not used yet.
function openEditsFor(form) {
  return (editAccess.permissions || []).filter(p => p.status === "ACTIVE" && p.form === form);
}

// ---- Whole-form edit ----
// Each form (CIF, Document Collection, BGV) is reviewed as one document, so
// instead of Edit/Delete on every row its card carries a single Edit button
// that turns every value — flat fields, repeating-table cells, attached
// documents — into something editable. Save then PATCHes only what actually
// changed, keeping the field_edit_log meaningful.

// Whether HR may open one form for the candidate right now. The onboarding
// runs CIF -> Document Collection -> BGV, so each form waits on the decision
// before it; the same order is enforced server-side in hr._send_blocker.
function sendGate(form, c) {
  if (c.stage === "REJECTED") {
    return { canSend: false, reason: "This application is rejected — no form can be sent." };
  }
  if (form === "DOCUMENT_COLLECTION"
      && (c.stage === "INVITED" || c.stage === "CIF_SUBMITTED")) {
    return { canSend: false, reason: "Available once you approve their CIF above." };
  }
  if (form === "ONDEMAND" && isCifConsultant(c)) {
    const docs = c.submissions.find(s => s.form_type === "DOCUMENT_COLLECTION");
    if (!docs || docs.status !== "APPROVED") {
      return { canSend: false,
               reason: "Available once you approve their Document Collection form above." };
    }
  }
  if (form === "REFERENCE_CHECK") {
    const docs = c.submissions.find(s => s.form_type === "DOCUMENT_COLLECTION");
    if (!docs || docs.status !== "APPROVED") {
      return { canSend: false,
               reason: "Available once you approve their Document Collection form above." };
    }
  }
  if (form === "BGV" && c.candidate_type !== "FRESHER") {
    const docs = c.submissions.find(s => s.form_type === "DOCUMENT_COLLECTION");
    if (!docs || docs.status !== "APPROVED") {
      return { canSend: false,
               reason: "Available once you approve their Document Collection form above." };
    }
  } else if (form === "BGV") {
    const refs = c.submissions.find(s => s.form_type === "REFERENCE_CHECK");
    if (!refs || refs.status !== "APPROVED") {
      return { canSend: false,
               reason: "Available once you approve their Reference Check form above." };
    }
  }
  return { canSend: true, reason: "" };
}

// Send / Withdraw for any of the three forms. A form that is not out yet can
// be sent; one that is out but untouched can be taken back. Past that the card
// holds the candidate's own work, so neither button applies.
function accessControls(form, sub, c) {
  const status = sub ? sub.status : "LOCKED";
  if (status === "LOCKED") {
    return sendGate(form, c).canSend
      ? `<button class="btn btn-primary btn-small" onclick="sendForm('${form}')">Send Form</button>`
      : "";
  }
  if (status === "PENDING" && c.stage !== "REJECTED") {
    return `<button class="btn btn-outline btn-small" onclick="unsendForm('${form}')">Withdraw</button>`;
  }
  return "";
}

function formEditControls(form) {
  if (editModes[form]) {
    return `<button class="btn btn-primary btn-small" onclick="saveFormEdits('${form}', this)">Save Changes</button>
            <button class="btn btn-outline btn-small" onclick="cancelFormEdit('${form}')">Cancel</button>`;
  }
  // Every form freezes for the candidate on submission, so each one needs a
  // way to hand a single value back to them.
  const grant = (editAccess.submitted || {})[form]
    ? `<button class="btn btn-outline btn-small" onclick="openGrantModal('${form}')">Allow Candidate Edit</button>`
    : "";
  return `${grant}<button class="btn btn-outline btn-small" onclick="startFormEdit('${form}')">Edit</button>`;
}

// What the inputs inside one card currently differ from, keyed the way each
// PATCH endpoint wants it. Elements carry their loaded value in data-orig, so
// an untouched field is never sent.
function collectEdits(form) {
  const card = document.getElementById(FORM_CARD_ID[form]);
  const fieldEdits = [];
  const rowEdits = new Map();
  if (!card) return { fieldEdits, rowEdits };

  card.querySelectorAll("[data-edit-field]").forEach(el => {
    if (el.value === el.dataset.orig) return;
    fieldEdits.push({ form: el.dataset.editForm, field: el.dataset.editField, value: el.value });
  });

  // One PATCH per repeating-table row, carrying just that row's changed columns.
  card.querySelectorAll("[data-row-col]").forEach(el => {
    if (el.value === el.dataset.orig) return;
    const key = `${el.dataset.rowTable}:${el.dataset.rowId}`;
    if (!rowEdits.has(key)) {
      rowEdits.set(key, { table: el.dataset.rowTable, id: el.dataset.rowId, values: {} });
    }
    rowEdits.get(key).values[el.dataset.rowCol] = el.value === "" ? null : el.value;
  });

  return { fieldEdits, rowEdits };
}

async function startFormEdit(form) {
  // Only one card is editable at a time — render() redraws every card from
  // currentData, so leaving a second one open would silently drop its typing.
  const other = Object.keys(editModes).find(f => f !== form && editModes[f]);
  if (other) {
    const { fieldEdits, rowEdits } = collectEdits(other);
    if ((fieldEdits.length || rowEdits.size) &&
        !await showConfirm(`Your unsaved changes to the ${FORM_TITLES[other]} will be lost.`,
          { title: "Discard unsaved changes?", confirmText: "Discard", danger: true })) return;
  }
  Object.keys(editModes).forEach(f => { editModes[f] = f === form; });
  render();   // render() re-opens whichever card is under edit
}

function cancelFormEdit(form) {
  editModes[form] = false;
  render();
  const card = document.getElementById(FORM_CARD_ID[form]);
  if (card) card.classList.remove("collapsed");
}

async function saveFormEdits(form, btn) {
  const { fieldEdits, rowEdits } = collectEdits(form);
  if (!fieldEdits.length && !rowEdits.size) {
    cancelFormEdit(form);   // nothing changed — just leave edit mode
    return;
  }

  // These inputs are not inside a <form>, so the browser runs no validation of
  // its own — check the dates here rather than store an unreadable one.
  const badDate = document.getElementById(FORM_CARD_ID[form])
    ?.querySelector("input[data-date]:invalid");
  if (badDate) {
    badDate.focus();
    await showAlert(`Enter the date as ${DATE_FORMAT_LABEL} — e.g. 15/08/1998.`,
                     { title: "Check that date" });
    return;
  }

  // Every change to submitted data is audited, and an audit entry without a
  // reason is close to useless — so the reason is collected before saving.
  const count = fieldEdits.length + rowEdits.size;
  const reason = await askReason({
    title: "Why are you changing this?",
    subtitle: `${count} change(s) to ${FORM_TITLES[form]}. This is stored in the `
              + `candidate's Change History next to the old and new values.`,
  });
  if (reason === null) return;   // cancelled — stay in edit mode, nothing lost

  const original = btn.textContent;
  btn.disabled = true;
  btn.textContent = "Saving…";
  try {
    // One request for the whole save: it applies in a single transaction, so a
    // failure changes nothing, and the audit trail shows it as one entry.
    await apiFetch(`/hr/candidates/${candidateId}/changes`, {
      method: "POST",
      body: JSON.stringify({
        fields: fieldEdits.map(e => ({
          form: e.form, field_name: e.field, new_value: e.value === "" ? null : e.value })),
        rows: [...rowEdits.values()].map(r => ({
          table: r.table, row_id: Number(r.id), values: r.values })),
        reason,
      }),
    });
    editModes[form] = false;
    await load();   // render() restores the read-only view and the Edit button
  } catch (err) {
    showError(err.message);
    btn.disabled = false;
    btn.textContent = original;
  }
}


// Modal prompt for the mandatory reason on any HR action that touches the
// audit trail. Resolves the text, or null if HR backed out — a cancel must
// leave their typing on the page untouched.
function askReason({ title = "Reason for this change", subtitle = "",
                      okText = "Save Changes", danger = false,
                      placeholder = "Why is this being changed?" } = {}) {
  const modal = document.getElementById("reasonModal");
  const text = document.getElementById("reasonText");
  const error = document.getElementById("reasonError");
  const okBtn = document.getElementById("reasonOkBtn");
  const cancelBtn = document.getElementById("reasonCancelBtn");

  document.getElementById("reasonTitle").textContent = title;
  document.getElementById("reasonSubtitle").textContent = subtitle;
  text.value = "";
  text.placeholder = placeholder;
  error.textContent = "";
  okBtn.textContent = okText;
  okBtn.className = `btn ${danger ? "btn-danger" : "btn-primary"}`;
  modal.classList.remove("hidden");
  text.focus();

  return new Promise((resolve) => {
    function done(result) {
      modal.classList.add("hidden");
      okBtn.removeEventListener("click", onOk);
      cancelBtn.removeEventListener("click", onCancel);
      resolve(result);
    }
    function onOk() {
      const value = text.value.trim();
      if (value.length < 5) {
        error.textContent = "Please write at least a few words.";
        return;
      }
      done(value);
    }
    function onCancel() { done(null); }
    okBtn.addEventListener("click", onOk);
    cancelBtn.addEventListener("click", onCancel);
  });
}


// Uploads happen the moment a file is chosen — a file input's selection can't
// survive the re-render that Save triggers. Only that form's document list is
// redrawn afterwards, so text edits typed elsewhere in the card aren't lost.
async function refreshFormDocs(form) {
  const fresh = await apiFetch(`/hr/candidates/${candidateId}`);
  currentData.documents = fresh.documents;
  // HR's own upload is not "the candidate updated": only the docs changed
  // here, and the rest of the record is redrawn when edit mode ends.
  serverSnapshot = JSON.stringify(fresh);
  armDocCheckPoll();
  const container = document.getElementById(FORM_DOCS_ID[form]);
  if (container) {
    container.innerHTML = renderDocs(currentData.documents, form, { editing: editModes[form] });
  }
  scheduleLivePoll();
}

async function uploadDoc(formType, fieldKey, input) {
  const file = input.files && input.files[0];
  if (!file) return;
  input.value = "";   // let the same file be re-picked if the upload fails

  // Replacing a candidate's document is a change to submitted data like any
  // other, so it is explained and audited the same way.
  const existing = currentData.documents.find(
    d => d.form_type === formType && d.field_key === fieldKey);
  const reason = await askReason({
    title: existing ? "Replace this document?" : "Attach this document?",
    subtitle: `${labelFor(fieldKey)} — ${file.name}. `
              + (existing ? "The file it replaces is kept, so both versions stay openable "
                            + "from the Change History. " : "")
              + "Say why you are doing this.",
    placeholder: "e.g. Candidate emailed a clearer scan.",
    okText: existing ? "Replace" : "Attach",
  });
  if (reason === null) return;

  const body = new FormData();
  body.append("file", file);
  body.append("reason", reason);
  try {
    await apiFetch(`/hr/candidates/${candidateId}/documents/${formType}/${fieldKey}`,
                    { method: "POST", body });
    await refreshFormDocs(formType);
    await loadAudit();
  } catch (err) {
    showError(err.message);
  }
}

async function removeDoc(formType, docId) {
  const doc = currentData.documents.find(d => d.id === docId);
  const reason = await askReason({
    title: `Remove "${doc ? doc.original_filename : "this document"}"?`,
    subtitle: "The document goes back to \"Not submitted\". The file itself is kept, so it "
              + "stays openable from the Change History. Say why you are removing it.",
    placeholder: "e.g. Wrong document uploaded for this field.",
    okText: "Remove",
    danger: true,
  });
  if (reason === null) return;
  try {
    await apiFetch(`/hr/documents/${docId}?reason=${encodeURIComponent(reason)}`,
                    { method: "DELETE" });
    await refreshFormDocs(formType);
    await loadAudit();
  } catch (err) {
    showError(err.message);
  }
}


// ---- Delete one entry from a repeating section (edit mode only) ----

async function deleteRow(tableName, rowId) {
  if (!await showConfirm("This cannot be undone, and the form is reloaded — any other "
      + "unsaved changes in it are discarded.",
      { title: "Delete this entry?", confirmText: "Delete", danger: true })) return;
  try {
    await apiFetch(`/hr/rows/${tableName}/${rowId}`, { method: "DELETE" });
    await load();
  } catch (err) {
    showError(err.message);
  }
}

// ---- Field-level edit access ----
// Every submitted form is read-only to the candidate. When something turns
// out to be wrong, HR opens that one value — a field, an upload, or a single
// cell of one repeating entry — rather than the whole form; the candidate
// then has to say why they are changing it, and the change is audited.

function fmtWhen(value) {
  if (!value) return "";
  const d = new Date(value);
  return isNaN(d) ? String(value) : d.toLocaleString();
}

// Identifies one grantable value, and matches the key the checkbox carries.
function accessKey(item) {
  return [item.form_type, item.field_kind, item.field_name,
          item.row_table || "", item.row_id || ""].join("|");
}

// "Employment #2 — Acme Ltd → Reason for Leaving", or just the field label.
function accessLabel(item) {
  if (item.field_kind === "SECTION") {
    return `${item.row_label} (entire section — edit, add or remove entries)`;
  }
  const field = labelFor(item.field_name);
  if (item.field_kind === "ROW_FIELD") return `${item.row_label} → ${field}`;
  if (item.field_kind === "DOCUMENT") return `${field} (document)`;
  return field;
}

async function loadEditAccess() {
  editAccess = await apiFetch(`/hr/candidates/${candidateId}/edit-access`);
  render();   // the grant buttons and the open-access banner both come from it
}

function renderOpenAccess() {
  const host = document.getElementById("openAccessBanner");
  if (!host) return;
  const open = (editAccess.permissions || []).filter(p => p.status === "ACTIVE");
  if (!open.length) { host.innerHTML = ""; return; }
  host.innerHTML = `
    <div class="access-banner">
      <div class="access-banner-head">
        <span>Open for the candidate to edit — everything else stays locked.</span>
        ${open.length > 1
          ? `<button class="btn btn-outline btn-small" onclick="revokeAccess()">Revoke all</button>`
          : ""}
      </div>
      ${open.map(p => `
        <div class="access-row">
          <div class="access-text">
            <span class="access-field">${escapeHtml(accessLabel(p))}</span>
            <span class="access-meta">${escapeHtml(FORM_TITLES[p.form] || p.form)}
              &nbsp;·&nbsp; currently: ${p.current_value
                ? escapeHtml(String(p.current_value)) : "<em>not provided</em>"}
              &nbsp;·&nbsp; opened ${escapeHtml(fmtWhen(p.granted_at))}${p.granted_by
                ? " by " + escapeHtml(p.granted_by) : ""}</span>
            ${p.hr_note ? `<span class="access-meta">Note: ${escapeHtml(p.hr_note)}</span>` : ""}
          </div>
          <button class="btn btn-outline btn-small" onclick="revokeAccess(${p.id})">Revoke</button>
        </div>`).join("")}
    </div>`;
}

let grantModalForm = "CIF";

function openGrantModal(form) {
  grantModalForm = form;
  const openKeys = new Set((editAccess.permissions || [])
    .filter(p => p.status === "ACTIVE").map(accessKey));
  const items = (editAccess.grantable || {})[form] || [];

  document.getElementById("grantModalTitle").textContent =
    `Allow the candidate to edit specific values — ${FORM_TITLES[form]}`;
  const openable = items.filter(item => !openKeys.has(accessKey(item))).length;
  // One tick opens the whole form (or everything the search still shows).
  const selectAll = openable > 1 ? `
          <label class="grant-option grant-all" style="border-bottom:1px solid var(--border);">
            <input type="checkbox" id="grantSelectAll">
            <span class="grant-label"><strong>Select all — edit the entire form</strong></span>
          </label>` : "";
  document.getElementById("grantList").innerHTML = items.length
    ? selectAll + items.map(item => {
        const key = accessKey(item);
        const isOpen = openKeys.has(key);
        const label = accessLabel(item);
        return `
          <label class="grant-option" data-search="${escapeHtml(label.toLowerCase())} ${escapeHtml(item.field_name)}">
            <input type="checkbox" value="${escapeHtml(key)}" ${isOpen ? "disabled" : ""}>
            <span class="grant-label">${escapeHtml(label)}</span>
            ${isOpen ? `<span class="grant-open-tag">already open</span>` : ""}
          </label>`;
      }).join("")
    : `<p style="color:var(--muted);margin:8px 4px;">This form has no editable values on record.</p>`;

  document.getElementById("grantSearch").value = "";
  document.getElementById("grantNote").value = "";
  document.getElementById("grantError").textContent = "";
  document.getElementById("grantModal").classList.remove("hidden");
  document.getElementById("grantSearch").focus();
}

function closeGrantModal() {
  document.getElementById("grantModal").classList.add("hidden");
}

// The ticks "Select all" acts on: visible and not already open.
function grantSelectable() {
  return Array.from(document.querySelectorAll(
    "#grantList .grant-option:not(.grant-all):not(.hidden) input[type=checkbox]:not(:disabled)"));
}

function syncGrantSelectAll() {
  const all = document.getElementById("grantSelectAll");
  if (!all) return;
  const boxes = grantSelectable();
  const ticked = boxes.filter(cb => cb.checked).length;
  all.checked = boxes.length > 0 && ticked === boxes.length;
  all.indeterminate = ticked > 0 && ticked < boxes.length;
}

document.getElementById("grantList").addEventListener("change", (e) => {
  if (e.target.id === "grantSelectAll") {
    grantSelectable().forEach(cb => { cb.checked = e.target.checked; });
  }
  syncGrantSelectAll();
});

document.getElementById("grantSearch").addEventListener("input", (e) => {
  const q = e.target.value.trim().toLowerCase();
  document.querySelectorAll("#grantList .grant-option:not(.grant-all)").forEach(el => {
    el.classList.toggle("hidden", !!q && !el.dataset.search.includes(q));
  });
  syncGrantSelectAll();
});

document.getElementById("grantModal").addEventListener("click", (e) => {
  if (e.target.id === "grantModal") closeGrantModal();
});

async function submitGrants(btn) {
  const checked = Array.from(
    document.querySelectorAll("#grantList .grant-option:not(.grant-all) input[type=checkbox]:checked"));
  const error = document.getElementById("grantError");
  if (!checked.length) {
    error.textContent = "Tick at least one value.";
    return;
  }
  const grants = checked.map(cb => {
    const [form_type, field_kind, field_name, row_table, row_id] = cb.value.split("|");
    return { form_type, field_kind, field_name,
             row_table: row_table || null, row_id: row_id ? Number(row_id) : null };
  });

  const original = btn.textContent;
  btn.disabled = true;
  btn.textContent = "Opening…";
  try {
    const res = await apiFetch(`/hr/candidates/${candidateId}/edit-access`, {
      method: "POST",
      body: JSON.stringify({ grants, hr_note: document.getElementById("grantNote").value }),
    });
    closeGrantModal();
    await loadEditAccess();
    await showAlert(res.detail, { title: "Access updated" });
  } catch (err) {
    error.textContent = err.message;
  } finally {
    btn.disabled = false;
    btn.textContent = original;
  }
}

// Called with a permission id for one field, or with nothing to close every
// field still open. Either way it is one audited action.
async function revokeAccess(permissionId) {
  const open = (editAccess.permissions || []).filter(p => p.status === "ACTIVE");
  const targets = permissionId ? open.filter(p => p.id === permissionId) : open;
  if (!targets.length) return;

  const what = targets.length === 1
    ? accessLabel(targets[0])
    : `all ${targets.length} fields currently open`;
  const reason = await askReason({
    title: targets.length === 1 ? "Withdraw edit access?" : "Withdraw all edit access?",
    subtitle: `The candidate will no longer be able to change ${what}. This is `
              + `recorded in the Change History, so say why you are closing it again.`,
    placeholder: "e.g. Sent to the wrong candidate / no longer needs correcting.",
    okText: targets.length === 1 ? "Revoke" : `Revoke all ${targets.length}`,
    danger: true,
  });
  if (reason === null) return;
  try {
    await apiFetch(`/hr/candidates/${candidateId}/edit-access/revoke`, {
      method: "POST",
      body: JSON.stringify({ permission_ids: targets.map(p => p.id), reason }),
    });
    await loadEditAccess();
    await loadAudit();   // a revoke is itself an audit entry
  } catch (err) {
    showError(err.message);
  }
}


// ---- Change history (audit trail) ----
// One row per change to submitted data: the value before, the value after,
// the reason given, when it happened, and who made it.

async function loadAudit() {
  const body = document.getElementById("auditBody");
  body.innerHTML = `<p style="color:#6b7280;">Loading…</p>`;
  try {
    renderAudit(await apiFetch(`/hr/candidates/${candidateId}/audit`));
  } catch (err) {
    body.innerHTML = `<p style="color:var(--danger);">Could not load the change history: ${escapeHtml(err.message)}</p>`;
  }
}

// Field names from repeating sections arrive as "education.college_name".
function auditFieldLabel(name) {
  if (!name) return "";
  const dot = name.indexOf(".");
  if (dot === -1) return labelFor(name);
  const table = name.slice(0, dot);
  return `${labelFor(name.slice(dot + 1))} (${ROW_TABLE_TITLES[table] || table.replaceAll("_", " ")})`;
}

function auditValue(value) {
  return (value === null || value === undefined || value === "")
    ? `<span class="audit-empty">empty</span>`
    : escapeHtml(String(value));
}

// Everything saved in one action shares a change_set_id, so it reads as one
// entry. Rows predating change sets have none — each of those stands alone.
function groupChangeSets(entries) {
  const groups = [];
  const byId = new Map();
  entries.forEach(e => {
    const key = e.change_set_id || `single-${e.id}`;
    let group = byId.get(key);
    if (!group) {
      group = { key, changes: [], actor_role: e.actor_role, actor_name: e.actor_name,
                edited_at: e.edited_at };
      byId.set(key, group);
      groups.push(group);
    }
    group.changes.push(e);
  });
  return groups;
}

const AUDIT_DAY = { weekday: "short", day: "numeric", month: "long", year: "numeric" };

function auditDayLabel(value) {
  const d = new Date(value);
  if (isNaN(d)) return "";
  const today = new Date();
  const days = Math.round((new Date(today.getFullYear(), today.getMonth(), today.getDate())
                            - new Date(d.getFullYear(), d.getMonth(), d.getDate())) / 86400000);
  if (days === 0) return "Today";
  if (days === 1) return "Yesterday";
  return d.toLocaleDateString(undefined, AUDIT_DAY);
}

function auditTimeLabel(value) {
  const d = new Date(value);
  return isNaN(d) ? String(value || "")
                   : d.toLocaleTimeString(undefined, { hour: "numeric", minute: "2-digit" });
}

// A replaced file is kept on disk, so both sides of a document change can be
// opened straight from the trail.
function fileButton(file, label) {
  if (!file) return "";
  if (!file.available) {
    return `<span class="audit-file is-gone" title="${escapeHtml(file.filename)}">${label}: missing on server</span>`;
  }
  return `<button class="audit-file" title="${escapeHtml(file.filename)}"
    onclick="viewSnapshot(event, ${file.id}, '${escapeHtml(label).replaceAll("'", "&#39;")}')"
    >${label}</button>`;
}

function auditFileBar(e) {
  if (!e.old_file && !e.new_file) return "";
  return `<div class="audit-files">
    ${fileButton(e.old_file, "Previous file")}
    ${fileButton(e.new_file, "New file")}
  </div>`;
}

// One line per change inside a set.
function auditChangeLine(e, showReason, inRevokeSet = false) {
  const body = e.action === "CONFIRM"
    ? `<span class="audit-access">Candidate confirmed it is already correct — not changed.</span>`
    : e.action === "REVOKE"
    // In a set of revokes the heading already says it — repeating the sentence
    // on every line would drown out which fields were closed.
    ? (inRevokeSet ? ""
        : `<span class="audit-access">Edit access withdrawn — the value itself was not changed.</span>`)
    : `<span class="audit-old">${auditValue(e.old_value)}</span>
       <span class="audit-arrow" aria-hidden="true">&rarr;</span>
       <span class="audit-new">${auditValue(e.new_value)}</span>`;
  return `
    <div class="audit-change">
      <div class="audit-change-name">${escapeHtml(auditFieldLabel(e.field_name))}${
        e.action === "DELETE" ? ` <span class="audit-action">cleared</span>`
        : e.action === "ADD" ? ` <span class="audit-action">added</span>` : ""}</div>
      ${body ? `<div class="audit-diff">${body}</div>` : ""}
      ${auditFileBar(e)}
      ${showReason && e.reason
        ? `<div class="audit-reason"><span>Reason</span> ${escapeHtml(e.reason)}</div>`
        : ""}
    </div>`;
}

function renderAudit(entries) {
  const groups = groupChangeSets(entries);
  document.getElementById("auditCount").textContent = groups.length;
  const body = document.getElementById("auditBody");
  if (!groups.length) {
    body.innerHTML = `<div class="audit-empty-state">
      <strong>No changes yet.</strong>
      <span>Every edit to submitted data — by you or by the candidate — is recorded here.</span>
    </div>`;
    return;
  }

  let lastDay = null;
  body.innerHTML = `<div class="audit-timeline">` + groups.map(g => {
    const reasons = [...new Set(g.changes.map(c => c.reason || ""))];
    // One reason for the whole save is stated once; differing ones sit with
    // the change they belong to.
    const sharedReason = reasons.length === 1 ? reasons[0] : null;
    const forms = [...new Set(g.changes.map(c => c.form_type).filter(Boolean))];
    const isCandidate = g.actor_role === "CANDIDATE";
    const allRevokes = g.changes.every(c => c.action === "REVOKE");
    const heading = g.changes.length === 1
      ? auditFieldLabel(g.changes[0].field_name)
      : allRevokes
        ? `Edit access withdrawn — ${g.changes.length} fields`
        : `${g.changes.length} changes`;
    const actor = g.actor_name || (isCandidate ? "the candidate" : "HR");

    const day = auditDayLabel(g.edited_at);
    const separator = day && day !== lastDay
      ? `<div class="audit-day">${escapeHtml(day)}</div>` : "";
    lastDay = day || lastDay;

    return separator + `
      <div class="audit-entry${allRevokes ? " is-revoke" : ""}${isCandidate ? " is-candidate" : ""}">
        <span class="audit-dot" aria-hidden="true"></span>
        <div class="audit-head">
          <span class="audit-field">${escapeHtml(heading)}</span>
          <span class="audit-when" title="${escapeHtml(fmtWhen(g.edited_at))}">
            ${escapeHtml(auditTimeLabel(g.edited_at))}</span>
        </div>
        <div class="audit-byline">
          <span class="audit-avatar">${escapeHtml((actor[0] || "?").toUpperCase())}</span>
          <strong>${escapeHtml(actor)}</strong>
          <span class="audit-role ${isCandidate ? "is-candidate" : "is-hr"}">${
            isCandidate ? "Candidate" : "HR"}</span>
          ${forms.length
            ? `<span class="audit-forms">${escapeHtml(
                 forms.map(f => f.replaceAll("_", " ")).join(" · "))}</span>`
            : ""}
        </div>
        <div class="audit-changes${g.changes.length > 1 ? " is-set" : ""}">
          ${g.changes.map(c => auditChangeLine(c, sharedReason === null,
                                                allRevokes && g.changes.length > 1)).join("")}
        </div>
        ${sharedReason
          ? `<div class="audit-reason"><span>Reason</span> ${escapeHtml(sharedReason)}</div>`
          : sharedReason === ""
            ? `<div class="audit-reason is-missing"><span>Reason</span> not recorded</div>`
            : ""}
      </div>`;
  }).join("") + `</div>`;
}

// Opens an archived file in the same preview modal the document rows use.
async function viewSnapshot(e, snapshotId, label = "Document version") {
  e.preventDefault();
  const body = document.getElementById("viewBody");
  // The button's tooltip carries the filename; put it in the title too so the
  // viewer says which of the two versions is on screen.
  const filename = e.currentTarget ? e.currentTarget.title : "";
  document.getElementById("viewTitle").textContent =
    filename ? `${label} — ${filename}` : label;
  document.getElementById("viewModal").classList.remove("hidden");
  body.innerHTML = "<span style='color:#6b7280'>Loading…</span>";
  document.getElementById("viewDownloadBtn").classList.add("hidden");

  try {
    releasePreview();
    const res = await fetch(`${API_BASE}/hr/document-snapshots/${snapshotId}/download`, {
      headers: { Authorization: `Bearer ${getToken()}` },
    });
    if (!res.ok) {
      const data = await res.json().catch(() => null);
      throw new Error((data && data.detail) || "Could not load this file");
    }
    const blob = await res.blob();
    currentPreviewUrl = URL.createObjectURL(blob);
    renderPreview(body, blob.type, currentPreviewUrl);
    document.getElementById("viewNewTabBtn").onclick = () => window.open(currentPreviewUrl, "_blank");
  } catch (err) {
    body.innerHTML = `<div style="color:#b91c1c;padding:20px;">${escapeHtml(err.message)}</div>`;
  }
}


// ---- Collapsible section headers (CIF / Document Collection / BGV / AI Summary) ----
function toggleCollapse(headerEl) {
  headerEl.closest(".section-card").classList.toggle("collapsed");
}

// ---- AI Summary & Flags ----
let insightsLoaded = false;

// Flag keys are field names ("date_of_birth") or whole sections ("education").
// labelFor covers the real CIF fields; the rest get title-cased so the chip
// never shows a raw DATE_OF_BIRTH-style identifier.
const FLAG_SECTION_LABELS = {
  education: "Education", employment: "Employment", general: "General",
  graduation_year: "Graduation Year",
};

function flagFieldLabel(key) {
  if (!key) return "";
  // Rule flags carry an exact column name; the LLM improvises around it
  // ("cif.notice_period_days", "worked_in_levelshift_before/current_status").
  // Reduce both to the bare key so the chip never shows a raw path.
  const bare = String(key).trim().toLowerCase()
    .replace(/\s+/g, "_").split(".").pop().split("/")[0];
  if (FLAG_SECTION_LABELS[bare]) return FLAG_SECTION_LABELS[bare];
  const label = labelFor(bare);
  return label === bare ? titleCase(bare) : label;
}

// "notice_period_days" -> "Notice Period Days".
function titleCase(key) {
  return key.replaceAll("_", " ").replace(/\b\w/g, ch => ch.toUpperCase());
}

const SEVERITY_RANK = { high: 0, medium: 1, low: 2 };
const SEVERITY_LABEL = { high: "High", medium: "Medium", low: "Low" };

function renderInsights(data) {
  // Flags lead with a plain-English headline; the numbers behind it and the
  // suggested action sit underneath. `issue` is the older single-string shape.
  const flags = [...(data.flags || [])].sort(
    (a, b) => (SEVERITY_RANK[a.severity] ?? 3) - (SEVERITY_RANK[b.severity] ?? 3));

  const flagsHtml = flags.length
    ? flags.map(f => {
        const sev = SEVERITY_RANK[f.severity] !== undefined ? f.severity : "low";
        const heading = f.title || f.issue || "";
        const detail = f.title ? (f.detail || "") : "";
        const field = flagFieldLabel(f.field);
        return `
        <div class="insight-flag sev-${sev}">
          <div class="flag-top">
            <span class="sev-badge sev-${sev}-badge"><i></i>${SEVERITY_LABEL[sev]}</span>
            ${field ? `<span class="flag-field">${escapeHtml(field)}</span>` : ""}
          </div>
          <div class="flag-title">${escapeHtml(heading)}</div>
          ${detail ? `<div class="flag-detail">${escapeHtml(detail)}</div>` : ""}
        </div>`;
      }).join("")
    : `<div class="insight-clear"><span class="insight-clear-icon">&#10003;</span>No anomalies flagged — the CIF looks consistent.</div>`;

  const counts = ["high", "medium", "low"]
    .map(s => [s, flags.filter(f => f.severity === s).length])
    .filter(([, n]) => n)
    .map(([s, n]) => `<span class="flag-count sev-${s}-badge">${n} ${SEVERITY_LABEL[s]}</span>`)
    .join("");

  const modelNote = data.generated_by === "llm"
    ? `Generated by <strong>${escapeHtml(data.model || "AI")}</strong> · verify before acting`
    : data.generated_by === "paused"
      ? escapeHtml(data.note || "Candidate Insights is paused. Review the forms directly.")
      : "AI model unavailable — showing a basic summary and rule-based checks only.";

  document.getElementById("insightsBody").innerHTML = `
    ${renderSummary(data.summary)}
    <div class="insight-section-head">
      <span>Flags</span>
      <span class="flag-counts">${counts}</span>
    </div>
    <div class="insight-flags">${flagsHtml}</div>
    <div class="insight-meta"><span class="insight-meta-icon">&#10022;</span>${modelNote}</div>`;
}

// The summary arrives as short lines, most of them "Education: ...",
// "Experience: ...". Splitting the label off each one turns a wall of prose
// into scannable label/value rows; a line without a label (the opening
// "X applied for Y") becomes the headline. Labels may start with a digit
// ("12th:", "10th:"), so the first character allows 0-9 too.
const SUMMARY_LINE = /^([A-Za-z0-9][A-Za-z0-9 ()/&+.-]{0,28}):\s*(.+)$/;
// Per-level education lines (UG, 12th, 10th...) are folded into one
// "Education" row so they read as a single ladder instead of loose rows.
const EDU_LABEL = /^(ug|pg|under ?grad\w*|post ?grad\w*|graduation|diploma|ph\.?\s?d|doctorate|masters?|bachelors?|1[0-2](th)?|x|xii|hsc|ssc|sslc|puc|intermediate|school)$/i;

function capFirst(s) {
  return s ? s.charAt(0).toUpperCase() + s.slice(1) : s;
}

function renderSummary(summary) {
  const lines = String(summary || "").split("\n").map(l => l.trim()).filter(Boolean);
  if (!lines.length) return "";

  const leads = [];
  const rows = [];      // { label, value } or { edu: [{ tag, value }] }
  let eduRow = null;
  for (const line of lines) {
    const m = SUMMARY_LINE.exec(line);
    if (!m) { leads.push(line); continue; }
    const label = m[1].trim(), value = capFirst(m[2].trim());
    if (EDU_LABEL.test(label)) {
      if (!eduRow) { eduRow = { edu: [] }; rows.push(eduRow); }
      eduRow.edu.push({ tag: label.toUpperCase() === label ? label : capFirst(label), value });
    } else {
      rows.push({ label, value });
    }
  }

  const leadHtml = leads.length
    ? `<div class="summary-lead">${leads.map(l => `<p>${escapeHtml(l)}</p>`).join("")}</div>`
    : "";
  const rowsHtml = rows.map(r => r.edu
    ? `<div class="summary-row">
         <div class="summary-label">Education</div>
         <div class="summary-value"><ul class="summary-edu">${r.edu.map(e => `
           <li><span class="edu-tag">${escapeHtml(e.tag)}</span><span>${escapeHtml(e.value)}</span></li>`).join("")}
         </ul></div>
       </div>`
    : `<div class="summary-row">
         <div class="summary-label">${escapeHtml(r.label)}</div>
         <div class="summary-value">${escapeHtml(r.value)}</div>
       </div>`).join("");

  return `<div class="insight-summary">${leadHtml}${rowsHtml ? `<div class="summary-grid">${rowsHtml}</div>` : ""}</div>`;
}

async function loadInsights() {
  document.getElementById("insightsBody").innerHTML = `<p class="insight-empty">Reading the CIF and checking for inconsistencies…</p>`;
  try {
    const data = await apiFetch(`/hr/candidates/${candidateId}/insights`);
    renderInsights(data);
  } catch (err) {
    document.getElementById("insightsBody").innerHTML =
      `<p class="insight-empty" style="color:var(--danger);">Could not generate summary: ${escapeHtml(err.message)}</p>`;
  }
}

// ---- Decisions ----

async function reviewSubmission(submissionId, decision) {
  if (!await showConfirm(`Mark this form as ${decision}?`, { confirmText: "Confirm" })) return;
  try {
    await apiFetch(`/hr/submissions/${submissionId}/review`, {
      method: "POST",
      body: JSON.stringify({ decision }),
    });
    await load();
  } catch (err) {
    showError(err.message);
  }
}

async function markComplete() {
  if (!await showConfirm("Mark this candidate's onboarding as complete?", { confirmText: "Mark Complete" })) return;
  try {
    await apiFetch(`/hr/candidates/${candidateId}/mark-complete`, { method: "POST" });
    await load();
  } catch (err) {
    showError(err.message);
  }
}

// Opening and closing a form for the candidate. Every form carries these: the
// CIF still opens at invite and Document Collection on approval, so the
// buttons are there to correct that flow, not to drive it.
async function unsendForm(formType) {
  const title = FORM_TITLES[formType] || formType;
  if (!await showConfirm(
        `Withdraw the ${title} form? The candidate will no longer see it, and anything `
        + `they have typed but not submitted stays as an unsent draft.`,
        { confirmText: "Withdraw" })) return;
  try {
    await apiFetch(`/hr/candidates/${candidateId}/forms/${formType}/unsend`, { method: "POST" });
    await load();
  } catch (err) {
    showError(err.message);
  }
}

async function sendForm(formType) {
  const title = FORM_TITLES[formType] || formType;
  if (!await showConfirm(`Send the ${title} form to this candidate?`,
                          { confirmText: "Send Form" })) return;
  try {
    await apiFetch(`/hr/candidates/${candidateId}/forms/${formType}/send`, { method: "POST" });
    await load();
  } catch (err) {
    showError(err.message);
  }
}

// Deleting an invitation is done from the dashboard list, not here.

document.getElementById("approveBtn").addEventListener("click", async () => {
  if (!currentData) return;  // page never loaded — don't act on a stale id
  if (isCifConsultant(currentData)) {
    if (!await showConfirm("Nothing is sent to the consultant yet — press Send on the Document "
        + "Collection form when you are ready. Once you approve those documents you can send "
        + "the Consultant form.",
        { title: "Mark this consultant as shortlisted?", confirmText: "Shortlisted" })) return;
  } else if (currentData.candidate_type === "ONDEMAND") {
    if (!await showConfirm("This approves the Consultant form. You can then "
        + "mark the onboarding complete.",
        { title: "Approve this consultant?", confirmText: "Approve" })) return;
  } else if (!await showConfirm("Nothing is sent to the candidate yet — press Send on the Document "
      + "Collection form when you are ready. Once you approve those documents you can send "
      + "the BGV form, or finish the onboarding without it.",
      { title: "Mark this candidate as shortlisted?", confirmText: "Shortlisted" })) return;
  try {
    await apiFetch(`/hr/candidates/${candidateId}/approve`, { method: "POST", body: JSON.stringify({}) });
    await load();
  } catch (err) {
    showError(err.message);
  }
});

// Rejecting ends the application for good, so it asks for the same
// type-the-name confirmation the dashboard uses before deleting a candidate —
// a misplaced click on a red button should not be able to close someone out.
function closeRejectModal() {
  document.getElementById("rejectModal").classList.add("hidden");
}

document.getElementById("rejectBtn").addEventListener("click", () => {
  if (!currentData) return;  // page never loaded — don't act on a stale id
  document.getElementById("rejectCandName").textContent = currentData.name;
  document.getElementById("rejectCandNameConfirm").textContent = currentData.name;
  const input = document.getElementById("rejectConfirmInput");
  input.value = "";
  document.getElementById("rejectReason").value = "";
  document.getElementById("confirmRejectBtn").disabled = true;
  document.getElementById("rejectModal").classList.remove("hidden");
  input.focus();
});

document.getElementById("rejectConfirmInput").addEventListener("input", (e) => {
  document.getElementById("confirmRejectBtn").disabled =
    !currentData || e.target.value !== currentData.name;
});

// Enter confirms once the name matches; Escape cancels.
document.getElementById("rejectConfirmInput").addEventListener("keydown", (e) => {
  const btn = document.getElementById("confirmRejectBtn");
  if (e.key === "Enter" && !btn.disabled) { e.preventDefault(); btn.click(); }
  else if (e.key === "Escape") { e.preventDefault(); closeRejectModal(); }
});

document.getElementById("confirmRejectBtn").addEventListener("click", async () => {
  // Re-check rather than trust the disabled attribute: currentData can have
  // been reloaded under a stale modal.
  if (!currentData ||
      document.getElementById("rejectConfirmInput").value !== currentData.name) return;
  const btn = document.getElementById("confirmRejectBtn");
  btn.disabled = true;
  btn.textContent = "Rejecting...";
  try {
    await apiFetch(`/hr/candidates/${candidateId}/reject`, {
      method: "POST",
      body: JSON.stringify({ reason: document.getElementById("rejectReason").value }),
    });
    closeRejectModal();
    await load();
  } catch (err) {
    showError(err.message);
    btn.disabled = false;
  } finally {
    btn.textContent = "Reject Candidate";
  }
});

load();
