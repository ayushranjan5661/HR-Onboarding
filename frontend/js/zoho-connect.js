// "Connect Zoho" in the sidebar footer of the staff pages that publish to
// Zoho. Each staff user links their own Zoho account; pushes then run on
// their token and are assigned to them (backend app/services/zoho_oauth.py).
// Loaded after ../js/config.js and hr-portal/js/api.js.

const zohoConn = { status: null };

function zohoEsc(s) {
  return String(s ?? "").replaceAll("&", "&amp;").replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;").replaceAll('"', "&quot;");
}

// The page path relative to the portal root, e.g. "hr-portal/candidate.html?id=4",
// so Zoho's redirect lands back where the user was.
function zohoReturnPath() {
  const parts = location.pathname.split("/").filter(Boolean).slice(-2);
  const params = new URLSearchParams(location.search);
  params.delete("zoho");
  params.delete("zoho_error");
  const q = params.toString();
  return parts.join("/") + (q ? `?${q}` : "");
}

async function startZohoConnect() {
  try {
    const { url } = await apiFetch("/hr/zoho/connect", {
      method: "POST", body: JSON.stringify({ return_to: zohoReturnPath() }),
    });
    window.location.href = url;
  } catch (err) {
    zohoNotify(err.message, true);
  }
}

// The app's own dialog on every staff page. The candidate page brings
// showConfirm / showAlert; elsewhere this file draws the same kind of modal,
// so no page falls back to the browser's plain confirm() / alert().
function zohoDialog(message, { title, okText = "OK", cancelText = null, danger = false }) {
  let modal = document.getElementById("zohoDialog");
  if (!modal) {
    modal = document.createElement("div");
    modal.id = "zohoDialog";
    modal.className = "modal-backdrop hidden";
    document.body.appendChild(modal);
  }
  return new Promise(resolve => {
    modal.innerHTML = `
      <div class="modal" role="dialog" aria-modal="true" aria-label="${zohoEsc(title)}">
        <h3>${zohoEsc(title)}</h3>
        <p style="color:var(--muted);font-size:0.9rem;margin:0;">${zohoEsc(message)}</p>
        <div class="modal-actions">
          ${cancelText ? `<button type="button" class="btn btn-outline" data-v="0">${zohoEsc(cancelText)}</button>` : ""}
          <button type="button" class="btn ${danger ? "btn-danger" : "btn-primary"}" data-v="1">${zohoEsc(okText)}</button>
        </div>
      </div>`;
    modal.classList.remove("hidden");
    const done = v => {
      document.removeEventListener("keydown", onKey, true);
      modal.classList.add("hidden");
      resolve(v);
    };
    const onKey = e => {
      if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); done(false); }
    };
    document.addEventListener("keydown", onKey, true);
    modal.querySelectorAll("button[data-v]").forEach(b => { b.onclick = () => done(b.dataset.v === "1"); });
    modal.querySelector('button[data-v="1"]').focus();
  });
}

function zohoConfirm(message, opts) {
  return typeof showConfirm === "function"
    ? showConfirm(message, { title: opts.title, confirmText: opts.okText, danger: opts.danger })
    : zohoDialog(message, { cancelText: "Cancel", ...opts });
}

async function disconnectZoho() {
  const ok = await zohoConfirm("Publishing to Zoho will stop working for you until you connect again.",
                               { title: "Disconnect Zoho?", okText: "Disconnect", danger: true });
  if (!ok) return;
  try {
    renderZohoIfChanged(await apiFetch("/hr/zoho/disconnect", { method: "POST" }));
  } catch (err) {
    zohoNotify(err.message, true);
  }
}

// Called by a page when a push comes back 428 (not connected).
async function promptZohoConnect(message) {
  const ok = await zohoConfirm(message, { title: "Connect Zoho", okText: "Connect Zoho" });
  if (ok) startZohoConnect();
}

function zohoNotify(message, danger) {
  const title = danger ? "Zoho connection failed" : "Zoho connected";
  if (typeof showAlert === "function") showAlert(message, { title, danger });
  else zohoDialog(message, { title, danger });
}

function renderZohoConnect() {
  const box = document.getElementById("zohoConnectBox");
  const s = zohoConn.status;
  if (!box) return;
  if (!s || s.mode !== "user") { box.innerHTML = ""; return; }
  box.innerHTML = s.connected
    ? `<div class="zoho-card" title="Zoho: ${zohoEsc(s.zoho_email)}">
         <div class="zoho-card-head">
           <span class="zoho-status"><span class="zoho-dot"></span><span>Zoho connected</span></span>
           <button type="button" class="zoho-disconnect" onclick="disconnectZoho()">Disconnect</button>
         </div>
         <div class="zoho-email">${zohoEsc(s.zoho_email)}</div>
         ${s.zoho_employee_id ? `<div class="zoho-meta">Employee ID ${zohoEsc(s.zoho_employee_id)}</div>` : ""}
       </div>`
    : `<button class="logout-btn" onclick="startZohoConnect()"
               title="${s.configured ? "Link your Zoho account so your pushes are made as you" : "Not set up on the server yet"}"
               ${s.configured ? "" : "disabled"}>Connect Zoho</button>`;
}

// Last known status, per login, so the next page draws the box before its
// first paint instead of popping it in after the request (the sidebar
// footer used to jump on every page change).
const ZOHO_CACHE_KEY = "zohoConnStatus";

function zohoCacheOwner() {
  return String(getToken() || "").slice(-24);
}

function zohoCached() {
  try {
    const c = JSON.parse(sessionStorage.getItem(ZOHO_CACHE_KEY) || "null");
    return c && c.owner && c.owner === zohoCacheOwner() ? c.status : null;
  } catch (e) { return null; }
}

function zohoRemember(status) {
  try {
    if (status) sessionStorage.setItem(ZOHO_CACHE_KEY, JSON.stringify({ owner: zohoCacheOwner(), status }));
    else sessionStorage.removeItem(ZOHO_CACHE_KEY);
  } catch (e) { /* storage full or blocked: just no cache */ }
}

function renderZohoIfChanged(status) {
  const before = JSON.stringify(zohoConn.status);
  zohoConn.status = status;
  zohoRemember(status);
  if (JSON.stringify(status) !== before) renderZohoConnect();
}

let zohoMounted = false;
async function mountZohoConnect() {
  if (zohoMounted) return;
  const footer = document.querySelector(".sidebar-footer");
  if (!footer) return;
  zohoMounted = true;
  if (!document.getElementById("zohoConnectBox")) {
    const box = document.createElement("div");
    box.id = "zohoConnectBox";
    const chip = footer.querySelector(".user-chip");
    chip ? chip.after(box) : footer.prepend(box);
  }
  zohoConn.status = zohoCached();
  renderZohoConnect();

  // Outcome of the Zoho redirect, then drop it from the address bar.
  const params = new URLSearchParams(location.search);
  if (params.has("zoho") || params.has("zoho_error")) {
    const error = params.get("zoho_error");
    history.replaceState(null, "", location.pathname
      + (zohoReturnPath().includes("?") ? "?" + zohoReturnPath().split("?")[1] : ""));
    const notice = () => zohoNotify(error || "Your Zoho account is connected. Records you publish "
                                    + "are now created under your Zoho login and assigned to you.", !!error);
    // After the page's own scripts, so the candidate page's dialog is used.
    if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", notice);
    else notice();
  }

  let fresh = null;
  try {
    fresh = await apiFetch("/hr/zoho/connection");
  } catch (err) {
    fresh = null;
  }
  renderZohoIfChanged(fresh);
}

// The script sits at the end of <body>, so the sidebar already exists: mount
// now, before the first paint. DOMContentLoaded covers a page that loads it
// in <head>.
if (document.readyState === "loading" && !document.querySelector(".sidebar-footer")) {
  document.addEventListener("DOMContentLoaded", mountZohoConnect);
} else {
  mountZohoConnect();
}
