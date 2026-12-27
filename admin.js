const intFmt = new Intl.NumberFormat("en-IN");
const areaFmt = new Intl.NumberFormat("en-IN", { maximumFractionDigits: 1 });

let inventory = null;
let photos = [];
let previews = ["assets/previews/default.svg"];
let activeTab = "cities";
let toastTimer = 0;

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
  document.getElementById("dashboard-view").hidden = true;
  document.getElementById("btn-logout").hidden = true;
  document.getElementById("login-view").hidden = false;
  const err = document.getElementById("login-error");
  err.textContent = errorText;
  err.hidden = !errorText;
  const pw = document.getElementById("login-password");
  pw.value = "";
  pw.focus();
}

function showDashboard() {
  document.getElementById("login-view").hidden = true;
  document.getElementById("dashboard-view").hidden = false;
  document.getElementById("btn-logout").hidden = false;
}

async function loadAllData() {
  const [inv, photoPayload, prevPayload] = await Promise.all([
    api("/api/inventory"),
    api("/api/photos"),
    api("/api/admin/previews").catch(() => ({ previews: ["assets/previews/default.svg"] })),
  ]);
  inventory = inv;
  photos = photoPayload.photos || [];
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
  populateStateFilters();
  renderCitiesTable();
  renderStatesTable();
  renderMediaTable();
  populateUploadSelectors();
  populatePhotoFilters();
  renderPhotosGrid();
}

function renderKpis() {
  const t = inventory.totals;
  const cards = [
    ["States", intFmt.format(t.states)],
    ["Cities / Stations", intFmt.format(t.locations)],
    ["Media Types", intFmt.format(inventory.media.length)],
    ["Total Faces", intFmt.format(t.faces)],
    ["Total Area", `${areaFmt.format(t.area)} sq ft`],
    ["S3 Photos", intFmt.format(photos.length)],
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
  stSel.innerHTML = `<option value="">All States</option><option value="__orphan__">Unlinked / Orphan Photos</option>` + inventory.states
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
  const st = stateById(stateId);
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

  document.getElementById("photo-count-label").textContent = `${list.length} of ${photos.length} photo(s)`;
  const grid = document.getElementById("photos-grid");
  if (!list.length) {
    grid.innerHTML = `<p class="muted" style="grid-column:1/-1;text-align:center;padding:2rem 0">No photos match this filter.</p>`;
    return;
  }
  grid.innerHTML = list
    .map(({ photo, info }) => {
      const dateStr = photo.addedAt ? new Date(photo.addedAt).toLocaleDateString("en-IN", { day: "numeric", month: "short", year: "numeric" }) : "";
      return `
        <article class="photo-card">
          <a href="${esc(photo.src)}" target="_blank" rel="noopener">
            <img src="${esc(photo.src)}" alt="${esc(photo.name)}" loading="lazy">
          </a>
          <div class="photo-card-body">
            <span class="photo-scope-tag${info.orphan ? " is-orphan" : ""}">${esc(info.label)}</span>
            <div class="photo-card-title">${esc(photo.name)}</div>
            <div class="photo-card-meta">Added ${esc(dateStr)}</div>
            <div class="photo-card-actions">
              <button type="button" class="btn btn-outline btn-sm" data-edit-photo="${esc(photo.id)}">Move / Rename</button>
              <button type="button" class="btn btn-danger btn-sm" data-delete-photo="${esc(photo.id)}" data-photo-name="${esc(photo.name)}">Delete</button>
            </div>
          </div>
        </article>`;
    })
    .join("");
}

// --- Modals ---

function closeAllModals() {
  document.querySelectorAll(".modal-backdrop").forEach((m) => { m.hidden = true; });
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
  document.getElementById("edit-photo-img").src = photo.src;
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
    await api("/api/admin/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ password: document.getElementById("login-password").value }),
    });
    showDashboard();
    await loadAllData();
    showToast("Signed in to Admin Console.");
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

document.querySelectorAll(".tab-btn").forEach((btn) => {
  btn.addEventListener("click", () => {
    activeTab = btn.dataset.tab;
    document.querySelectorAll(".tab-btn").forEach((b) => {
      const on = b.dataset.tab === activeTab;
      b.classList.toggle("is-active", on);
      b.setAttribute("aria-selected", on ? "true" : "false");
    });
    document.querySelectorAll(".tab-panel").forEach((panel) => {
      panel.hidden = panel.id !== `tab-${activeTab}`;
    });
  });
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
    showToast("Create or select a state and city first.", true);
    return;
  }
  if (!fileInput.files.length) {
    showToast("Choose at least one image.", true);
    return;
  }
  const scope = mediaId ? `place:${stateId}/${cityId}/${mediaId}` : `station:${stateId}/${cityId}`;
  const formData = new FormData();
  formData.append("scope", scope);
  [...fileInput.files].forEach((f) => formData.append("file", f));

  const btn = document.getElementById("btn-upload-s3");
  btn.disabled = true;
  btn.textContent = "Uploading...";
  try {
    const res = await api("/api/photos", { method: "POST", body: formData });
    fileInput.value = "";
    const fresh = await api("/api/photos");
    photos = fresh.photos || [];
    renderAll();
    showToast(`Uploaded ${res.photos.length} photo(s) to S3.`);
  } catch (ex) {
    showToast(ex.message, true);
  } finally {
    btn.disabled = false;
    btn.textContent = "Upload to S3";
  }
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
    await api(`/api/admin/photos/${encodeURIComponent(photoId)}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ scope, name }),
    });
    const fresh = await api("/api/photos");
    photos = fresh.photos || [];
    closeAllModals();
    renderAll();
    showToast("Photo updated.");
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
    if (!confirm(`Permanently delete "${delPhoto.dataset.photoName}" from S3?`)) return;
    try {
      await api(`/api/photos/${encodeURIComponent(delPhoto.dataset.deletePhoto)}`, { method: "DELETE" });
      photos = photos.filter((p) => p.id !== delPhoto.dataset.deletePhoto);
      renderAll();
      showToast("Deleted photo from S3.");
    } catch (ex) {
      showToast(ex.message, true);
    }
  }
});

document.addEventListener("keydown", (e) => {
  if (e.key === "Escape") closeAllModals();
});

// Boot
(async function init() {
  try {
    const session = await api("/api/admin/session");
    if (session.authenticated) {
      showDashboard();
      await loadAllData();
    } else {
      showLogin();
    }
  } catch {
    showLogin();
  }
})();
