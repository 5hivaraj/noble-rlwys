const intFmt = new Intl.NumberFormat("en-IN");
const areaFmt = new Intl.NumberFormat("en-IN", { maximumFractionDigits: 1 });

let inventory = null;
let photos = [];
let previews = ["assets/previews/default.svg"];
let activeTab = "cities";
let toastTimer = 0;
let me = null;
let fullInventory = null;
let requests = [];
let accounts = [];
let downloadSettings = { configured: false };
let seenDecisions = 0;
let videoLimitMb = 50;
const assigned = new Set();
const ROLE_LABELS = { superadmin: "Super Admin", admin: "Admin", user: "User" };
const ACTION_LABELS = { add: "Add photo", edit: "Edit photo", delete: "Remove photo" };
const baseTitle = document.title;

function esc(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

function showToast(message, isError = false) {
  const el = document.getElementById("toast");
  el.textContent = message;
  el.classList.toggle("is-error", isError);
  el.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => {
    el.hidden = true;
  }, 4200);
}

async function api(url, options = {}) {
  const res = await fetch(url, {
    credentials: "same-origin",
    cache: "no-store",
    ...options,
  });
  const data = await res.json().catch(() => ({}));
  if (res.status === 401 && url !== "/api/admin/login") {
    showLogin("Your session expired. Please sign in again.");
    throw new Error(data.error || "Sign in required");
  }
  if (!res.ok) {
    throw new Error(data.error || `Request failed (${res.status})`);
  }
  return data;
}

function showLogin(errorText = "") {
  me = null;
  requests = [];
  accounts = [];
  document.title = baseTitle;
  closeAllModals();
  document.getElementById("role-badge").textContent = "Staff Console";
  document.getElementById("dashboard-view").hidden = true;
  ["btn-logout", "btn-bell", "btn-account", "account-label"].forEach((id) => { document.getElementById(id).hidden = true; });
  document.getElementById("login-view").hidden = false;
  const err = document.getElementById("login-error");
  err.textContent = errorText;
  err.hidden = !errorText;
  const pw = document.getElementById("login-password");
  pw.value = "";
  const user = document.getElementById("login-username");
  (user.value ? pw : user).focus();
}

function isAdmin() {
  return Boolean(me) && me.role !== "user";
}

async function showDashboard(account) {
  me = account;
  const admin = isAdmin();
  const text = (id, value) => { document.getElementById(id).textContent = value; };
  document.getElementById("login-view").hidden = true;
  document.getElementById("dashboard-view").hidden = false;
  ["btn-logout", "btn-bell"].forEach((id) => { document.getElementById(id).hidden = false; });
  const owner = me.role === "superadmin";
  document.getElementById("btn-account").hidden = !owner;
  document.getElementById("account-label").hidden = owner;
  text("account-label", me.name);
  document.querySelectorAll("[data-admin-only]").forEach((el) => { el.hidden = !admin; });
  text("role-badge", ROLE_LABELS[me.role]);
  text("btn-account", `${me.name} · Password`);
  text("requests-tab-label", admin ? "Approvals" : "My Requests");
  text("requests-title", admin ? "Pending Approvals" : "Waiting for Approval");
  text("requests-help", admin
    ? "Photo and video changes from users stay hidden until an admin approves them."
    : "Your changes go live after an admin approves them.");
  text("upload-help", admin
    ? "Photos and videos go live on the website as soon as they are uploaded."
    : "Choose one of your assigned stations. An admin reviews each photo or video before it goes live.");
  text("library-help", admin
    ? "Browse, reassign, rename, or permanently delete uploaded photos and videos."
    : "Live photos and videos at your assigned stations. Edits and removals need admin approval.");
  text("btn-upload-s3", uploadLabel());
  text("team-help", me.role === "superadmin"
    ? "Create admins and users, change their passwords, and choose which stations each user can work on."
    : "Create users, change their passwords, and choose which stations each user can work on. Ask the super admin to change your own password.");
  text("btn-notice", admin ? "Review now" : "View");
  seenDecisions = Number(localStorage.getItem(`seen-${me.id}`) || 0);
  document.getElementById("notice-banner").hidden = true;
  selectTab(admin ? "cities" : "photos");
  await loadAllData();
}

function uploadLabel() {
  return isAdmin() ? "Upload" : "Send for Approval";
}

function canAccess(stateId, locId) {
  return isAdmin() || me.assignments.includes(stateId) || me.assignments.includes(`${stateId}/${locId}`);
}

function setPhotos(list) {
  photos = (list || []).filter((p) => canAccess(...p.scope.split(":")[1].split("/")));
}

function applyInventory() {
  if (isAdmin()) {
    inventory = fullInventory;
    return;
  }
  const states = fullInventory.states
    .map((st) => ({ ...st, locations: st.locations.filter((l) => canAccess(st.id, l.id)) }))
    .filter((st) => st.locations.length);
  inventory = { ...fullInventory, states };
}

async function loadAllData() {
  const admin = isAdmin();
  const [inv, photoPayload, reqPayload, prevPayload, teamPayload, dlPayload, limitPayload] = await Promise.all([
    api("/api/inventory"),
    api("/api/photos"),
    api("/api/requests"),
    admin ? api("/api/admin/previews").catch(() => ({ previews: [] })) : { previews: [] },
    admin ? api("/api/admin/accounts") : { accounts: [] },
    admin ? api("/api/admin/download-password") : { configured: false },
    api("/api/video-limit"),
  ]);
  setVideoLimit(limitPayload);
  me = reqPayload.account;
  fullInventory = inv;
  applyInventory();
  setPhotos(photoPayload.photos);
  requests = reqPayload.requests;
  accounts = teamPayload.accounts;
  downloadSettings = dlPayload;
  if (prevPayload.previews && prevPayload.previews.length) previews = prevPayload.previews;
  renderAll();
}

function mediaById(id) {
  return (inventory?.media || []).find((m) => m.id === id) || null;
}

function stateById(id) {
  return (inventory?.states || []).find((s) => s.id === id) || null;
}

function photoCountForLocation(stateId, locId) {
  const stScope = `station:${stateId}/${locId}`;
  const placePrefix = `place:${stateId}/${locId}/`;
  return photos.filter((p) => p.scope === stScope || p.scope.startsWith(placePrefix)).length;
}

function renderAll() {
  renderKpis();
  renderRequests();
  if (isAdmin()) {
    populateStateFilters();
    renderCitiesTable();
    renderStatesTable();
    renderMediaTable();
    renderTeam();
    renderDownloadSettings();
  }
  populateUploadSelectors();
  populatePhotoFilters();
  renderPhotosGrid();
}

function renderKpis() {
  const t = inventory.totals;
  const countStatus = (status) => intFmt.format(requests.filter((r) => r.status === status).length);
  const cards = !isAdmin() ? [
    ["Assigned Stations", intFmt.format(inventory.states.reduce((n, st) => n + st.locations.length, 0))],
    ["Live Media", intFmt.format(photos.length)],
    ["Pending", countStatus("pending")],
    ["Approved", countStatus("approved")],
    ["Rejected", countStatus("rejected")],
  ] : [
    ["States", intFmt.format(t.states)],
    ["Cities / Stations", intFmt.format(t.locations)],
    ["Media Types", intFmt.format(inventory.media.length)],
    ["Total Faces", intFmt.format(t.faces)],
    ["Total Area", `${areaFmt.format(t.area)} sq ft`],
    ["Photos & Videos", intFmt.format(photos.length)],
  ];
  document.getElementById("kpi-strip").innerHTML = cards
    .map(([label, val]) => `<div class="kpi-card"><span>${esc(label)}</span><strong>${esc(val)}</strong></div>`)
    .join("");
}

function populateStateFilters() {
  const sel = document.getElementById("filter-city-state");
  const prev = sel.value;
  sel.innerHTML = `<option value="">All States</option>` + inventory.states
    .map((s) => `<option value="${esc(s.id)}">${esc(s.name)} (${s.locationsCount})</option>`)
    .join("");
  if ([...sel.options].some((o) => o.value === prev)) sel.value = prev;
}

function renderCitiesTable() {
  const stateFilter = document.getElementById("filter-city-state").value;
  const query = document.getElementById("filter-city-search").value.trim().toLowerCase();
  const rows = [];
  for (const st of inventory.states) {
    if (stateFilter && st.id !== stateFilter) continue;
    for (const loc of st.locations) {
      if (query && !loc.name.toLowerCase().includes(query) && !st.name.toLowerCase().includes(query)) continue;
      rows.push({ st, loc });
    }
  }
  document.getElementById("city-count-label").textContent = `${rows.length} ${rows.length === 1 ? "city" : "cities"}`;
  const tbody = document.getElementById("cities-tbody");
  if (!rows.length) {
    tbody.innerHTML = `<tr><td colspan="7" class="empty-cell">No matching cities found.</td></tr>`;
    return;
  }
  tbody.innerHTML = rows
    .map(({ st, loc }) => {
      const pCount = photoCountForLocation(st.id, loc.id);
      const token = encodeURIComponent(`${st.id}/${loc.id}`);
      return `
        <tr>
          <td><strong>${esc(loc.name)}</strong></td>
          <td>${esc(st.name)}</td>
          <td class="num">${intFmt.format(loc.formats)}</td>
          <td class="num">${intFmt.format(loc.faces)}</td>
          <td class="num">${areaFmt.format(loc.area)}</td>
          <td class="num">${intFmt.format(pCount)}</td>
          <td class="actions-col">
            <div class="row-actions">
              <button type="button" class="btn btn-primary btn-sm" data-edit-city="${esc(st.id)}/${esc(loc.id)}">Manage Inventory</button>
              <a class="btn btn-outline btn-sm" href="/api/catalogue/pdf?city=${token}">PDF</a>
              <a class="btn btn-outline btn-sm" href="/api/catalogue/xlsx?city=${token}">Excel</a>
              <button type="button" class="btn btn-danger btn-sm" data-delete-city="${esc(st.id)}/${esc(loc.id)}" data-city-label="${esc(loc.name)}">Delete</button>
            </div>
          </td>
        </tr>`;
    })
    .join("");
}

function renderStatesTable() {
  const tbody = document.getElementById("states-tbody");
  if (!inventory.states.length) {
    tbody.innerHTML = `<tr><td colspan="7" class="empty-cell">No states yet. Add your first state above.</td></tr>`;
    return;
  }
  tbody.innerHTML = inventory.states
    .map((st, idx) => `
      <tr>
        <td>
          <div class="row-actions" style="justify-content:flex-start">
            <button type="button" class="btn btn-outline btn-sm" data-move-state="${esc(st.id)}" data-dir="up"${idx === 0 ? " disabled" : ""}>&uarr;</button>
            <button type="button" class="btn btn-outline btn-sm" data-move-state="${esc(st.id)}" data-dir="down"${idx === inventory.states.length - 1 ? " disabled" : ""}>&darr;</button>
          </div>
        </td>
        <td><strong>${esc(st.name)}</strong></td>
        <td><code>${esc(st.id)}</code></td>
        <td class="num">${intFmt.format(st.locationsCount)}</td>
        <td class="num">${intFmt.format(st.faces)}</td>
        <td class="num">${areaFmt.format(st.area)}</td>
        <td class="actions-col">
          <div class="row-actions">
            <a class="btn btn-outline btn-sm" href="/api/catalogue/pdf?state=${encodeURIComponent(st.id)}">PDF</a>
            <button type="button" class="btn btn-outline btn-sm" data-rename-state="${esc(st.id)}" data-state-name="${esc(st.name)}">Rename</button>
            <button type="button" class="btn btn-danger btn-sm" data-delete-state="${esc(st.id)}" data-state-name="${esc(st.name)}" data-state-locs="${st.locationsCount}">Delete</button>
          </div>
        </td>
      </tr>`)
    .join("");
}

function renderMediaTable() {
  const tbody = document.getElementById("media-tbody");
  tbody.innerHTML = inventory.media
    .map((m) => `
      <tr>
        <td><img src="/${esc(m.preview)}" alt="" class="media-icon"></td>
        <td><strong>${esc(m.name)}</strong><br><code style="font-size:0.76rem">${esc(m.id)}</code></td>
        <td>${esc(m.alias || "—")}</td>
        <td class="num">${intFmt.format(m.locations)}</td>
        <td class="num">${intFmt.format(m.faces)}</td>
        <td class="num">${areaFmt.format(m.area)}</td>
        <td>${m.areaApproximate ? "Approximate (~)" : "Exact"}</td>
        <td class="actions-col">
          <div class="row-actions">
            <button type="button" class="btn btn-outline btn-sm" data-edit-media="${esc(m.id)}">Edit</button>
            <button type="button" class="btn btn-danger btn-sm" data-delete-media="${esc(m.id)}" data-media-name="${esc(m.name)}">Delete</button>
          </div>
        </td>
      </tr>`)
    .join("");
}

// --- S3 Photo selectors & grid ---

function populateCityOptions(selectEl, stateId, includeAllLabel = null) {
  const prev = selectEl.value;
  const st = stateById(stateId);
  const items = st ? st.locations : [];
  let html = includeAllLabel !== null ? `<option value="">${esc(includeAllLabel)}</option>` : "";
  html += items.map((l) => `<option value="${esc(l.id)}">${esc(l.name)}</option>`).join("");
  selectEl.innerHTML = html;
  if ([...selectEl.options].some((o) => o.value === prev)) selectEl.value = prev;
}

function populateMediaOptions(selectEl, emptyLabel = "Station Overview (General)") {
  const prev = selectEl.value;
  selectEl.innerHTML = `<option value="">${esc(emptyLabel)}</option>` + inventory.media
    .map((m) => `<option value="${esc(m.id)}">${esc(m.name)}</option>`)
    .join("");
  if ([...selectEl.options].some((o) => o.value === prev)) selectEl.value = prev;
}

function populateUploadSelectors() {
  const stSel = document.getElementById("up-state");
  const prev = stSel.value;
  stSel.innerHTML = inventory.states
    .map((s) => `<option value="${esc(s.id)}">${esc(s.name)}</option>`)
    .join("");
  if ([...stSel.options].some((o) => o.value === prev)) stSel.value = prev;
  populateCityOptions(document.getElementById("up-city"), stSel.value);
  populateMediaOptions(document.getElementById("up-media"));
}

function populatePhotoFilters() {
  const stSel = document.getElementById("filter-photo-state");
  const prev = stSel.value;
  stSel.innerHTML = `<option value="">All States</option>${isAdmin() ? '<option value="__orphan__">Unlinked / Orphan Photos</option>' : ""}` + inventory.states
    .map((s) => `<option value="${esc(s.id)}">${esc(s.name)}</option>`)
    .join("");
  if ([...stSel.options].some((o) => o.value === prev)) stSel.value = prev;
  populateCityOptions(document.getElementById("filter-photo-city"), stSel.value, "All Cities");
}

function describePhotoScope(scope) {
  const parts = scope.split(":");
  const kind = parts[0];
  const segs = (parts[1] || "").split("/");
  const stateId = segs[0] || "";
  const locId = segs[1] || "";
  const mediaId = segs[2] || "";
  const st = ((isAdmin() ? inventory : fullInventory)?.states || []).find((x) => x.id === stateId);
  const loc = st ? st.locations.find((l) => l.id === locId) : null;
  const media = mediaId ? mediaById(mediaId) : null;
  const orphan = !st || !loc || (kind === "place" && !media);
  const label = orphan
    ? `Unlinked (${scope})`
    : kind === "station"
      ? `${loc.name} · ${st.name} (Overview)`
      : `${loc.name} · ${st.name} · ${media.name}`;
  return { stateId, locId, mediaId, orphan, label };
}

function renderPhotosGrid() {
  const stateFilter = document.getElementById("filter-photo-state").value;
  const cityFilter = document.getElementById("filter-photo-city").value;
  const query = document.getElementById("filter-photo-search").value.trim().toLowerCase();

  const list = photos
    .map((p) => ({ photo: p, info: describePhotoScope(p.scope) }))
    .filter(({ photo, info }) => {
      if (stateFilter === "__orphan__") return info.orphan;
      if (stateFilter && info.stateId !== stateFilter) return false;
      if (cityFilter && info.locId !== cityFilter) return false;
      if (query && !photo.name.toLowerCase().includes(query) && !info.label.toLowerCase().includes(query)) return false;
      return true;
    })
    .sort((a, b) => (b.photo.addedAt || 0) - (a.photo.addedAt || 0));

  document.getElementById("photo-count-label").textContent = `${list.length} of ${photos.length} file(s)`;
  const grid = document.getElementById("photos-grid");
  if (!list.length) {
    grid.innerHTML = `<p class="muted" style="grid-column:1/-1;text-align:center;padding:2rem 0">No photos match this filter.</p>`;
    return;
  }
  grid.innerHTML = list
    .map(({ photo, info }) => {
      const dateStr = photo.addedAt ? new Date(photo.addedAt).toLocaleDateString("en-IN", { day: "numeric", month: "short", year: "numeric" }) : "";
      const waiting = !isAdmin() && requests.some((r) => r.status === "pending" && r.photoId === photo.id);
      return `
        <article class="photo-card">
          ${mediaPreview(photo)}
          <div class="photo-card-body">
            <span class="photo-scope-tag${info.orphan ? " is-orphan" : ""}">${esc(info.label)}</span>
            <div class="photo-card-title">${esc(photo.name)}</div>
            <div class="photo-card-meta">Added ${esc(dateStr)}</div>
            <div class="photo-card-actions">
              ${waiting ? '<span class="status-pill status-pending">Waiting for approval</span>' : `
              <button type="button" class="btn btn-outline btn-sm" data-edit-photo="${esc(photo.id)}">Move / Rename</button>
              <button type="button" class="btn btn-danger btn-sm" data-delete-photo="${esc(photo.id)}" data-photo-name="${esc(photo.name)}">${isAdmin() ? "Delete" : "Remove"}</button>`}
            </div>
          </div>
        </article>`;
    })
    .join("");
}

// --- Modals ---

function closeAllModals() {
  document.querySelectorAll(".modal-backdrop").forEach((m) => { m.hidden = true; });
  const vid = document.getElementById("edit-photo-video");
  if (vid.hasAttribute("src")) {
    vid.pause();
    vid.removeAttribute("src");
    vid.load();
  }
}

function openAddCityModal() {
  const sel = document.getElementById("add-city-state");
  sel.innerHTML = inventory.states
    .map((s) => `<option value="${esc(s.id)}">${esc(s.name)}</option>`)
    .join("");
  const currentFilter = document.getElementById("filter-city-state").value;
  if (currentFilter && [...sel.options].some((o) => o.value === currentFilter)) sel.value = currentFilter;
  document.getElementById("add-city-name").value = "";
  document.getElementById("modal-add-city").hidden = false;
  document.getElementById("add-city-name").focus();
}

function makeAssetRowHtml(asset = {}) {
  const mediaOpts = inventory.media
    .map((m) => `<option value="${esc(m.id)}"${asset.mediaId === m.id ? " selected" : ""}>${esc(m.name)}</option>`)
    .join("");
  return `
    <tr>
      <td><select data-field="mediaId">${mediaOpts}</select></td>
      <td><input type="text" data-field="size" value="${esc(asset.size || "")}" placeholder="e.g. 20 x 10 ft" maxlength="160"></td>
      <td><input type="number" data-field="quantity" min="0" step="1" value="${esc(asset.quantity ?? 1)}"></td>
      <td><input type="number" data-field="area" min="0" step="any" value="${esc(asset.area ?? 0)}"></td>
      <td><input type="text" data-field="remarks" value="${esc(asset.remarks || "")}" placeholder="Optional notes" maxlength="300"></td>
      <td><button type="button" class="btn btn-danger btn-sm" data-remove-asset-row>&times;</button></td>
    </tr>`;
}

function openEditCityModal(stateId, locId) {
  const st = stateById(stateId);
  const loc = st?.locations.find((l) => l.id === locId);
  if (!st || !loc) return;
  document.getElementById("edit-city-state-id").value = st.id;
  document.getElementById("edit-city-loc-id").value = loc.id;
  document.getElementById("edit-city-title").textContent = loc.name;
  document.getElementById("edit-city-sub").textContent = `${st.name} · ${loc.formats} formats · ${loc.faces} faces · ${areaFmt.format(loc.area)} sq ft`;
  document.getElementById("edit-city-name").value = loc.name;
  const token = encodeURIComponent(`${st.id}/${loc.id}`);
  document.getElementById("edit-city-pdf").href = `/api/catalogue/pdf?city=${token}`;
  document.getElementById("edit-city-xlsx").href = `/api/catalogue/xlsx?city=${token}`;
  const tbody = document.getElementById("edit-assets-tbody");
  tbody.innerHTML = loc.assets.length
    ? loc.assets.map((a) => makeAssetRowHtml(a)).join("")
    : "";
  document.getElementById("modal-edit-city").hidden = false;
}

function openMediaModal(mediaId = "") {
  const editing = mediaId ? mediaById(mediaId) : null;
  document.getElementById("media-edit-id").value = editing ? editing.id : "";
  document.getElementById("media-modal-title").textContent = editing ? `Edit ${editing.name}` : "Add Media Type";
  document.getElementById("media-name").value = editing ? editing.name : "";
  document.getElementById("media-alias").value = editing?.alias || "";
  document.getElementById("media-approx").checked = Boolean(editing?.areaApproximate);
  const prevSel = document.getElementById("media-preview");
  prevSel.innerHTML = previews
    .map((p) => {
      const label = p.split("/").pop().replace(".svg", "");
      return `<option value="${esc(p)}">${esc(label)}</option>`;
    })
    .join("");
  prevSel.value = editing?.preview || "assets/previews/default.svg";
  if (!prevSel.value && prevSel.options.length) prevSel.selectedIndex = 0;
  document.getElementById("media-preview-img").src = `/${prevSel.value}`;
  document.getElementById("modal-media").hidden = false;
  document.getElementById("media-name").focus();
}

function openEditPhotoModal(photoId) {
  const photo = photos.find((p) => p.id === photoId);
  if (!photo) return;
  const info = describePhotoScope(photo.scope);
  document.getElementById("edit-photo-id").value = photo.id;
  const isVid = photo.kind === "video";
  const img = document.getElementById("edit-photo-img");
  const vid = document.getElementById("edit-photo-video");
  img.hidden = isVid;
  vid.hidden = !isVid;
  if (isVid) vid.src = photo.src;
  else img.src = photo.src;
  document.getElementById("edit-photo-name").value = photo.name;

  const stSel = document.getElementById("edit-photo-state");
  stSel.innerHTML = inventory.states
    .map((s) => `<option value="${esc(s.id)}">${esc(s.name)}</option>`)
    .join("");
  if (stateById(info.stateId)) stSel.value = info.stateId;

  const citySel = document.getElementById("edit-photo-city");
  populateCityOptions(citySel, stSel.value);
  if ([...citySel.options].some((o) => o.value === info.locId)) citySel.value = info.locId;

  const mediaSel = document.getElementById("edit-photo-media");
  populateMediaOptions(mediaSel);
  mediaSel.value = info.mediaId || "";

  document.getElementById("modal-photo").hidden = false;
}

// --- Event Listeners ---

document.getElementById("login-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const btn = document.getElementById("login-submit");
  const err = document.getElementById("login-error");
  err.hidden = true;
  btn.disabled = true;
  try {
    const res = await api("/api/admin/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        username: document.getElementById("login-username").value,
        password: document.getElementById("login-password").value,
      }),
    });
    document.getElementById("login-password").value = "";
    await showDashboard(res.account);
    showToast(`Signed in as ${res.account.name}.`);
  } catch (ex) {
    err.textContent = ex.message;
    err.hidden = false;
  } finally {
    btn.disabled = false;
  }
});

document.getElementById("btn-logout").addEventListener("click", async () => {
  await api("/api/admin/logout", { method: "POST" }).catch(() => {});
  showLogin();
});

function selectTab(tab) {
  activeTab = tab;
  document.querySelectorAll(".tab-btn").forEach((b) => {
    const on = b.dataset.tab === activeTab;
    b.classList.toggle("is-active", on);
    b.setAttribute("aria-selected", on ? "true" : "false");
  });
  document.querySelectorAll(".tab-panel").forEach((panel) => {
    panel.hidden = panel.id !== `tab-${activeTab}`;
  });
  if (inventory && me) renderNotice();
}

document.querySelectorAll(".tab-btn").forEach((btn) => {
  btn.addEventListener("click", () => selectTab(btn.dataset.tab));
});

document.getElementById("filter-city-state").addEventListener("change", renderCitiesTable);
document.getElementById("filter-city-search").addEventListener("input", renderCitiesTable);
document.getElementById("btn-open-add-city").addEventListener("click", openAddCityModal);
document.getElementById("btn-open-add-media").addEventListener("click", () => openMediaModal(""));

document.getElementById("media-preview").addEventListener("change", (e) => {
  document.getElementById("media-preview-img").src = `/${e.target.value}`;
});

document.getElementById("up-state").addEventListener("change", (e) => {
  populateCityOptions(document.getElementById("up-city"), e.target.value);
});

document.getElementById("filter-photo-state").addEventListener("change", (e) => {
  populateCityOptions(document.getElementById("filter-photo-city"), e.target.value, "All Cities");
  renderPhotosGrid();
});
document.getElementById("filter-photo-city").addEventListener("change", renderPhotosGrid);
document.getElementById("filter-photo-search").addEventListener("input", renderPhotosGrid);

document.getElementById("edit-photo-state").addEventListener("change", (e) => {
  populateCityOptions(document.getElementById("edit-photo-city"), e.target.value);
});

document.getElementById("btn-add-asset-row").addEventListener("click", () => {
  const tbody = document.getElementById("edit-assets-tbody");
  tbody.insertAdjacentHTML("beforeend", makeAssetRowHtml());
});

// Add State
document.getElementById("add-state-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const input = document.getElementById("new-state-name");
  try {
    const res = await api("/api/admin/states", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name: input.value }),
    });
    inventory = res.inventory;
    input.value = "";
    renderAll();
    showToast(`Added state "${res.state.name}".`);
  } catch (ex) {
    showToast(ex.message, true);
  }
});

// Add City
document.getElementById("add-city-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const stateId = document.getElementById("add-city-state").value;
  const name = document.getElementById("add-city-name").value;
  try {
    const res = await api(`/api/admin/states/${encodeURIComponent(stateId)}/locations`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name }),
    });
    inventory = res.inventory;
    closeAllModals();
    renderAll();
    showToast(`Added city "${res.location.name}".`);
    openEditCityModal(stateId, res.location.id);
  } catch (ex) {
    showToast(ex.message, true);
  }
});

// Save City & Inventory Rows
document.getElementById("edit-city-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const stateId = document.getElementById("edit-city-state-id").value;
  const locId = document.getElementById("edit-city-loc-id").value;
  const name = document.getElementById("edit-city-name").value;
  const rows = [...document.querySelectorAll("#edit-assets-tbody tr")].map((tr) => ({
    mediaId: tr.querySelector('[data-field="mediaId"]').value,
    size: tr.querySelector('[data-field="size"]').value,
    quantity: Number(tr.querySelector('[data-field="quantity"]').value || 0),
    area: Number(tr.querySelector('[data-field="area"]').value || 0),
    remarks: tr.querySelector('[data-field="remarks"]').value,
  }));
  const btn = document.getElementById("btn-save-city");
  btn.disabled = true;
  try {
    const res = await api(
      `/api/admin/states/${encodeURIComponent(stateId)}/locations/${encodeURIComponent(locId)}`,
      {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ name, assets: rows }),
      }
    );
    inventory = res.inventory;
    closeAllModals();
    renderAll();
    showToast(`Saved "${res.location.name}" (${res.location.assets.length} row(s)).`);
  } catch (ex) {
    showToast(ex.message, true);
  } finally {
    btn.disabled = false;
  }
});

// Save Media Type
document.getElementById("media-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const editId = document.getElementById("media-edit-id").value;
  const payload = {
    name: document.getElementById("media-name").value,
    alias: document.getElementById("media-alias").value,
    preview: document.getElementById("media-preview").value,
    areaApproximate: document.getElementById("media-approx").checked,
  };
  try {
    const res = await api(
      editId ? `/api/admin/media/${encodeURIComponent(editId)}` : "/api/admin/media",
      {
        method: editId ? "PUT" : "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      }
    );
    inventory = res.inventory;
    closeAllModals();
    renderAll();
    showToast(editId ? `Updated "${res.media.name}".` : `Added media type "${res.media.name}".`);
  } catch (ex) {
    showToast(ex.message, true);
  }
});

// Upload Photos to S3
document.getElementById("upload-photo-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const stateId = document.getElementById("up-state").value;
  const cityId = document.getElementById("up-city").value;
  const mediaId = document.getElementById("up-media").value;
  const fileInput = document.getElementById("up-files");
  if (!stateId || !cityId) {
    showToast(isAdmin() ? "Create or select a state and city first." : "No stations are assigned to you yet.", true);
    return;
  }
  if (!fileInput.files.length) {
    showToast("Choose at least one image.", true);
    return;
  }
  const scope = mediaId ? `place:${stateId}/${cityId}/${mediaId}` : `station:${stateId}/${cityId}`;

  const btn = document.getElementById("btn-upload-s3");
  btn.disabled = true;
  btn.textContent = "Uploading...";
  try {
    const res = await uploadMedia(scope, [...fileInput.files]);
    if (res.expired) {
      showLogin("Your session expired. Please sign in again.");
      return;
    }
    if (res.count) {
      fileInput.value = "";
      if (res.pending) await refreshRequests();
      else {
        setPhotos((await api("/api/photos")).photos);
        renderAll();
      }
    }
    const done = res.count ? (res.pending ? `Sent ${plural(res.count, "file")} for approval.` : `Uploaded ${plural(res.count, "file")}.`) : "";
    showToast([done, ...res.errors].filter(Boolean).join(" "), res.errors.length > 0);
  } catch (ex) {
    showToast(ex.message, true);
  } finally {
    btn.disabled = false;
    btn.textContent = uploadLabel();
  }
});

function isVideoFile(file) {
  return file.type.startsWith("video/") || /\.(mp4|m4v|mov|webm)$/i.test(file.name);
}

// Videos go up one per request; photos keep going up together.
async function uploadMedia(scope, files) {
  const videos = files.filter(isVideoFile);
  const images = files.filter((file) => !isVideoFile(file));
  const result = { count: 0, pending: false, errors: [], expired: false };
  const post = async (url, batch) => {
    const body = new FormData();
    body.append("scope", scope);
    batch.forEach((file) => body.append("file", file));
    const response = await fetch(url, { method: "POST", body });
    const payload = await response.json().catch(() => ({}));
    if (response.status === 401) {
      result.expired = true;
      return;
    }
    if (!response.ok) {
      result.errors.push(payload.error || (response.status === 413 ? "That upload is too large." : "That file could not be saved."));
      return;
    }
    result.pending = Boolean(payload.pending);
    result.count += (payload.pending ? payload.requests : payload.photos).length;
  };
  if (videos.length) {
    const response = await fetch("/api/video-limit", { cache: "no-store" });
    if (response.status === 401) return { ...result, expired: true };
    if (!response.ok) throw new Error("Could not check the video size limit.");
    const { limitMb } = await response.json();
    for (const file of videos) {
      if (file.size > limitMb * 1024 * 1024) {
        result.errors.push(`"${file.name}" is larger than the ${limitMb} MB video limit.`);
      } else {
        await post("/api/videos", [file]);
        if (result.expired) return result;
      }
    }
  }
  if (images.length) await post("/api/photos", images);
  return result;
}

function setVideoLimit({ limitMb, maxMb }) {
  videoLimitMb = limitMb;
  document.getElementById("video-limit").value = limitMb;
  document.getElementById("video-limit").max = maxMb;
  document.getElementById("up-files-label").textContent = `Files (videos up to ${limitMb} MB)`;
}

function mediaPreview(item) {
  if (item.kind === "video") return `<video src="${esc(item.src)}#t=0.1" controls preload="metadata" playsinline></video>`;
  return `<a href="${esc(item.src)}" target="_blank" rel="noopener"><img src="${esc(item.src)}" alt="${esc(item.name)}" loading="lazy"></a>`;
}

function actionLabel(r) {
  return r.kind === "video" ? ACTION_LABELS[r.action].replace("photo", "video") : ACTION_LABELS[r.action];
}

document.getElementById("video-limit-form").addEventListener("submit", (e) => {
  e.preventDefault();
  const value = document.getElementById("video-limit").value;
  act(e.submitter, async () => {
    setVideoLimit(await send("/api/admin/video-limit", "PUT", { limitMb: value }));
    showToast(`Video limit set to ${videoLimitMb} MB.`);
  });
});

// Edit / Move S3 Photo
document.getElementById("photo-edit-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const photoId = document.getElementById("edit-photo-id").value;
  const stateId = document.getElementById("edit-photo-state").value;
  const cityId = document.getElementById("edit-photo-city").value;
  const mediaId = document.getElementById("edit-photo-media").value;
  const name = document.getElementById("edit-photo-name").value;
  if (!stateId || !cityId) {
    showToast("Select a state and city.", true);
    return;
  }
  const scope = mediaId ? `place:${stateId}/${cityId}/${mediaId}` : `station:${stateId}/${cityId}`;
  try {
    const res = await api(`/api/admin/photos/${encodeURIComponent(photoId)}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ scope, name }),
    });
    closeAllModals();
    if (res.pending) {
      await refreshRequests();
      showToast("Change sent for approval.");
    } else {
      setPhotos((await api("/api/photos")).photos);
      renderAll();
      showToast("Photo updated.");
    }
  } catch (ex) {
    showToast(ex.message, true);
  }
});

// Delegated table & modal clicks
document.addEventListener("click", async (e) => {
  if (e.target.closest("[data-close-modal]") || e.target.classList.contains("modal-backdrop")) {
    closeAllModals();
    return;
  }
  const remRow = e.target.closest("[data-remove-asset-row]");
  if (remRow) {
    remRow.closest("tr").remove();
    return;
  }
  const editCity = e.target.closest("[data-edit-city]");
  if (editCity) {
    const [sid, lid] = editCity.dataset.editCity.split("/");
    openEditCityModal(sid, lid);
    return;
  }
  const delCity = e.target.closest("[data-delete-city]");
  if (delCity) {
    const [sid, lid] = delCity.dataset.deleteCity.split("/");
    if (!confirm(`Delete city "${delCity.dataset.cityLabel}" and its inventory rows?`)) return;
    try {
      const res = await api(`/api/admin/states/${encodeURIComponent(sid)}/locations/${encodeURIComponent(lid)}`, { method: "DELETE" });
      inventory = res.inventory;
      renderAll();
      showToast(`Deleted "${delCity.dataset.cityLabel}".`);
    } catch (ex) {
      showToast(ex.message, true);
    }
    return;
  }
  const moveState = e.target.closest("[data-move-state]");
  if (moveState) {
    try {
      const res = await api(`/api/admin/states/${encodeURIComponent(moveState.dataset.moveState)}`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ move: moveState.dataset.dir }),
      });
      inventory = res.inventory;
      renderAll();
    } catch (ex) {
      showToast(ex.message, true);
    }
    return;
  }
  const renState = e.target.closest("[data-rename-state]");
  if (renState) {
    const next = prompt("New state name:", renState.dataset.stateName);
    if (!next || next.trim() === renState.dataset.stateName) return;
    try {
      const res = await api(`/api/admin/states/${encodeURIComponent(renState.dataset.renameState)}`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ name: next.trim() }),
      });
      inventory = res.inventory;
      renderAll();
      showToast(`Renamed state to "${res.state.name}".`);
    } catch (ex) {
      showToast(ex.message, true);
    }
    return;
  }
  const delState = e.target.closest("[data-delete-state]");
  if (delState) {
    const locs = Number(delState.dataset.stateLocs || 0);
    const msg = locs > 0
      ? `Delete "${delState.dataset.stateName}" AND all ${locs} cities inside it?`
      : `Delete state "${delState.dataset.stateName}"?`;
    if (!confirm(msg)) return;
    try {
      const res = await api(
        `/api/admin/states/${encodeURIComponent(delState.dataset.deleteState)}${locs > 0 ? "?force=1" : ""}`,
        { method: "DELETE" }
      );
      inventory = res.inventory;
      renderAll();
      showToast(`Deleted "${delState.dataset.stateName}".`);
    } catch (ex) {
      showToast(ex.message, true);
    }
    return;
  }
  const editMedia = e.target.closest("[data-edit-media]");
  if (editMedia) {
    openMediaModal(editMedia.dataset.editMedia);
    return;
  }
  const delMedia = e.target.closest("[data-delete-media]");
  if (delMedia) {
    const mid = delMedia.dataset.deleteMedia;
    const label = delMedia.dataset.mediaName;
    if (!confirm(`Delete media type "${label}"?`)) return;
    try {
      const res = await api(`/api/admin/media/${encodeURIComponent(mid)}`, { method: "DELETE" });
      inventory = res.inventory;
      renderAll();
      showToast(`Deleted "${label}".`);
    } catch (ex) {
      if (ex.message.includes("inventory row") && confirm(`${ex.message}\n\nDelete anyway and remove those rows?`)) {
        try {
          const res = await api(`/api/admin/media/${encodeURIComponent(mid)}?force=1`, { method: "DELETE" });
          inventory = res.inventory;
          renderAll();
          showToast(`Deleted "${label}".`);
        } catch (ex2) {
          showToast(ex2.message, true);
        }
      } else {
        showToast(ex.message, true);
      }
    }
    return;
  }
  const editPhoto = e.target.closest("[data-edit-photo]");
  if (editPhoto) {
    openEditPhotoModal(editPhoto.dataset.editPhoto);
    return;
  }
  const delPhoto = e.target.closest("[data-delete-photo]");
  if (delPhoto) {
    const label = delPhoto.dataset.photoName;
    if (!confirm(isAdmin() ? `Permanently delete "${label}"?` : `Ask an admin to remove "${label}"?`)) return;
    try {
      const res = await api(`/api/photos/${encodeURIComponent(delPhoto.dataset.deletePhoto)}`, { method: "DELETE" });
      if (res.pending) {
        await refreshRequests();
        showToast("Removal sent for approval.");
      } else {
        photos = photos.filter((p) => p.id !== delPhoto.dataset.deletePhoto);
        renderAll();
        showToast("Deleted photo.");
      }
    } catch (ex) {
      showToast(ex.message, true);
    }
  }
});

document.addEventListener("keydown", (e) => {
  if (e.key === "Escape") closeAllModals();
});

// --- Approvals & Notifications ---

function send(url, method, body) {
  return api(url, {
    method,
    headers: { "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
}

function when(ms) {
  return ms ? new Date(ms).toLocaleString("en-IN", { day: "numeric", month: "short", hour: "numeric", minute: "2-digit" }) : "";
}

function plural(n, word) {
  return `${n} ${word}${n === 1 ? "" : "s"}`;
}

function statusPill(status) {
  return `<span class="status-pill status-${esc(status)}">${esc(status[0].toUpperCase() + status.slice(1))}</span>`;
}

function renderNotice() {
  const admin = isAdmin();
  const pending = requests.filter((r) => r.status === "pending").length;
  if (!admin && activeTab === "requests") {
    const latest = Math.max(0, ...requests.map((r) => r.reviewedAt || 0));
    if (latest > seenDecisions) {
      seenDecisions = latest;
      localStorage.setItem(`seen-${me.id}`, String(latest));
    }
  }
  const unseen = admin ? pending : requests.filter((r) => r.reviewedAt > seenDecisions && r.status !== "cancelled").length;
  for (const [id, n] of [["bell-count", unseen], ["requests-count", pending]]) {
    const el = document.getElementById(id);
    el.textContent = n;
    el.hidden = !n;
  }
  document.getElementById("btn-bell").setAttribute("aria-label", `Notifications: ${unseen} new`);
  document.title = unseen ? `(${unseen}) ${baseTitle}` : baseTitle;
  document.getElementById("notice-banner").hidden = !unseen || activeTab === "requests";
  document.getElementById("notice-text").textContent = admin
    ? `${plural(unseen, "change")} waiting for your approval.`
    : `An admin reviewed ${plural(unseen, "request")} you sent.`;
}

function requestChange(r) {
  if (r.action !== "edit") return "";
  const lines = [];
  if (r.before.name !== r.name) lines.push(`Was named: ${r.before.name}`);
  if (r.before.scope !== r.scope) lines.push(`Moved from: ${describePhotoScope(r.before.scope).label}`);
  return lines.map((line) => `<div class="photo-card-meta">${esc(line)}</div>`).join("");
}

function renderRequests() {
  const admin = isAdmin();
  const pending = requests.filter((r) => r.status === "pending");
  const grid = document.getElementById("pending-grid");
  grid.innerHTML = pending.length ? pending.map((r) => `
    <article class="photo-card">
      ${r.src ? mediaPreview(r) : '<div class="no-image">File no longer available</div>'}
      <div class="photo-card-body">
        <span class="status-pill action-${esc(r.action)}">${actionLabel(r)}</span>
        <span class="photo-scope-tag">${esc(describePhotoScope(r.scope).label)}</span>
        <div class="photo-card-title">${esc(r.name)}</div>
        ${requestChange(r)}
        <div class="photo-card-meta">${admin ? `${esc(r.userName)} · ` : ""}${esc(when(r.createdAt))}${r.size ? ` · ${(r.size / 1048576).toFixed(1)} MB` : ""}</div>
        <div class="photo-card-actions">
          ${admin ? `
            <button type="button" class="btn btn-primary btn-sm" data-approve="${esc(r.id)}">Approve</button>
            <button type="button" class="btn btn-danger btn-sm" data-reject="${esc(r.id)}">Reject</button>`
          : `<button type="button" class="btn btn-outline btn-sm" data-cancel-request="${esc(r.id)}">Cancel Request</button>`}
        </div>
      </div>
    </article>`).join("")
    : `<p class="muted grid-empty">${admin ? "Nothing is waiting for approval." : "You have no pending requests."}</p>`;

  const done = requests.filter((r) => r.status !== "pending").sort((a, b) => b.reviewedAt - a.reviewedAt);
  document.getElementById("history-tbody").innerHTML = done.length ? done.map((r) => `
    <tr>
      <td>${actionLabel(r)}</td>
      <td>${esc(r.name)}</td>
      <td>${esc(describePhotoScope(r.scope).label)}</td>
      <td>${esc(r.userName)}</td>
      <td>${statusPill(r.status)}${r.note ? `<div class="photo-card-meta">${esc(r.note)}</div>` : ""}</td>
      <td>${esc(r.reviewedBy)}<div class="photo-card-meta">${esc(when(r.reviewedAt))}</div></td>
    </tr>`).join("") : '<tr><td colspan="6" class="empty-cell">No reviewed requests yet.</td></tr>';
  renderNotice();
}

async function refreshRequests(announce = false) {
  const who = me;
  const payload = await api("/api/requests");
  if (!me || me.id !== who.id) return;
  const before = new Map(requests.map((r) => [r.id, r.status]));
  const moved = JSON.stringify(payload.account.assignments) !== JSON.stringify(me.assignments);
  const changed = payload.requests.some((r) => before.get(r.id) !== r.status);
  me = payload.account;
  if (!changed && !moved) return;
  requests = payload.requests;
  if (announce) {
    const fresh = requests.filter((r) => (isAdmin() ? r.status === "pending" && !before.has(r.id)
      : before.get(r.id) === "pending" && (r.status === "approved" || r.status === "rejected")));
    if (fresh.length) {
      showToast(isAdmin()
        ? `${plural(fresh.length, "new request")} from ${fresh[0].userName}.`
        : `Your request was ${fresh[0].status}: ${fresh[0].name}`);
    }
  }
  if (moved) applyInventory();
  setPhotos((await api("/api/photos")).photos);
  if (moved) renderAll();
  else {
    renderKpis();
    renderRequests();
    renderPhotosGrid();
  }
}

async function act(button, work, message) {
  if (button) button.disabled = true;
  try {
    await work();
    if (message) showToast(message);
  } catch (ex) {
    showToast(ex.message, true);
  } finally {
    if (button) button.disabled = false;
  }
}

async function decide(id, decision, note = "") {
  try {
    await send(`/api/admin/requests/${encodeURIComponent(id)}/${decision}`, "POST", { note });
  } finally {
    await refreshRequests().catch(() => {});
  }
}

// --- Team ---

function assignmentLabel(item) {
  const [stateId, locId] = item.split("/");
  const st = stateById(stateId);
  if (!st) return null;
  if (!locId) return `All of ${st.name}`;
  const loc = st.locations.find((l) => l.id === locId);
  return loc ? loc.name : null;
}

function renderTeam() {
  const tbody = document.getElementById("team-tbody");
  tbody.innerHTML = accounts.length ? accounts.map((a) => {
    const labels = (a.assignments || []).map(assignmentLabel).filter(Boolean);
    const access = a.role !== "user" ? "Everything"
      : labels.length ? labels.slice(0, 4).join(", ") + (labels.length > 4 ? ` +${labels.length - 4} more` : "")
      : "No stations assigned";
    const actions = a.role === "superadmin" ? "" : `
      <div class="row-actions">
        <button type="button" class="btn btn-outline btn-sm" data-edit-account="${esc(a.id)}">Edit</button>
        <button type="button" class="btn btn-outline btn-sm" data-password-account="${esc(a.id)}">Change Password</button>
        <button type="button" class="btn btn-outline btn-sm" data-toggle-account="${esc(a.id)}">${a.active ? "Disable" : "Enable"}</button>
        <button type="button" class="btn btn-danger btn-sm" data-delete-account="${esc(a.id)}">Delete</button>
      </div>`;
    return `
      <tr>
        <td><strong>${esc(a.name)}</strong><div class="photo-card-meta">@${esc(a.username)}</div></td>
        <td>${ROLE_LABELS[a.role]}</td>
        <td>${esc(access)}</td>
        <td><span class="status-pill status-${a.active ? "approved" : "cancelled"}">${a.active ? "Active" : "Disabled"}</span></td>
        <td>${esc(a.createdBy || "—")}</td>
        <td class="actions-col">${actions}</td>
      </tr>`;
  }).join("") : '<tr><td colspan="6" class="empty-cell">No user accounts yet. Add one to get started.</td></tr>';
}

async function reloadTeam() {
  accounts = (await api("/api/admin/accounts")).accounts;
  renderTeam();
}

function renderAssignments() {
  const query = document.getElementById("assign-search").value.trim().toLowerCase();
  const list = document.getElementById("assign-list");
  const open = new Set([...list.querySelectorAll("details[open]")].map((d) => d.dataset.state));
  list.innerHTML = inventory.states.map((st) => {
    const whole = assigned.has(st.id);
    const locs = st.locations.filter((l) => !query || l.name.toLowerCase().includes(query) || st.name.toLowerCase().includes(query));
    if (query && !locs.length) return "";
    const picked = st.locations.filter((l) => assigned.has(`${st.id}/${l.id}`)).length;
    return `
      <details data-state="${esc(st.id)}"${query || open.has(st.id) ? " open" : ""}>
        <summary><strong>${esc(st.name)}</strong> <span class="muted">${whole ? "All stations" : picked ? `${picked} selected` : ""}</span></summary>
        <label class="checkbox-row"><input type="checkbox" data-assign="${esc(st.id)}"${whole ? " checked" : ""}><strong>All stations in ${esc(st.name)}</strong></label>
        <div class="assign-grid">
          ${locs.map((l) => {
            const key = `${st.id}/${l.id}`;
            return `<label class="checkbox-row"><input type="checkbox" data-assign="${esc(key)}"${whole ? " checked disabled" : assigned.has(key) ? " checked" : ""}>${esc(l.name)}</label>`;
          }).join("")}
        </div>
      </details>`;
  }).join("") || '<p class="muted">No matching stations.</p>';
  const labels = [...assigned].map(assignmentLabel);
  document.getElementById("assign-summary").textContent = labels.length
    ? `Assigned: ${labels.join(", ")}`
    : "Nothing assigned yet. This user won't be able to change any photos.";
}

function syncRoleField() {
  document.getElementById("assign-field").hidden = document.getElementById("account-role").value !== "user";
}

function openAccountModal(account = null) {
  const el = (id) => document.getElementById(id);
  el("account-form").reset();
  el("account-password").type = "password";
  el("account-error").hidden = true;
  el("account-edit-id").value = account ? account.id : "";
  el("account-modal-title").textContent = account ? `Edit ${account.name}` : "Add Account";
  el("account-role").value = account ? account.role : "user";
  el("account-role-field").hidden = Boolean(account) || me.role !== "superadmin";
  el("account-name").value = account ? account.name : "";
  el("account-username").value = account ? account.username : "";
  el("account-username").disabled = Boolean(account);
  el("account-password").required = !account;
  el("account-password-fields").hidden = Boolean(account);
  assigned.clear();
  (account ? account.assignments : []).filter(assignmentLabel).forEach((item) => assigned.add(item));
  el("assign-list").innerHTML = "";
  syncRoleField();
  renderAssignments();
  el("modal-account").hidden = false;
  el("account-name").focus();
}

// --- Download password ---

function renderDownloadSettings() {
  const { configured, updatedBy, updatedAt } = downloadSettings;
  document.getElementById("download-status").textContent = configured
    ? `Visitor downloads are on. Password last set by ${updatedBy} on ${when(updatedAt)}. Changing it locks out anyone using the old one.`
    : "Visitor downloads are off. Set a password to allow them.";
  document.getElementById("btn-clear-download").hidden = !configured;
}

// --- Events ---

const byId = (id) => document.getElementById(id);
byId("btn-bell").addEventListener("click", () => selectTab("requests"));
byId("btn-notice").addEventListener("click", () => selectTab("requests"));
byId("btn-open-add-account").addEventListener("click", () => openAccountModal());
byId("account-role").addEventListener("change", syncRoleField);
byId("assign-search").addEventListener("input", renderAssignments);
byId("assign-search").addEventListener("keydown", (e) => { if (e.key === "Enter") e.preventDefault(); });
byId("assign-list").addEventListener("change", (e) => {
  const key = e.target.dataset.assign;
  if (!key) return;
  if (e.target.checked) {
    assigned.add(key);
    if (!key.includes("/")) [...assigned].filter((k) => k.startsWith(`${key}/`)).forEach((k) => assigned.delete(k));
  } else assigned.delete(key);
  const top = byId("assign-list").scrollTop;
  renderAssignments();
  byId("assign-list").scrollTop = top;
  byId("assign-list").querySelector(`[data-assign="${key}"]`)?.focus({ preventScroll: true });
});
document.querySelectorAll("[data-reveal]").forEach((box) => {
  box.addEventListener("change", () => { byId(box.dataset.reveal).type = box.checked ? "text" : "password"; });
});

byId("account-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const id = byId("account-edit-id").value;
  const body = { name: byId("account-name").value };
  if (byId("account-role").value === "user") body.assignments = [...assigned];
  if (!id) Object.assign(body, { password: byId("account-password").value, username: byId("account-username").value, role: byId("account-role").value });
  const btn = byId("btn-save-account");
  btn.disabled = true;
  byId("account-error").hidden = true;
  try {
    const res = await send(id ? `/api/admin/accounts/${id}` : "/api/admin/accounts", id ? "PATCH" : "POST", body);
    closeAllModals();
    byId("account-password").value = "";
    await reloadTeam();
    showToast(id ? `Saved ${res.account.name}.` : `Created account "${res.account.username}".`);
  } catch (ex) {
    byId("account-error").textContent = ex.message;
    byId("account-error").hidden = false;
  } finally {
    btn.disabled = false;
  }
});

byId("reject-form").addEventListener("submit", (e) => {
  e.preventDefault();
  act(e.submitter, async () => {
    await decide(byId("reject-id").value, "reject", byId("reject-note").value);
    closeAllModals();
  }, "Request rejected.");
});

// With an account, set that person's password; without one, change the super admin's own.
function openPasswordModal(account = null) {
  byId("password-form").reset();
  byId("new-password").type = "password";
  byId("password-account-id").value = account ? account.id : "";
  byId("password-title").textContent = account ? `Change Password for ${account.name}` : "Change My Password";
  byId("password-help").hidden = !account;
  byId("current-password-field").hidden = Boolean(account);
  byId("current-password").required = !account;
  byId("modal-password").hidden = false;
  byId(account ? "new-password" : "current-password").focus();
}

byId("btn-account").addEventListener("click", () => openPasswordModal());
byId("password-form").addEventListener("submit", (e) => {
  e.preventDefault();
  const id = byId("password-account-id").value;
  const newPassword = byId("new-password").value;
  const target = accounts.find((a) => a.id === id);
  act(e.submitter, async () => {
    if (id) await send(`/api/admin/accounts/${id}`, "PATCH", { password: newPassword });
    else await send("/api/account/password", "POST", { currentPassword: byId("current-password").value, newPassword });
    e.target.reset();
    closeAllModals();
  }, target ? `Password changed for ${target.name}.` : "Your password was changed.");
});

byId("download-form").addEventListener("submit", (e) => {
  e.preventDefault();
  act(e.submitter, async () => {
    downloadSettings = await send("/api/admin/download-password", "PUT", { password: byId("download-password").value });
    e.target.reset();
    byId("download-password").type = "password";
    renderDownloadSettings();
  }, "Download password saved.");
});
byId("btn-clear-download").addEventListener("click", (e) => {
  if (!confirm("Turn off catalogue downloads for visitors?")) return;
  act(e.currentTarget, async () => {
    downloadSettings = await send("/api/admin/download-password", "DELETE");
    renderDownloadSettings();
  }, "Visitor downloads are off.");
});

document.addEventListener("click", (e) => {
  const btn = e.target.closest("button");
  if (!btn) return;
  const d = btn.dataset;
  const find = (id) => accounts.find((a) => a.id === id);
  if (d.approve) act(btn, () => decide(d.approve, "approve"), "Approved. The change is live.");
  else if (d.reject) {
    byId("reject-id").value = d.reject;
    byId("reject-note").value = "";
    byId("modal-reject").hidden = false;
    byId("reject-note").focus();
  } else if (d.cancelRequest) {
    if (!confirm("Cancel this request?")) return;
    act(btn, async () => {
      await send(`/api/requests/${d.cancelRequest}/cancel`, "POST");
      await refreshRequests();
    }, "Request cancelled.");
  } else if (d.editAccount) openAccountModal(find(d.editAccount));
  else if (d.passwordAccount) openPasswordModal(find(d.passwordAccount));
  else if (d.toggleAccount) {
    const a = find(d.toggleAccount);
    act(btn, async () => {
      await send(`/api/admin/accounts/${a.id}`, "PATCH", { active: !a.active });
      await reloadTeam();
    }, `${a.name} ${a.active ? "disabled" : "enabled"}.`);
  } else if (d.deleteAccount) {
    const a = find(d.deleteAccount);
    if (!confirm(`Delete the account for ${a.name}? Their pending requests will be cancelled.`)) return;
    act(btn, async () => {
      await send(`/api/admin/accounts/${a.id}`, "DELETE");
      await reloadTeam();
      await refreshRequests();
    }, `Deleted ${a.name}.`);
  }
});

setInterval(() => {
  if (me && inventory && !document.hidden) refreshRequests(true).catch(() => {});
}, 15000);
document.addEventListener("visibilitychange", () => {
  if (me && inventory && !document.hidden) refreshRequests(true).catch(() => {});
});

// Boot
(async function init() {
  try {
    const session = await api("/api/admin/session");
    if (session.authenticated) await showDashboard(session.account);
    else showLogin();
  } catch {
    showLogin();
  }
})();
