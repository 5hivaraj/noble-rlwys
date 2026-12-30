let data = window.INVENTORY;
const app = document.getElementById("app");
const lightbox = document.getElementById("lightbox");

const facesFmt = new Intl.NumberFormat("en-IN");
const areaFmt = new Intl.NumberFormat("en-IN", { maximumFractionDigits: 1 });

let stationQuery = "";
let activeStateId = null;
let scrollOnRender = false;
let lightboxIndex = -1;
let lightboxPhotos = [];
let currentView = { name: "home" };
let openPicker = null;
let pickerQuery = "";
let userPhotos = [];
let lightboxZoom = 1;
let account = null;
let afterUnlock = null;
let photoNotice = "";
let photoNoticeOk = false;
let photoNoticeTimer = 0;
let inventorySignature = "";
const selectedCatalogueCities = new Set();

function loadAccount() {
  return fetch("/api/admin/session", { cache: "no-store" })
    .then((response) => (response.ok ? response.json() : Promise.reject()))
    .then((payload) => {
      const next = payload.account || null;
      if (JSON.stringify(next) === JSON.stringify(account)) return;
      account = next;
      render();
    })
    .catch(() => {});
}

function isAdmin() {
  return Boolean(account) && (account.role === "admin" || account.role === "superadmin");
}

function canEditPhotos(scope) {
  if (!account) return false;
  if (isAdmin()) return true;
  const [stateId, locationId] = scope.split(":")[1].split("/");
  const assigned = account.assignments || [];
  return assigned.includes(stateId) || assigned.includes(`${stateId}/${locationId}`);
}

function loadLiveInventory() {
  return fetch("/api/inventory", { cache: "no-store" })
    .then((response) => (response.ok ? response.json() : null))
    .then((payload) => {
      if (!payload || !Array.isArray(payload.states) || !Array.isArray(payload.media)) return false;
      const sig = JSON.stringify(payload);
      if (sig === inventorySignature) return false;
      inventorySignature = sig;
      data = payload;
      paintCoverStats();
      return true;
    })
    .catch(() => false);
}

if (!data) {
  loadLiveInventory().then((loaded) => {
    if (loaded) boot();
    else app.innerHTML = '<div class="wrap"><p class="lede">Inventory data did not load.</p></div>';
  });
} else {
  inventorySignature = JSON.stringify(data);
  boot();
}

function boot() {
  window.addEventListener("hashchange", () => {
    closeLightbox();
    openPicker = null;
    pickerQuery = "";
    scrollOnRender = true;
    render();
  });
  document.addEventListener("input", onSearch);
  document.addEventListener("change", onAddPhotos);
  document.getElementById("gate-cancel").addEventListener("click", closePhotoGate);
  document.getElementById("gate-choose-cancel").addEventListener("click", closePhotoGate);
  document.getElementById("gate-continue").addEventListener("click", onPhotoGate);
  document.getElementById("gate-password").addEventListener("keydown", (event) => {
    if (event.key === "Enter") {
      event.preventDefault();
      onPhotoGate();
    }
  });
  document.addEventListener("click", onClick);
  document.addEventListener("keydown", onKey);
  document.addEventListener("wheel", onWheel, { passive: false });
  const cover = document.getElementById("welcome-cover");
  if (cover && sessionStorage.getItem("noble-entered") === "1") {
    cover.classList.add("hidden");
    app.classList.add("visible");
  }
  paintCoverStats();
  render();
  refreshPhotos();
  loadAccount();
  bindCatalogueModal();
  loadLiveInventory().then((changed) => {
    if (changed) render();
  });
  loadUserPhotos()
    .then((changed) => {
      if (changed) render();
    })
    .catch(() => {});
  setInterval(() => {
    if (document.hidden) return;
    loadAccount();
    loadLiveInventory().then((changed) => {
      if (changed) render();
    });
    loadUserPhotos()
      .then((changed) => {
        if (changed) render();
      })
      .catch(() => {});
  }, 15000);
  window.addEventListener("focus", () => {
    loadAccount();
    loadLiveInventory().then((changed) => {
      if (changed) render();
    });
    loadUserPhotos()
      .then((changed) => {
        if (changed) render();
      })
      .catch(() => {});
  });
}

function paintCoverStats() {
  const states = document.getElementById("cover-states");
  const hubs = document.getElementById("cover-hubs");
  const area = document.getElementById("cover-area");
  if (!states || !hubs || !area) return;
  states.textContent = `${facesFmt.format(data.totals.states)} States`;
  hubs.textContent = `${facesFmt.format(data.totals.locations)} Hubs`;
  area.textContent = `${areaFmt.format(data.totals.area)} Sq Ft`;
}

function enterInventory() {
  const cover = document.getElementById("welcome-cover");
  sessionStorage.setItem("noble-entered", "1");
  if (cover) cover.classList.add("hidden");
  app.classList.add("visible");
}

function showCover() {
  const cover = document.getElementById("welcome-cover");
  if (cover) cover.classList.remove("hidden");
}

function exploreInventory() {
  const view = currentView;
  if (!view.state) {
    openPickerMenu("state");
    return;
  }
  if (view.location && view.media) {
    location.hash = `#/${view.state.id}/station/${view.location.id}/media/${view.media.id}`;
    return;
  }
  if (view.location) {
    location.hash = `#/${view.state.id}/station/${view.location.id}`;
    return;
  }
  if (view.media) {
    location.hash = `#/${view.state.id}/media/${view.media.id}`;
    return;
  }
  location.hash = view.mode === "stations" ? `#/${view.state.id}/stations` : `#/${view.state.id}`;
}

function openPhotoDb() {
  return new Promise((resolve, reject) => {
    const request = indexedDB.open("pearl-lampads-photos", 1);
    request.onupgradeneeded = () => {
      const db = request.result;
      if (!db.objectStoreNames.contains("photos")) {
        db.createObjectStore("photos", { keyPath: "id" });
      }
    };
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error);
  });
}

function readLocalPhotoRows() {
  return openPhotoDb().then(
    (db) =>
      new Promise((resolve, reject) => {
        const request = db.transaction("photos", "readonly").objectStore("photos").getAll();
        request.onsuccess = () => resolve(request.result || []);
        request.onerror = () => reject(request.error);
      })
  ).then((rows) => {
    const stationKeys = [...new Set(rows.filter((row) => String(row.scope).startsWith("station:")).map((row) => row.scope.slice(8)))];
    if (stationKeys.length !== 1) return rows;
    const moved = [];
    rows.forEach((row) => {
      if (!String(row.scope).startsWith("media:")) return;
      row.scope = `place:${stationKeys[0]}/${row.scope.slice(6)}`;
      moved.push(row);
    });
    if (!moved.length) return rows;
    return openPhotoDb().then(
      (db) =>
        new Promise((resolve, reject) => {
          const tx = db.transaction("photos", "readwrite");
          const store = tx.objectStore("photos");
          moved.forEach((row) => store.put(row));
          tx.oncomplete = () => resolve(rows);
          tx.onerror = () => reject(tx.error);
        })
    );
  });
}

function deleteLocalPhoto(id) {
  return openPhotoDb().then(
    (db) =>
      new Promise((resolve, reject) => {
        const tx = db.transaction("photos", "readwrite");
        tx.objectStore("photos").delete(id);
        tx.oncomplete = () => resolve();
        tx.onerror = () => reject(tx.error);
      })
  );
}

function photoSignature(photos) {
  return photos.map((photo) => `${photo.id}:${photo.scope}:${photo.localOnly ? 1 : 0}`).join("|");
}

function loadUserPhotos() {
  return Promise.all([
    fetch("/api/photos", { cache: "no-store" }).then((response) => {
      if (!response.ok) throw new Error("photo store");
      return response.json();
    }),
    readLocalPhotoRows().catch(() => []),
  ]).then(([payload, localRows]) => {
    const shared = (payload.photos || []).map((photo) => ({
      id: photo.id,
      scope: photo.scope,
      src: photo.src,
      project: "Added here",
      caption: photo.name,
      video: photo.kind === "video",
    }));
    const sharedIds = new Set(shared.map((photo) => photo.id));
    const local = localRows
      .filter((row) => row && row.blob && !sharedIds.has(row.id))
      .map((row) => ({
        id: row.id,
        scope: row.scope,
        src: URL.createObjectURL(row.blob),
        project: "Added here",
        caption: row.name,
        localOnly: true,
      }));
    const next = shared.concat(local);
    const changed = photoSignature(next) !== photoSignature(userPhotos);
    if (!changed) {
      next.forEach((photo) => {
        if (photo.localOnly && String(photo.src).startsWith("blob:")) URL.revokeObjectURL(photo.src);
      });
      return false;
    }
    userPhotos.forEach((photo) => {
      if (photo.localOnly && String(photo.src).startsWith("blob:")) URL.revokeObjectURL(photo.src);
    });
    userPhotos = next;
    return true;
  });
}

function setPhotoNotice(text, ok = false) {
  photoNotice = text;
  photoNoticeOk = ok;
  clearTimeout(photoNoticeTimer);
  if (!text) return;
  photoNoticeTimer = setTimeout(() => {
    photoNotice = "";
    render();
  }, 6000);
}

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

async function showAddedPhotos(scope, files) {
  setPhotoNotice("Uploading...", true);
  clearTimeout(photoNoticeTimer);
  render();
  try {
    const result = await uploadMedia(scope, files);
    if (result.expired) {
      account = null;
      setPhotoNotice("Your session expired. Sign in again to upload.");
      render();
      return;
    }
    const done = result.pending
      ? "Sent for approval. Your uploads will appear here once an admin approves them."
      : "";
    if (result.errors.length) {
      setPhotoNotice([result.count ? `${result.count} uploaded.` : "", ...result.errors].filter(Boolean).join(" "));
    } else {
      setPhotoNotice(done, true);
    }
    await loadUserPhotos();
    render();
    if (!result.pending && result.count && !result.errors.length) {
      const fresh = document.querySelector(".hero-preview.is-photo, .station-hero, [data-gallery='added']");
      if (fresh) fresh.scrollIntoView({ block: "center" });
    }
  } catch (err) {
    setPhotoNotice("The upload could not be completed. Check your connection and try again.");
    render();
  }
}

function removeUserPhoto(id) {
  const local = userPhotos.find((photo) => photo.id === id && photo.localOnly);
  if (local) {
    return deleteLocalPhoto(id)
      .catch(() => {})
      .then(() => loadUserPhotos())
      .then(() => {
        closeLightbox();
        render();
      });
  }
  return fetch(`/api/photos/${encodeURIComponent(id)}`, { method: "DELETE" })
    .then(async (response) => {
      const payload = await response.json().catch(() => ({}));
      if (response.status === 401) {
        account = null;
        setPhotoNotice("Your session expired. Sign in again to remove photos.");
        render();
        return;
      }
      if (!response.ok) {
        setPhotoNotice(payload.error || "This photo could not be removed.");
        render();
        return;
      }
      if (payload.pending) {
        setPhotoNotice("Removal sent for approval. It stays here until an admin approves it.", true);
        render();
        return;
      }
      setPhotoNotice("");
      return loadUserPhotos().then(() => {
        closeLightbox();
        render();
      });
    })
    .catch(() => {
      setPhotoNotice("The photo store is not reachable.");
      render();
    });
}

function migrateLocalPhotos() {
  if (!isAdmin()) return;
  return readLocalPhotoRows()
    .catch(() => [])
    .then(async (rows) => {
      let sent = false;
      for (const row of rows) {
        if (!row || !row.blob) continue;
        const body = new FormData();
        body.append("scope", row.scope);
        body.append("sourceId", row.id);
        const type = row.blob.type || "image/jpeg";
        body.append("file", new File([row.blob], row.name || "photo.jpg", { type }));
        const response = await fetch("/api/photos", { method: "POST", body });
        if (!response.ok) continue;
        sent = true;
        await deleteLocalPhoto(row.id).catch(() => {});
      }
      if (!sent) return;
      await loadUserPhotos();
      render();
    })
    .catch(() => {});
}

function photosIn(scope) {
  return userPhotos.filter((photo) => photo.scope === scope);
}

function photosAtStation(state, location) {
  const station = stationScope(state, location);
  const prefix = `place:${state.id}/${location.id}/`;
  return userPhotos.filter((photo) => photo.scope === station || photo.scope.startsWith(prefix));
}

function photoPlaceName(photo) {
  if (!photo.scope.startsWith("place:")) return "Station";
  const media = mediaById(photo.scope.split("/").pop());
  return media ? media.name : "Format";
}

function refreshPhotos() {
  fetch("assets/photos/manifest.json")
    .then((response) => (response.ok ? response.json() : null))
    .then((photos) => {
      if (!Array.isArray(photos)) return;
      const same = JSON.stringify(photos) === JSON.stringify(data.photos);
      data.photos = photos;
      if (!same) render();
    })
    .catch(() => {});
}

function mediaById(id) {
  return data.media.find((media) => media.id === id);
}

function esc(value) {
  return String(value ?? "").replace(/[&<>"']/g, (ch) => ({
    "&": "&amp;",
    "<": "&lt;",
    ">": "&gt;",
    '"': "&quot;",
    "'": "&#39;",
  }[ch]));
}

function count(n, singular, plural) {
  const word = n === 1 ? singular : plural;
  return `${facesFmt.format(n)} ${word}`;
}

function areaText(n, approximate) {
  const text = `${areaFmt.format(n)} sq ft`;
  return approximate ? `${text} approx.` : text;
}

function areaMetric(n, approximate) {
  return {
    label: approximate ? "Sq ft, approx." : "Sq ft",
    value: areaFmt.format(n),
  };
}

function photosFor(media) {
  return (data.photos || []).filter((photo) => photo.category === media.name);
}

function parseRoute() {
  let raw = location.hash.replace(/^#\/?/, "");
  try {
    raw = decodeURIComponent(raw);
  } catch (err) {
    /* keep the raw hash */
  }
  const parts = raw.split("/").filter(Boolean);
  if (!parts.length) return { name: "home" };

  const state = data.states.find((item) => item.id === parts[0]);
  if (!state) return { name: "home" };

  if (parts[1] === "media" && parts[2]) {
    const media = mediaById(parts[2]);
    if (media) return { name: "media", state, media };
    return { name: "state", state, mode: "media" };
  }

  if (parts[1] === "station" && parts[2]) {
    const location = state.locations.find((item) => item.id === parts[2]);
    if (!location) return { name: "state", state, mode: "stations" };
    if (parts[3] === "media" && parts[4]) {
      const media = mediaById(parts[4]);
      if (media) return { name: "place", state, location, media };
    }
    return { name: "station", state, location };
  }

  if (parts[1] === "stations") return { name: "state", state, mode: "stations" };
  return { name: "state", state, mode: "media" };
}

function setTitle(parts) {
  document.title = [...parts, "Pearl Tech Solutions"].filter(Boolean).join(" — ");
}

function topbar() {
  return `
    <header class="navbar">
      <a class="brand-lockup" href="#/">
        <img class="brand-logo" src="assets/pearl-tech-solutions.jpg" width="800" height="179" alt="Pearl Tech Solutions">
      </a>
      <div class="nav-right">
        <button type="button" class="nav-cat-btn" data-open-catalogue>Download Catalogue</button>
        <a class="replay-cover-btn nav-admin-link" href="/admin">${account ? (isAdmin() ? "Admin Panel" : "My Panel") : "Sign In"}</a>
        <button type="button" class="replay-cover-btn" data-show-cover>Welcome Cover</button>
      </div>
    </header>
    <section class="hero-banner">
      <div class="hero-copy">
        <h2>RAILWAY SIGNAGE &amp; DISPLAY INVENTORY</h2>
        <p>Out-of-home media and digital displays across the South India railway stations in this inventory.</p>
      </div>
    </section>`;
}

function pickerChoices(kind) {
  const view = currentView;
  if (kind === "state") {
    const options = data.states.map((state) => ({
      label: state.name,
      meta: count(state.locationsCount, "location", "locations"),
      href: `#/${state.id}`,
      selected: Boolean(view.state && view.state.id === state.id),
    }));
    return [{ label: "All states", meta: "", href: "#/", selected: !view.state }, ...options];
  }
  if (!view.state) return [];
  if (kind === "format") {
    const formats = view.location
      ? [...new Set(view.location.assets.map((asset) => asset.mediaId))].map((id) => mediaById(id)).filter(Boolean)
      : view.state.media.map((rollup) => mediaById(rollup.id));
    const options = formats.map((media) => ({
      label: media.alias ? `${media.name} (${media.alias})` : media.name,
      meta: "",
      href: view.location
        ? `#/${view.state.id}/station/${view.location.id}/media/${media.id}`
        : `#/${view.state.id}/media/${media.id}`,
      selected: Boolean(view.media && view.media.id === media.id),
    }));
    const allHref = view.location ? `#/${view.state.id}/station/${view.location.id}` : `#/${view.state.id}`;
    const allSelected = !view.media && (view.name === "station" || (view.name === "state" && view.mode === "media"));
    return [{ label: "All formats", meta: "", href: allHref, selected: allSelected }, ...options];
  }
  const stations = view.media
    ? view.state.locations.filter((item) => item.assets.some((asset) => asset.mediaId === view.media.id))
    : view.state.locations;
  const options = stations.map((item) => ({
    label: item.name,
    meta: count(item.faces, "face", "faces"),
    href: view.media
      ? `#/${view.state.id}/station/${item.id}/media/${view.media.id}`
      : `#/${view.state.id}/station/${item.id}`,
    selected: Boolean(view.location && view.location.id === item.id),
  }));
  const allStationsHref = view.media ? `#/${view.state.id}/media/${view.media.id}` : `#/${view.state.id}/stations`;
  const allStationsSelected = !view.location && (view.name === "media" || (view.name === "state" && view.mode === "stations"));
  return [{ label: "All stations", meta: "", href: allStationsHref, selected: allStationsSelected }, ...options];
}

function fieldControl(kind, label, value, disabled) {
  const open = openPicker === kind;
  return `
    <div class="field${disabled ? " is-disabled" : ""}${open ? " is-open" : ""}" data-picker="${kind}">
      <span id="lbl-${kind}">${esc(label)}</span>
      <button type="button" class="field-value" data-picker-toggle="${kind}" aria-label="${esc(label)}: ${esc(value)}" aria-expanded="${open ? "true" : "false"}"${disabled ? " disabled" : ""}>
        <span>${esc(value)}</span>
      </button>
      <div class="field-menu"${open ? "" : " hidden"}>
        <input type="search" placeholder="Search ${esc(label.toLowerCase())}" value="${esc(open ? pickerQuery : "")}" autocomplete="off" data-picker-input="${kind}" aria-label="Search ${esc(label.toLowerCase())}">
        <ul id="picker-list-${kind}"></ul>
      </div>
    </div>`;
}

function pickerBar() {
  const view = currentView;
  const stateValue = view.state ? view.state.name : "Select a state";
  const formatValue = view.media ? view.media.name : (view.state ? "All formats" : "Select a state first");
  const stationValue = view.location ? view.location.name : (view.state ? "All stations" : "Select a state first");
  return `
    <section class="pickers" aria-label="Find a record">
      ${fieldControl("state", "State", stateValue, false)}
      ${fieldControl("station", "Station", stationValue, !view.state)}
      ${fieldControl("format", "Format", formatValue, !view.state)}
    </section>`;
}

function paintPickerList(kind) {
  const list = document.getElementById(`picker-list-${kind}`);
  if (!list) return;
  const query = pickerQuery.trim().toLowerCase();
  const shown = pickerChoices(kind).filter((choice) => {
    if (!query) return true;
    return choice.label.toLowerCase().includes(query);
  });
  if (!shown.length) {
    list.innerHTML = `<li class="picker-empty">No matches</li>`;
    return;
  }
  list.innerHTML = shown
    .map(
      (choice) => `
        <li>
          <a href="${esc(choice.href)}" class="${choice.selected ? "is-selected" : ""}">
            <span>${esc(choice.label)}</span>
            <small>${esc(choice.meta)}</small>
          </a>
        </li>`
    )
    .join("");
}

function closePicker() {
  openPicker = null;
  pickerQuery = "";
  document.querySelectorAll(".field.is-open").forEach((field) => {
    field.classList.remove("is-open");
    const menu = field.querySelector(".field-menu");
    const button = field.querySelector("[data-picker-toggle]");
    if (menu) menu.hidden = true;
    if (button) button.setAttribute("aria-expanded", "false");
  });
}

function openPickerMenu(kind) {
  const field = document.querySelector(`[data-picker="${kind}"]`);
  if (!field || field.classList.contains("is-disabled")) return;
  closePicker();
  openPicker = kind;
  pickerQuery = "";
  field.classList.add("is-open");
  const menu = field.querySelector(".field-menu");
  const button = field.querySelector("[data-picker-toggle]");
  const input = field.querySelector("[data-picker-input]");
  if (menu) menu.hidden = false;
  if (button) button.setAttribute("aria-expanded", "true");
  if (input) {
    input.value = "";
    input.focus();
  }
  paintPickerList(kind);
}

function footer() {
  const notes = (data.notes || []).map((note) => `<p>${esc(note)}</p>`).join("");
  return `<footer class="site-footer">${notes}</footer>`;
}

function shell(body, titleParts) {
  setTitle(titleParts);
  return `${topbar()}<div class="container">${pickerBar()}${body}${footer()}</div>`;
}

function metrics(items, pearl) {
  const cells = items
    .map(
      (item) => `<div><dt>${esc(item.label)}</dt><dd>${esc(item.value)}</dd></div>`
    )
    .join("");
  return `<dl class="metrics${pearl ? " on-pearl" : ""}">${cells}</dl>`;
}

function crumb(items) {
  const html = items
    .map((item, index) => {
      const sep = index ? '<span aria-hidden="true">/</span>' : "";
      const node = item.href
        ? `<a href="${esc(item.href)}">${esc(item.label)}</a>`
        : `<span>${esc(item.label)}</span>`;
      return sep + node;
    })
    .join("");
  return `<nav class="crumb" aria-label="Breadcrumb">${html}</nav>`;
}

function latestIn(scope) {
  const photos = photosIn(scope).filter((photo) => !photo.video);
  return photos.length ? photos[photos.length - 1] : null;
}

function stationScope(state, location) {
  return `station:${state.id}/${location.id}`;
}

function placeScope(state, location, media) {
  return `place:${state.id}/${location.id}/${media.id}`;
}

function previewSrc(media, state, location) {
  if (state && location) {
    const added = latestIn(placeScope(state, location, media));
    if (added) return added.src;
  }
  return media.cardImage || media.preview;
}

function thumbButton(media, state, location) {
  const src = previewSrc(media, state, location);
  const photo = src.startsWith("blob:") || src.startsWith("/api/photos/") || media.cardImage ? " photo" : "";
  return `<button class="thumb-btn" type="button" data-shot-src="${esc(src)}" data-shot-label="${esc(media.name)}" aria-label="Preview ${esc(media.name)}"><img class="thumb${photo}" src="${esc(src)}" alt=""></button>`;
}

function photoHint(scope) {
  if (scope.startsWith("place:")) return "These photos and videos stay with this format at this station. Anyone who opens the inventory can see them.";
  if (scope.startsWith("station:")) return "All photos and videos for this station are shown here, including each format. Anyone who opens the inventory can see them.";
  return "Anyone who opens the inventory can see these pictures.";
}

function photoBox(scope, photos) {
  const shown = photos || photosIn(scope);
  const editable = canEditPhotos(scope);
  const cards = shown
    .map(
      (photo, index) => `
        <div class="shot-wrap">
          <button class="shot" type="button" data-shot="${index}">
            ${photo.video
              ? `<span class="shot-media"><video src="${esc(photo.src)}#t=0.1" preload="metadata" muted playsinline tabindex="-1"></video><span class="play-badge" aria-label="Play video">&#9654;</span></span>`
              : `<img src="${esc(photo.src)}" alt="${esc(photo.caption)}">`}
            <span class="shot-copy">
              <span class="project">${esc((photos ? photoPlaceName(photo) : "Added here") + (photo.localOnly ? " · only on this phone" : ""))}</span>
              <span class="caption">${esc(photo.caption)}</span>
            </span>
          </button>
          ${editable ? `<button class="shot-remove" type="button" data-remove-photo="${esc(photo.id)}">Remove</button>` : ""}
        </div>`
    )
    .join("");
  const empty = shown.length ? "" : `<p class="photo-empty">No photos or videos on this page yet.</p>`;
  const galleryKind = photos ? "station-all" : "added";
  return `
    <section class="photo-box">
      <div class="photo-box-head">
        <h2>Photos &amp; Videos</h2>
        ${editable ? `<button class="add-photo" type="button" data-ask-photo="${esc(scope)}">Add photos or videos</button>` : ""}
      </div>
      <p class="photo-hint">${esc(photoHint(scope))}</p>
      ${photoNotice ? `<p class="gate-error${photoNoticeOk ? " is-ok" : ""}" role="status">${esc(photoNotice)}</p>` : ""}
      <p class="photo-status">${shown.length ? esc(count(shown.length, "item on this page", "items on this page")) : ""}</p>
      ${empty}
      <div class="gallery" data-gallery="${galleryKind}" data-scope="${esc(scope)}">${cards}</div>
    </section>`;
}

function chipHref(media) {
  const state = currentView.state;
  if (state && state.media.some((item) => item.id === media.id)) return `#/${state.id}/media/${media.id}`;
  const owner = data.states.find((item) => item.media.some((row) => row.id === media.id));
  return owner ? `#/${owner.id}/media/${media.id}` : "#/";
}

function formatChips() {
  const chips = data.media
    .filter((media) => media.recorded)
    .map((media) => {
      const active = currentView.media && currentView.media.id === media.id ? " active" : "";
      return `<a class="chip${active}" href="${esc(chipHref(media))}">${esc(media.name)}</a>`;
    })
    .join("");
  return `<div class="chips-row">${chips}</div>`;
}

function popularHubs() {
  const hubs = [];
  data.states.forEach((state) => {
    state.locations.forEach((location) => hubs.push({ state, location }));
  });
  hubs.sort((a, b) => b.location.faces - a.location.faces);
  const cards = hubs
    .slice(0, 4)
    .map(
      ({ state, location }) => `
        <a class="hub-card" href="#/${esc(state.id)}/station/${esc(location.id)}">
          <img src="${esc(latestIn(`station:${state.id}/${location.id}`)?.src || "station-bg.jpg")}" alt="" class="hub-thumb">
          <span class="hub-info">
            <strong>${esc(location.name)}</strong>
            <span>${esc(state.name)} · ${esc(count(location.faces, "face", "faces"))}</span>
          </span>
        </a>`
    )
    .join("");
  return `
    <h3 class="section-title">Popular station hubs</h3>
    <div class="hubs-grid">${cards}</div>`;
}

function dashboardMetrics() {
  const totals = data.totals;
  const items = [
    ["States", facesFmt.format(totals.states)],
    ["Stations / locations", facesFmt.format(totals.locations)],
    ["Display faces", facesFmt.format(totals.faces)],
    ["Total media area", `${areaFmt.format(totals.area)} sq ft`],
  ];
  const boxes = items
    .map(
      ([label, value]) => `
        <div class="metric-box">
          <div>
            <div class="metric-label">${esc(label)}</div>
            <div class="metric-value">${esc(value)}</div>
          </div>
        </div>`
    )
    .join("");
  return `<div class="metrics-grid">${boxes}</div>`;
}

function renderHome() {
  return shell(
    `
      ${dashboardMetrics()}
      ${formatChips()}
      ${popularHubs()}
      <div class="results-panel">Use the <strong>State</strong> field above. Type to search, then choose a <strong>format</strong> or a <strong>station</strong>.</div>
    `,
    []
  );
}

function renderState(state, mode) {
  const mediaCurrent = mode === "media" ? ' aria-current="page"' : "";
  const stationCurrent = mode === "stations" ? ' aria-current="page"' : "";
  const head = `
    ${crumb([{ href: "#/", label: "All states" }, { label: state.name }])}
    <div class="page-head">
      <div>
        <h1>${esc(state.name)}</h1>
        <p class="sub">${esc(count(state.locationsCount, "location", "locations"))}</p>
      </div>
      ${metrics([
        { label: "Faces", value: facesFmt.format(state.faces) },
        areaMetric(state.area, false),
      ])}
    </div>
    <div class="state-bar">
      <nav class="switch" aria-label="Browse this state">
        <a href="#/${esc(state.id)}"${mediaCurrent}>Formats</a>
        <a href="#/${esc(state.id)}/stations"${stationCurrent}>Stations</a>
      </nav>
      <div class="download-actions">
        <a class="dl-btn dl-btn-primary" href="/api/catalogue/pdf?state=${encodeURIComponent(state.id)}">Download State PDF</a>
        <a class="dl-btn" href="/api/catalogue/xlsx?state=${encodeURIComponent(state.id)}">Excel (.xlsx)</a>
        <button type="button" class="dl-btn" data-open-catalogue="${esc(state.id)}">Pick Cities</button>
      </div>
    </div>`;

  const body = mode === "stations" ? stationBrowser(state) : mediaTable(state);
  return shell(head + body, [state.name]);
}

function mediaTable(state) {
  const rows = state.media
    .map((rollup) => {
      const media = mediaById(rollup.id);
      return `
        <tr>
          <td>${thumbButton(media)}</td>
          <td><a href="#/${esc(state.id)}/media/${esc(media.id)}">${esc(media.name)}</a>${media.alias ? `<span class="inline-alias">${esc(media.alias)}</span>` : ""}</td>
          <td class="num">${esc(facesFmt.format(rollup.locations))}</td>
          <td class="num">${esc(facesFmt.format(rollup.faces))}</td>
          <td class="num">${esc(areaText(rollup.area, media.areaApproximate))}</td>
        </tr>`;
    })
    .join("");
  return `
    <div class="table-wrap">
      <table class="sheet">
        <thead><tr><th></th><th>Format</th><th class="num">Locations</th><th class="num">Faces</th><th class="num">Area</th></tr></thead>
        <tbody>${rows}</tbody>
      </table>
    </div>`;
}

function stationBrowser(state) {
  return `
    <div class="list-tools">
      <label>Filter the list
        <input id="station-search" type="search" placeholder="Type a station name" value="${esc(stationQuery)}" autocomplete="off">
      </label>
      <p id="station-count" aria-live="polite"></p>
    </div>
    <div id="station-list"></div>`;
}

function matchingLocations(state) {
  const query = stationQuery.trim().toLowerCase();
  if (!query) return state.locations;
  return state.locations.filter((location) => location.name.toLowerCase().includes(query));
}

function stationCountText(shown, total) {
  if (!stationQuery.trim()) return count(total, "station", "stations");
  const matches = count(shown, "match", "matches");
  return `${matches} of ${facesFmt.format(total)}`;
}

function stationTable(state) {
  const locations = matchingLocations(state);
  if (!locations.length) {
    return `<p class="empty">No station matches “${esc(stationQuery.trim())}”.</p>`;
  }
  const rows = locations
    .map((location) => {
      const approximate = location.assets.length > 0 && location.assets.every((asset) => mediaById(asset.mediaId)?.areaApproximate);
      return `
        <tr>
          <td><a href="#/${esc(state.id)}/station/${esc(location.id)}">${esc(location.name)}</a></td>
          <td class="num">${esc(facesFmt.format(location.formats))}</td>
          <td class="num">${esc(facesFmt.format(location.faces))}</td>
          <td class="num">${esc(areaText(location.area, approximate))}</td>
        </tr>`;
    })
    .join("");
  return `
    <div class="table-wrap">
      <table class="sheet">
        <thead><tr><th>Station</th><th class="num">Formats</th><th class="num">Faces</th><th class="num">Area</th></tr></thead>
        <tbody>${rows}</tbody>
      </table>
    </div>`;
}

function paintStationList(state) {
  const list = document.getElementById("station-list");
  const countNode = document.getElementById("station-count");
  if (!list || !countNode) return;
  const shown = matchingLocations(state);
  countNode.textContent = stationCountText(shown.length, state.locations.length);
  list.innerHTML = stationTable(state);
}

function rowsFor(state, mediaId) {
  const rows = [];
  state.locations.forEach((location) => {
    location.assets.forEach((asset) => {
      if (asset.mediaId === mediaId) rows.push({ location, asset });
    });
  });
  return rows;
}

function renderMedia(state, media) {
  const rollup = state.media.find((item) => item.id === media.id);
  const faces = rollup ? rollup.faces : 0;
  const area = rollup ? rollup.area : 0;
  const locations = rollup ? rollup.locations : 0;
  const alias = media.alias ? `<p class="alias">${esc(media.alias)}</p>` : "";
  const approx = media.areaApproximate
    ? '<p class="approx-note">Areas for this format are approximate.</p>'
    : "";
  const shown = media.cardImage || media.preview;
  const drawing = media.cardImage
    ? ""
    : `<button class="hero-preview" type="button" data-shot-src="${esc(shown)}" data-shot-label="${esc(media.name)}" aria-label="Preview ${esc(media.name)}"><img src="${esc(shown)}" alt=""></button>`;

  const rows = rowsFor(state, media.id)
    .map(({ location, asset }) => `
        <tr>
          <td>${thumbButton(media, state, location)}</td>
          <td><a href="#/${esc(state.id)}/station/${esc(location.id)}/media/${esc(media.id)}">${esc(location.name)}</a></td>
          <td>${esc(asset.size)}</td>
          <td class="num">${esc(facesFmt.format(asset.quantity))}</td>
          <td class="num">${esc(areaText(asset.area, media.areaApproximate))}</td>
          <td class="remarks">${esc(asset.remarks)}</td>
        </tr>`)
    .join("");

  const list = rollup
    ? `
      <div class="table-wrap">
        <table class="sheet">
          <thead><tr><th></th><th>Location</th><th>Size</th><th class="num">Qty</th><th class="num">Area</th><th>Remarks</th></tr></thead>
          <tbody>${rows}</tbody>
        </table>
      </div>`
    : `<p class="empty">This format is not recorded in ${esc(state.name)}.</p>`;

  const model = media.model ? modelPanel(media) : "";

  return shell(
    `
      ${crumb([
        { href: "#/", label: "All states" },
        { href: `#/${state.id}`, label: state.name },
        { label: media.name },
      ])}
      <div class="page-head">
        <h1>${esc(media.name)}</h1>
        ${alias}
        ${metrics(
          [
            { label: "Faces", value: facesFmt.format(faces) },
            { label: "Locations", value: facesFmt.format(locations) },
            areaMetric(area, media.areaApproximate),
          ],
          false
        )}
        ${approx}
      </div>
      ${drawing ? `<div class="preview-row">${drawing}</div>` : ""}
      <p class="photo-hint">Pictures are kept on each station. Open a station to see its photo for this format.</p>
      ${list}
      ${model}
    `,
    [media.name, state.name]
  );
}

function modelPanel(media) {
  const model = media.model;
  const specs = model.specs
    .map((spec) => `<div><dt>${esc(spec.label)}</dt><dd>${esc(spec.value)}</dd></div>`)
    .join("");
  const photos = photosFor(media);
  const gallery = photos
    .map(
      (photo, index) => `
        <button class="shot" type="button" data-shot="${index}">
          <img src="${esc(photo.src)}" alt="${esc(photo.project)} — ${esc(photo.caption)}">
          <span class="shot-copy">
            <span class="project">${esc(photo.project)}</span>
            <span class="caption">${esc(photo.caption)}</span>
          </span>
        </button>`
    )
    .join("");

  return `
    <section class="model">
      <div class="model-layout">
        <div>
          <p class="kicker">Supplied model</p>
          <h2>${esc(model.name)}</h2>
          <p>${esc(model.summary)}</p>
          <dl class="specs">${specs}</dl>
          <p class="model-note">${esc(model.note)}</p>
        </div>
        <div class="gallery" data-gallery="catalog">${gallery}</div>
      </div>
      <p class="disclaimer">${esc(model.disclaimer)}</p>
    </section>`;
}

function renderPlace(state, location, media) {
  const scope = placeScope(state, location, media);
  const latest = latestIn(scope);
  const recorded = location.assets.filter((asset) => asset.mediaId === media.id);
  const shown = latest ? latest.src : media.preview;
  const drawing = `<button class="hero-preview${latest ? " is-photo" : ""}" type="button" data-shot-src="${esc(shown)}" data-shot-label="${esc(location.name)} ${esc(media.name)}" aria-label="Preview ${esc(media.name)} at ${esc(location.name)}"><img src="${esc(shown)}" alt=""></button>`;
  const rows = recorded
    .map(
      (asset) => `
        <tr>
          <td>${esc(asset.size)}</td>
          <td class="num">${esc(facesFmt.format(asset.quantity))}</td>
          <td class="num">${esc(areaText(asset.area, media.areaApproximate))}</td>
          <td class="remarks">${esc(asset.remarks)}</td>
        </tr>`
    )
    .join("");
  const list = recorded.length
    ? `
      <div class="table-wrap">
        <table class="sheet">
          <thead><tr><th>Size</th><th class="num">Qty</th><th class="num">Area</th><th>Remarks</th></tr></thead>
          <tbody>${rows}</tbody>
        </table>
      </div>`
    : `<p class="empty">This format is not recorded at ${esc(location.name)}.</p>`;

  return shell(
    `
      ${crumb([
        { href: "#/", label: "All states" },
        { href: `#/${state.id}/station/${location.id}`, label: location.name },
        { label: media.name },
      ])}
      <div class="page-head">
        <div>
          <h1>${esc(media.name)}</h1>
          <p class="sub">${esc(location.name)} · ${esc(state.name)}</p>
        </div>
      </div>
      <div class="preview-row">${drawing}</div>
      ${photoBox(scope)}
      ${list}
    `,
    [media.name, location.name, state.name]
  );
}

function stationPhoto(state, location) {
  const photo = latestIn(stationScope(state, location));
  if (!photo) return "";
  return `<button class="station-hero" type="button" data-shot-src="${esc(photo.src)}" data-shot-label="${esc(location.name)}" aria-label="Preview ${esc(location.name)}"><img src="${esc(photo.src)}" alt=""></button>`;
}

function renderStation(state, location) {
  const approximate = location.assets.length > 0 && location.assets.every((asset) => mediaById(asset.mediaId)?.areaApproximate);
  const cityToken = encodeURIComponent(`${state.id}/${location.id}`);
  const rows = location.assets
    .map((asset) => {
      const media = mediaById(asset.mediaId);
      if (!media) return "";
      return `
        <tr>
          <td>${thumbButton(media, state, location)}</td>
          <td><a href="#/${esc(state.id)}/station/${esc(location.id)}/media/${esc(media.id)}">${esc(media.name)}</a>${media.alias ? `<span class="inline-alias">${esc(media.alias)}</span>` : ""}</td>
          <td>${esc(asset.size)}</td>
          <td class="num">${esc(facesFmt.format(asset.quantity))}</td>
          <td class="num">${esc(areaText(asset.area, media.areaApproximate))}</td>
          <td class="remarks">${esc(asset.remarks)}</td>
        </tr>`;
    })
    .join("");

  return shell(
    `
      ${crumb([
        { href: "#/", label: "All states" },
        { href: `#/${state.id}/stations`, label: state.name },
        { label: location.name },
      ])}
      <div class="page-head">
        <div>
          <h1>${esc(location.name)}</h1>
          <p class="sub">${esc(state.name)}</p>
        </div>
        ${metrics([
          { label: "Formats", value: facesFmt.format(location.formats) },
          { label: "Faces", value: facesFmt.format(location.faces) },
          areaMetric(location.area, approximate),
        ])}
      </div>
      <div class="download-actions station-downloads">
        <a class="dl-btn dl-btn-primary" href="/api/catalogue/pdf?city=${cityToken}">Download City Catalogue (PDF)</a>
        <a class="dl-btn" href="/api/catalogue/xlsx?city=${cityToken}">Download Excel (.xlsx)</a>
        <button type="button" class="dl-btn" data-open-catalogue="${esc(state.id)}" data-preselect-city="${esc(state.id)}/${esc(location.id)}">Combine Multiple Cities</button>
      </div>
      ${stationPhoto(state, location)}
      ${photoBox(stationScope(state, location), photosAtStation(state, location))}
      <div class="table-wrap">
        <table class="sheet">
          <thead><tr><th></th><th>Format</th><th>Size</th><th class="num">Qty</th><th class="num">Area</th><th>Remarks</th></tr></thead>
          <tbody>${rows || '<tr><td colspan="6" class="empty">No formats recorded at this station yet.</td></tr>'}</tbody>
        </table>
      </div>
    `,
    [location.name, state.name]
  );
}

function render() {
  const view = parseRoute();
  currentView = view;
  const nextStateId = view.state ? view.state.id : null;
  if (nextStateId !== activeStateId) {
    stationQuery = "";
    activeStateId = nextStateId;
  }

  let html = "";
  if (view.name === "home") html = renderHome();
  else if (view.name === "state") html = renderState(view.state, view.mode);
  else if (view.name === "media") html = renderMedia(view.state, view.media);
  else if (view.name === "place") html = renderPlace(view.state, view.location, view.media);
  else html = renderStation(view.state, view.location);

  const search = document.getElementById("station-search");
  const restoreSearch = search && document.activeElement === search;
  const cursor = restoreSearch ? search.selectionStart : null;

  app.innerHTML = html;

  if (view.name === "state" && view.mode === "stations") paintStationList(view.state);

  if (restoreSearch) {
    const input = document.getElementById("station-search");
    if (input) {
      input.focus();
      const pos = cursor ?? input.value.length;
      input.setSelectionRange(pos, pos);
    }
  }

  if (scrollOnRender) {
    scrollOnRender = false;
    window.scrollTo(0, 0);
  }
}

function isImageFile(file) {
  if (file.type.startsWith("image/")) return true;
  return /\.(jpe?g|png|webp|gif|bmp|heic|heif|avif)$/i.test(file.name);
}

function onAddPhotos(event) {
  const input = event.target.closest("[data-add-photos]");
  if (!input || !input.files || !input.files.length) return;
  const scope = input.dataset.addPhotos;
  const files = [...input.files].filter((file) => isImageFile(file) || isVideoFile(file));
  input.value = "";
  closePhotoGate();
  if (!files.length) return;
  showAddedPhotos(scope, files);
}

function onSearch(event) {
  if (event.target.id === "station-search") {
    stationQuery = event.target.value;
    const view = parseRoute();
    if (view.name === "state") paintStationList(view.state);
    return;
  }
  const pickerInput = event.target.closest("[data-picker-input]");
  if (!pickerInput) return;
  pickerQuery = event.target.value;
  paintPickerList(pickerInput.dataset.pickerInput);
}

function showPasswordGate() {
  const gate = document.getElementById("gate");
  const input = document.getElementById("gate-password");
  const error = document.getElementById("gate-error");
  error.textContent = "";
  error.hidden = true;
  document.getElementById("gate-password-step").hidden = false;
  document.getElementById("gate-choose-step").hidden = true;
  document.getElementById("gate-continue").disabled = false;
  input.value = "";
  gate.hidden = false;
  input.focus();
}

// Runs `next` once the visitor has unlocked catalogue downloads.
async function withDownloadAccess(next, onError) {
  try {
    const response = await fetch("/api/catalogue/access", { cache: "no-store" });
    if (!response.ok) throw new Error();
    const access = await response.json();
    if (access.unlocked) return next();
    if (!access.configured) return onError("Downloads are not available yet. Please contact an admin.");
  } catch (err) {
    return onError("The download service is not reachable. Try again shortly.");
  }
  afterUnlock = next;
  showPasswordGate();
}

function showGateError(message) {
  afterUnlock = null;
  showPasswordGate();
  const error = document.getElementById("gate-error");
  document.getElementById("gate-password-text").textContent = "Catalogue downloads are protected.";
  document.getElementById("gate-password").closest("label").hidden = true;
  document.getElementById("gate-continue").hidden = true;
  document.getElementById("gate-cancel").textContent = "Close";
  error.textContent = message;
  error.hidden = false;
  document.getElementById("gate-cancel").focus();
}

function openPhotoGate(scope) {
  const file = document.getElementById("photo-pick");
  if (!file) return;
  file.dataset.addPhotos = scope;
  document.getElementById("gate-choose-text").textContent = isAdmin()
    ? "Choose the photos or videos to add."
    : "Choose the photos or videos to add. An admin will review them before they go live.";
  document.getElementById("gate-password-step").hidden = true;
  document.getElementById("gate-choose-step").hidden = false;
  document.getElementById("gate").hidden = false;
  migrateLocalPhotos();
  try {
    if (typeof file.showPicker === "function") file.showPicker();
  } catch (err) {
    // The Choose pictures button opens the gallery from a direct tap.
  }
}

function openRemoveGate(id) {
  const question = isAdmin() ? "Remove this permanently?" : "Ask an admin to remove this?";
  if (confirm(question)) removeUserPhoto(id);
}

function closePhotoGate() {
  afterUnlock = null;
  document.getElementById("gate").hidden = true;
  document.getElementById("gate-password-step").hidden = false;
  document.getElementById("gate-choose-step").hidden = true;
  document.getElementById("gate-password-text").textContent = "Enter the password to download this catalogue.";
  document.getElementById("gate-password").closest("label").hidden = false;
  document.getElementById("gate-continue").hidden = false;
  document.getElementById("gate-cancel").textContent = "Cancel";
}

async function onPhotoGate() {
  const input = document.getElementById("gate-password");
  const error = document.getElementById("gate-error");
  const button = document.getElementById("gate-continue");
  if (button.disabled) return;
  error.hidden = true;
  button.disabled = true;
  let message = "";
  try {
    const response = await fetch("/api/catalogue/unlock", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ password: input.value }),
    });
    if (!response.ok) {
      const payload = await response.json().catch(() => ({}));
      message = payload.error || "Could not check the password.";
    }
  } catch (err) {
    message = "The download service is not reachable. Try again shortly.";
  }
  button.disabled = false;
  if (message) {
    error.textContent = message;
    error.hidden = false;
    input.focus();
    input.select();
    return;
  }
  const next = afterUnlock;
  closePhotoGate();
  if (next) next();
}

function onClick(event) {
  if (event.target.closest("[data-enter-inventory]")) {
    enterInventory();
    return;
  }
  if (event.target.closest("[data-show-cover]")) {
    showCover();
    return;
  }
  const openCat = event.target.closest("[data-open-catalogue]");
  if (openCat) {
    openCatalogueModal(openCat.dataset.openCatalogue || "", openCat.dataset.preselectCity || "");
    return;
  }
  const download = event.target.closest('a[href^="/api/catalogue/"]');
  if (download) {
    event.preventDefault();
    const href = download.getAttribute("href");
    withDownloadAccess(() => { window.location.href = href; }, showGateError);
    return;
  }
  if (event.target.id === "catalogue-modal") {
    closeCatalogueModal();
    return;
  }
  if (event.target.closest("[data-explore]")) {
    exploreInventory();
    return;
  }
  if (event.target.id === "gate") {
    closePhotoGate();
    return;
  }
  const ask = event.target.closest("[data-ask-photo]");
  if (ask) {
    openPhotoGate(ask.dataset.askPhoto);
    return;
  }
  const toggle = event.target.closest("[data-picker-toggle]");
  if (toggle) {
    const kind = toggle.dataset.pickerToggle;
    if (openPicker === kind) closePicker();
    else openPickerMenu(kind);
    return;
  }
  if (openPicker && !event.target.closest(".field")) closePicker();

  const remove = event.target.closest("[data-remove-photo]");
  if (remove) {
    openRemoveGate(remove.dataset.removePhoto);
    return;
  }
  if (event.target.closest("[data-zoom-in]")) {
    bumpZoom(1);
    return;
  }
  if (event.target.closest("[data-zoom-out]")) {
    bumpZoom(-1);
    return;
  }
  if (event.target.closest("[data-zoom-image]")) {
    lightboxZoom = lightboxZoom > 1 ? 1 : 1.6;
    applyZoom();
    return;
  }
  const direct = event.target.closest("[data-shot-src]");
  if (direct) {
    openLightbox(
      [
        {
          src: direct.dataset.shotSrc,
          project: direct.dataset.shotLabel || "Preview",
          caption: "Click the picture to zoom in",
        },
      ],
      0
    );
    return;
  }
  const shot = event.target.closest("[data-shot]");
  if (shot) {
    const gallery = shot.closest("[data-gallery]");
    let photos = [];
    if (gallery && gallery.dataset.gallery === "station-all" && currentView.location) {
      photos = photosAtStation(currentView.state, currentView.location);
    } else if (gallery && gallery.dataset.gallery === "added") photos = photosIn(gallery.dataset.scope);
    else if (currentView.name === "media") photos = photosFor(currentView.media);
    if (!photos.length) return;
    openLightbox(photos, Number(shot.dataset.shot));
    return;
  }
  if (event.target.closest("[data-close]")) {
    closeLightbox();
    return;
  }
  if (event.target.closest("[data-prev]")) {
    stepLightbox(-1);
    return;
  }
  if (event.target.closest("[data-next]")) {
    stepLightbox(1);
    return;
  }
  if (event.target.id === "lightbox") closeLightbox();
}

function onKey(event) {
  if (!document.getElementById("gate").hidden && event.key === "Escape") {
    closePhotoGate();
    return;
  }
  const catModal = document.getElementById("catalogue-modal");
  if (catModal && !catModal.hidden && event.key === "Escape") {
    closeCatalogueModal();
    return;
  }
  if (openPicker && event.key === "Escape") {
    closePicker();
    return;
  }
  if (openPicker && (event.key === "ArrowDown" || event.key === "ArrowUp")) {
    const links = [...document.querySelectorAll(".field.is-open .field-menu a")];
    if (!links.length) return;
    event.preventDefault();
    const index = links.indexOf(document.activeElement);
    if (event.key === "ArrowDown") (links[index + 1] || links[0]).focus();
    else (index <= 0 ? links[links.length - 1] : links[index - 1]).focus();
    return;
  }
  if (lightboxIndex < 0) return;
  if (event.key === "Escape") closeLightbox();
  if (event.target.tagName === "VIDEO") return;
  if (event.key === "ArrowRight") {
    event.preventDefault();
    stepLightbox(1);
  }
  if (event.key === "ArrowLeft") {
    event.preventDefault();
    stepLightbox(-1);
  }
}

function onWheel(event) {
  if (lightboxIndex < 0 || !event.target.closest(".lightbox-frame")) return;
  event.preventDefault();
  lightboxZoom = Math.min(2.2, Math.max(1, lightboxZoom + (event.deltaY < 0 ? 0.15 : -0.15)));
  applyZoom();
}

function openLightbox(photos, index) {
  lightboxPhotos = photos;
  lightboxIndex = index;
  lightboxZoom = 1;
  paintLightbox();
}

function stepLightbox(delta) {
  if (lightboxIndex < 0 || !lightboxPhotos.length) return;
  lightboxIndex = (lightboxIndex + delta + lightboxPhotos.length) % lightboxPhotos.length;
  lightboxZoom = 1;
  paintLightbox();
}

function bumpZoom(step) {
  const stops = [1, 1.6, 2.2];
  let index = stops.findIndex((stop) => Math.abs(stop - lightboxZoom) < 0.05);
  if (index < 0) index = lightboxZoom < 1.6 ? 0 : 1;
  index = Math.min(stops.length - 1, Math.max(0, index + step));
  lightboxZoom = stops[index];
  applyZoom();
}

function applyZoom() {
  const frame = lightbox.querySelector(".lightbox-frame");
  const img = lightbox.querySelector("[data-zoom-image]");
  if (!frame || !img) return;
  const zoomed = lightboxZoom > 1.01;
  frame.classList.toggle("is-zoomed", zoomed);
  img.style.width = zoomed ? `${Math.round(lightboxZoom * 100)}%` : "";
}

function closeLightbox() {
  lightboxIndex = -1;
  lightboxPhotos = [];
  lightbox.hidden = true;
  lightbox.innerHTML = "";
  document.body.classList.remove("lightbox-open");
}

function paintLightbox() {
  const photo = lightboxPhotos[lightboxIndex];
  if (!photo) {
    closeLightbox();
    return;
  }
  const nav =
    lightboxPhotos.length > 1
      ? `<button class="lightbox-nav lightbox-prev" type="button" data-prev aria-label="Previous photo">Prev</button>
    <button class="lightbox-nav lightbox-next" type="button" data-next aria-label="Next photo">Next</button>`
      : "";
  lightbox.hidden = false;
  document.body.classList.add("lightbox-open");
  lightbox.innerHTML = `
    <button class="lightbox-close" type="button" data-close>Close</button>
    ${photo.video ? "" : `<div class="lightbox-tools">
      <button type="button" data-zoom-out aria-label="Zoom out">−</button>
      <button type="button" data-zoom-in aria-label="Zoom in">+</button>
    </div>`}
    ${nav}
    <figure>
      <div class="lightbox-frame">
        ${photo.video
          ? `<video src="${esc(photo.src)}" controls autoplay playsinline></video>`
          : `<img src="${esc(photo.src)}" alt="${esc(photo.project)} — ${esc(photo.caption)}" data-zoom-image>`}
      </div>
      <figcaption>
        <span class="project">${esc(photo.project)}</span><br>
        ${esc(photo.caption)}
      </figcaption>
    </figure>`;
  applyZoom();
  const close = lightbox.querySelector("[data-close]");
  if (close) close.focus();
}

/* --- Multi-City & State Catalogue Builder Modal --- */

function bindCatalogueModal() {
  const closeBtn = document.getElementById("cat-close");
  const stateFilter = document.getElementById("cat-state-filter");
  const searchInput = document.getElementById("cat-search");
  const selectShown = document.getElementById("cat-select-shown");
  const clearBtn = document.getElementById("cat-clear");
  const listEl = document.getElementById("cat-list");
  const pdfBtn = document.getElementById("cat-download-pdf");
  const xlsxBtn = document.getElementById("cat-download-xlsx");
  if (!closeBtn || !listEl) return;

  closeBtn.addEventListener("click", closeCatalogueModal);
  stateFilter.addEventListener("change", paintCatalogueList);
  searchInput.addEventListener("input", paintCatalogueList);
  selectShown.addEventListener("click", () => {
    listEl.querySelectorAll('input[data-cat-city]').forEach((box) => {
      box.checked = true;
      selectedCatalogueCities.add(box.dataset.catCity);
    });
    paintCatalogueList();
  });
  clearBtn.addEventListener("click", () => {
    selectedCatalogueCities.clear();
    paintCatalogueList();
  });
  listEl.addEventListener("change", (event) => {
    const stateToggle = event.target.closest("[data-cat-state-toggle]");
    if (stateToggle) {
      const stateId = stateToggle.dataset.catStateToggle;
      const st = data.states.find((item) => item.id === stateId);
      if (st) {
        st.locations.forEach((loc) => {
          const token = `${st.id}/${loc.id}`;
          if (stateToggle.checked) selectedCatalogueCities.add(token);
          else selectedCatalogueCities.delete(token);
        });
      }
      paintCatalogueList();
      return;
    }
    const cityBox = event.target.closest("[data-cat-city]");
    if (cityBox) {
      if (cityBox.checked) selectedCatalogueCities.add(cityBox.dataset.catCity);
      else selectedCatalogueCities.delete(cityBox.dataset.catCity);
      updateCatalogueSummary();
      paintCatalogueStateCheckboxes();
    }
  });
  pdfBtn.addEventListener("click", () => downloadSelectedCatalogue("pdf"));
  xlsxBtn.addEventListener("click", () => downloadSelectedCatalogue("xlsx"));
}

function openCatalogueModal(stateId = "", preselectCity = "") {
  const modal = document.getElementById("catalogue-modal");
  const stateFilter = document.getElementById("cat-state-filter");
  const searchInput = document.getElementById("cat-search");
  const err = document.getElementById("cat-error");
  if (!modal || !stateFilter) return;
  if (preselectCity) selectedCatalogueCities.add(preselectCity);
  stateFilter.innerHTML =
    `<option value="">All states (${data.totals.locations} cities)</option>` +
    data.states
      .map((st) => `<option value="${esc(st.id)}">${esc(st.name)} (${st.locationsCount})</option>`)
      .join("");
  stateFilter.value = stateId && data.states.some((s) => s.id === stateId) ? stateId : "";
  searchInput.value = "";
  err.hidden = true;
  paintCatalogueList();
  modal.hidden = false;
  document.body.classList.add("lightbox-open");
  searchInput.focus();
}

function closeCatalogueModal() {
  const modal = document.getElementById("catalogue-modal");
  if (!modal) return;
  modal.hidden = true;
  if (lightboxIndex < 0) document.body.classList.remove("lightbox-open");
}

function paintCatalogueStateCheckboxes() {
  document.querySelectorAll("[data-cat-state-toggle]").forEach((box) => {
    const st = data.states.find((item) => item.id === box.dataset.catStateToggle);
    if (!st || !st.locations.length) return;
    const countSelected = st.locations.filter((loc) => selectedCatalogueCities.has(`${st.id}/${loc.id}`)).length;
    box.checked = countSelected === st.locations.length;
    box.indeterminate = countSelected > 0 && countSelected < st.locations.length;
  });
}

function updateCatalogueSummary() {
  const summaryEl = document.getElementById("cat-summary");
  const pdfBtn = document.getElementById("cat-download-pdf");
  const xlsxBtn = document.getElementById("cat-download-xlsx");
  let cities = 0;
  let faces = 0;
  let area = 0;
  data.states.forEach((st) => {
    st.locations.forEach((loc) => {
      if (selectedCatalogueCities.has(`${st.id}/${loc.id}`)) {
        cities += 1;
        faces += loc.faces;
        area += loc.area;
      }
    });
  });
  summaryEl.textContent = cities
    ? `${count(cities, "city", "cities")} selected · ${facesFmt.format(faces)} faces · ${areaFmt.format(area)} sq ft`
    : "0 cities selected";
  pdfBtn.disabled = cities === 0;
  xlsxBtn.disabled = cities === 0;
}

function paintCatalogueList() {
  const stateId = document.getElementById("cat-state-filter").value;
  const query = document.getElementById("cat-search").value.trim().toLowerCase();
  const listEl = document.getElementById("cat-list");
  const groups = [];
  data.states.forEach((st) => {
    if (stateId && st.id !== stateId) return;
    const locs = st.locations.filter(
      (loc) => !query || loc.name.toLowerCase().includes(query) || st.name.toLowerCase().includes(query)
    );
    if (!locs.length) return;
    const itemsHtml = locs
      .map((loc) => {
        const token = `${st.id}/${loc.id}`;
        const checked = selectedCatalogueCities.has(token) ? " checked" : "";
        return `
          <label class="cat-city-item">
            <input type="checkbox" data-cat-city="${esc(token)}"${checked}>
            <span class="cat-city-name">${esc(loc.name)}</span>
            <span class="cat-city-meta">${facesFmt.format(loc.faces)} faces · ${areaFmt.format(loc.area)} sq ft</span>
          </label>`;
      })
      .join("");
    groups.push(`
      <div class="cat-group">
        <div class="cat-group-head">
          <label class="cat-state-toggle">
            <input type="checkbox" data-cat-state-toggle="${esc(st.id)}">
            <strong>${esc(st.name)}</strong>
          </label>
          <span class="cat-group-count">${count(locs.length, "city", "cities")}</span>
        </div>
        <div class="cat-city-grid">${itemsHtml}</div>
      </div>`);
  });
  listEl.innerHTML = groups.length ? groups.join("") : `<p class="empty">No matching cities found.</p>`;
  paintCatalogueStateCheckboxes();
  updateCatalogueSummary();
}

function downloadSelectedCatalogue(format) {
  const err = document.getElementById("cat-error");
  err.hidden = true;
  return withDownloadAccess(() => fetchSelectedCatalogue(format), (message) => {
    err.textContent = message;
    err.hidden = false;
  });
}

async function fetchSelectedCatalogue(format) {
  const cities = [...selectedCatalogueCities];
  if (!cities.length) return;
  const pdfBtn = document.getElementById("cat-download-pdf");
  const xlsxBtn = document.getElementById("cat-download-xlsx");
  const err = document.getElementById("cat-error");
  err.hidden = true;
  pdfBtn.disabled = true;
  xlsxBtn.disabled = true;
  const activeBtn = format === "pdf" ? pdfBtn : xlsxBtn;
  const prevText = activeBtn.textContent;
  activeBtn.textContent = format === "pdf" ? "Generating PDF..." : "Generating Excel...";
  try {
    const response = await fetch(`/api/catalogue/${format}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ cities }),
    });
    if (!response.ok) {
      const payload = await response.json().catch(() => ({}));
      throw new Error(payload.error || "Could not generate catalogue.");
    }
    const blob = await response.blob();
    const disposition = response.headers.get("Content-Disposition") || "";
    const match = /filename="([^"]+)"/.exec(disposition);
    const filename = match ? match[1] : `Pearl-Railway-Catalogue.${format}`;
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = filename;
    document.body.appendChild(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  } catch (ex) {
    err.textContent = ex.message || "Could not generate catalogue.";
    err.hidden = false;
  } finally {
    activeBtn.textContent = prevText;
    updateCatalogueSummary();
  }
}
