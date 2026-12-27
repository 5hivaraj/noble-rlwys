"""S3-backed live inventory catalog with validation and automatic rollups."""

import copy
import json
import re
import threading
import time
from collections import defaultdict
from contextlib import closing
from pathlib import Path

from botocore.exceptions import ClientError

from photo_storage import StorageError, is_missing

INVENTORY_KEY = "inventory.json"
SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
PREVIEW_RE = re.compile(r"^assets/previews/[a-z0-9-]+\.svg$")
DEFAULT_PREVIEW = "assets/previews/default.svg"


class ValidationError(ValueError):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def slugify(value):
    out = []
    prev_dash = False
    for ch in str(value or "").strip().lower():
        if ch.isascii() and ch.isalnum():
            out.append(ch)
            prev_dash = False
        elif not prev_dash:
            out.append("-")
            prev_dash = True
    return "".join(out).strip("-")[:64]


def unique_slug(name, used_ids):
    base = slugify(name)
    if not base:
        raise ValidationError("Name must include letters or numbers.")
    candidate = base
    n = 2
    while candidate in used_ids:
        candidate = f"{base[:58]}-{n}"
        n += 1
    return candidate


def round_area(value):
    return round(float(value), 4)


def clean_text(value, field, *, max_len=120, required=False):
    text = str(value if value is not None else "").strip()
    if required and not text:
        raise ValidationError(f"{field} is required.")
    return text[:max_len]


def clean_preview(value):
    text = str(value or "").strip()
    if not text:
        return DEFAULT_PREVIEW
    if not PREVIEW_RE.fullmatch(text):
        raise ValidationError("Preview icon path is not valid.")
    return text


def normalize_asset(raw, valid_media_ids):
    if not isinstance(raw, dict):
        raise ValidationError("Each inventory item must be an object.")
    media_id = str(raw.get("mediaId") or "").strip()
    if media_id not in valid_media_ids:
        raise ValidationError(f"Unknown media type: {media_id or '(empty)'}.")
    size = clean_text(raw.get("size"), "Size", max_len=160)
    remarks = clean_text(raw.get("remarks"), "Remarks", max_len=300)
    try:
        quantity = int(raw.get("quantity", 0))
    except (TypeError, ValueError) as exc:
        raise ValidationError("Quantity must be a whole number.") from exc
    if quantity < 0 or quantity > 1_000_000:
        raise ValidationError("Quantity must be between 0 and 1,000,000.")
    try:
        area = round_area(raw.get("area", 0))
    except (TypeError, ValueError) as exc:
        raise ValidationError("Area must be a number.") from exc
    if area < 0 or area > 100_000_000:
        raise ValidationError("Area must be between 0 and 100,000,000.")
    return {
        "mediaId": media_id,
        "size": size,
        "quantity": quantity,
        "area": area,
        "remarks": remarks,
    }


def recompute_inventory(raw):
    """Validate structure and recompute all station, state, media, and national totals."""
    if not isinstance(raw, dict):
        raise StorageError("Inventory payload must be a JSON object.")

    raw_media = raw.get("media")
    raw_states = raw.get("states")
    if not isinstance(raw_media, list) or not isinstance(raw_states, list):
        raise StorageError("Inventory payload must contain media and states lists.")

    media_list = []
    media_order = {}
    for entry in raw_media:
        if not isinstance(entry, dict):
            raise StorageError("Invalid media entry.")
        media_id = str(entry.get("id") or "").strip()
        if not SLUG_RE.fullmatch(media_id) or media_id in media_order:
            raise StorageError(f"Invalid or duplicate media ID: {media_id}")
        name = clean_text(entry.get("name"), "Media name", max_len=120, required=True)
        alias_raw = entry.get("alias")
        alias = clean_text(alias_raw, "Alias", max_len=120) if alias_raw else None
        if alias == name:
            alias = None
        preview = clean_preview(entry.get("preview"))
        item = {
            "id": media_id,
            "name": name,
            "alias": alias,
            "preview": preview,
            "areaApproximate": bool(entry.get("areaApproximate", False)),
            "recorded": False,
            "faces": 0,
            "area": 0.0,
            "locations": 0,
            "states": 0,
        }
        if entry.get("cardImage"):
            item["cardImage"] = str(entry["cardImage"])
        if isinstance(entry.get("model"), dict):
            item["model"] = copy.deepcopy(entry["model"])
        media_order[media_id] = len(media_list)
        media_list.append(item)

    valid_media_ids = set(media_order)
    national_faces = defaultdict(int)
    national_area = defaultdict(float)
    national_locations = defaultdict(set)
    national_states = defaultdict(set)

    states_out = []
    seen_states = set()
    total_locations = 0
    total_faces = 0
    total_area = 0.0

    for st in raw_states:
        if not isinstance(st, dict):
            raise StorageError("Invalid state entry.")
        state_id = str(st.get("id") or "").strip()
        if not SLUG_RE.fullmatch(state_id) or state_id in seen_states:
            raise StorageError(f"Invalid or duplicate state ID: {state_id}")
        seen_states.add(state_id)
        state_name = clean_text(st.get("name"), "State name", max_len=120, required=True)

        raw_locations = st.get("locations", [])
        if not isinstance(raw_locations, list):
            raise StorageError(f"State {state_id} locations must be a list.")

        state_media_faces = defaultdict(int)
        state_media_area = defaultdict(float)
        state_media_locations = defaultdict(int)

        seen_locations = set()
        locations_out = []
        for loc in raw_locations:
            if not isinstance(loc, dict):
                raise StorageError("Invalid location entry.")
            loc_id = str(loc.get("id") or "").strip()
            if not SLUG_RE.fullmatch(loc_id) or loc_id in seen_locations:
                raise StorageError(f"Invalid or duplicate location ID: {loc_id}")
            seen_locations.add(loc_id)
            loc_name = clean_text(loc.get("name"), "City / station name", max_len=140, required=True)

            raw_assets = loc.get("assets", [])
            if not isinstance(raw_assets, list):
                raise StorageError(f"Assets for {loc_id} must be a list.")

            assets_out = []
            present_media = set()
            for asset in raw_assets:
                if not isinstance(asset, dict):
                    continue
                if str(asset.get("mediaId") or "").strip() not in valid_media_ids:
                    continue
                norm = normalize_asset(asset, valid_media_ids)
                assets_out.append(norm)
                mid = norm["mediaId"]
                present_media.add(mid)
                national_faces[mid] += norm["quantity"]
                national_area[mid] += norm["area"]
                state_media_faces[mid] += norm["quantity"]
                state_media_area[mid] += norm["area"]

            for mid in present_media:
                national_locations[mid].add((state_id, loc_id))
                national_states[mid].add(state_id)
                state_media_locations[mid] += 1

            assets_out.sort(key=lambda a: media_order[a["mediaId"]])
            loc_faces = sum(a["quantity"] for a in assets_out)
            loc_area = round_area(sum(a["area"] for a in assets_out))
            locations_out.append({
                "id": loc_id,
                "name": loc_name,
                "faces": loc_faces,
                "formats": len(present_media),
                "area": loc_area,
                "assets": assets_out,
            })

        locations_out.sort(key=lambda item: item["name"].casefold())
        media_rollups = []
        for item in media_list:
            mid = item["id"]
            if state_media_faces[mid] <= 0 and state_media_locations[mid] == 0:
                continue
            media_rollups.append({
                "id": mid,
                "faces": state_media_faces[mid],
                "area": round_area(state_media_area[mid]),
                "locations": state_media_locations[mid],
            })

        state_faces = sum(loc["faces"] for loc in locations_out)
        state_area = round_area(sum(loc["area"] for loc in locations_out))
        total_locations += len(locations_out)
        total_faces += state_faces
        total_area += state_area
        states_out.append({
            "id": state_id,
            "name": state_name,
            "locationsCount": len(locations_out),
            "faces": state_faces,
            "area": state_area,
            "media": media_rollups,
            "locations": locations_out,
        })

    for item in media_list:
        mid = item["id"]
        item["recorded"] = national_faces[mid] > 0 or len(national_locations[mid]) > 0
        item["faces"] = national_faces[mid]
        item["area"] = round_area(national_area[mid])
        item["locations"] = len(national_locations[mid])
        item["states"] = len(national_states[mid])

    notes = raw.get("notes")
    if not isinstance(notes, list):
        notes = []

    return {
        "title": str(raw.get("title") or "Pearl × Lampads"),
        "eyebrow": str(raw.get("eyebrow") or "Railway branding"),
        "summary": str(raw.get("summary") or "South India station branding. Choose a state, then a format or a station."),
        "notes": [str(n) for n in notes],
        "totals": {
            "states": len(states_out),
            "locations": total_locations,
            "faces": total_faces,
            "area": round_area(total_area),
        },
        "media": media_list,
        "states": states_out,
    }


def resolve_catalogue_selection(inventory, *, cities=None, states=None, include_all=False):
    """Return ordered list of (state, location) pairs matching requested selection."""
    state_map = {st["id"]: st for st in inventory.get("states", [])}
    selected = []
    seen = set()

    def add_pair(st, loc):
        key = (st["id"], loc["id"])
        if key not in seen:
            seen.add(key)
            selected.append((st, loc))

    if include_all:
        for st in inventory.get("states", []):
            for loc in st.get("locations", []):
                add_pair(st, loc)
        return selected

    for state_id in (states or []):
        st = state_map.get(str(state_id or "").strip())
        if st:
            for loc in st.get("locations", []):
                add_pair(st, loc)

    for token in (cities or []):
        raw_token = str(token or "").strip()
        if "/" not in raw_token:
            continue
        state_id, loc_id = raw_token.split("/", 1)
        st = state_map.get(state_id)
        if not st:
            continue
        loc = next((item for item in st.get("locations", []) if item["id"] == loc_id), None)
        if loc:
            add_pair(st, loc)

    return selected


class InventoryStore:
    """Stores the live inventory JSON in S3, seeding once from the bundled seed file."""

    def __init__(self, client, bucket, seed_path):
        self.client = client
        self.bucket = bucket
        self.seed_path = Path(seed_path)
        self.lock = threading.Lock()
        self.snapshot = None

    def _read_s3(self):
        result = self.client.get_object(Bucket=self.bucket, Key=INVENTORY_KEY)
        with closing(result["Body"]) as body:
            return body.read(), result["ETag"]

    def _write_s3(self, payload, etag):
        self.snapshot = None
        encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        result = self.client.put_object(
            Bucket=self.bucket,
            Key=INVENTORY_KEY,
            Body=encoded,
            ContentType="application/json",
            **({"IfNoneMatch": "*"} if etag is None else {"IfMatch": etag}),
        )
        self.snapshot = (time.monotonic() + 5, payload)
        return result["ETag"]

    def _seed_locked(self):
        if not self.seed_path.is_file():
            raise StorageError("Seed inventory file data/assets.json is missing.")
        raw = json.loads(self.seed_path.read_text(encoding="utf-8"))
        computed = recompute_inventory(raw)
        try:
            etag = self._write_s3(computed, None)
            return computed, etag
        except ClientError as exc:
            if exc.response["Error"]["Code"] not in ("PreconditionFailed", "412"):
                raise
            data, etag = self._read_s3()
            computed = recompute_inventory(json.loads(data))
            self.snapshot = (time.monotonic() + 5, computed)
            return computed, etag

    def _load_locked(self):
        try:
            raw, etag = self._read_s3()
        except ClientError as exc:
            if is_missing(exc):
                return self._seed_locked()
            raise
        try:
            parsed = json.loads(raw)
        except (ValueError, UnicodeError) as exc:
            raise StorageError("Invalid inventory JSON in S3.") from exc
        computed = recompute_inventory(parsed)
        self.snapshot = (time.monotonic() + 5, computed)
        return computed, etag

    def get_inventory(self):
        snapshot = self.snapshot
        if snapshot is not None and snapshot[0] > time.monotonic():
            return snapshot[1]
        with self.lock:
            snapshot = self.snapshot
            if snapshot is not None and snapshot[0] > time.monotonic():
                return snapshot[1]
            data, _ = self._load_locked()
            return data

    def _mutate(self, updater):
        with self.lock:
            current, etag = self._load_locked()
            draft = copy.deepcopy(current)
            result = updater(draft)
            computed = recompute_inventory(draft)
            self._write_s3(computed, etag)
            return computed, result

    # --- States ---

    def add_state(self, name):
        clean_name = clean_text(name, "State name", max_len=120, required=True)

        def updater(draft):
            for st in draft["states"]:
                if st["name"].casefold() == clean_name.casefold():
                    raise ValidationError("A state with that name already exists.", 409)
            state_id = unique_slug(clean_name, {st["id"] for st in draft["states"]})
            draft["states"].append({"id": state_id, "name": clean_name, "locations": []})
            return state_id

        inventory, state_id = self._mutate(updater)
        return inventory, next(st for st in inventory["states"] if st["id"] == state_id)

    def update_state(self, state_id, *, name=None, move=None):
        def updater(draft):
            idx = next((i for i, st in enumerate(draft["states"]) if st["id"] == state_id), None)
            if idx is None:
                raise ValidationError("State not found.", 404)
            if name is not None:
                clean_name = clean_text(name, "State name", max_len=120, required=True)
                for i, st in enumerate(draft["states"]):
                    if i != idx and st["name"].casefold() == clean_name.casefold():
                        raise ValidationError("Another state already has that name.", 409)
                draft["states"][idx]["name"] = clean_name
            if move in ("up", "down"):
                target = idx - 1 if move == "up" else idx + 1
                if 0 <= target < len(draft["states"]):
                    draft["states"][idx], draft["states"][target] = (
                        draft["states"][target],
                        draft["states"][idx],
                    )
            return state_id

        inventory, sid = self._mutate(updater)
        return inventory, next(st for st in inventory["states"] if st["id"] == sid)

    def delete_state(self, state_id, *, force=False):
        def updater(draft):
            idx = next((i for i, st in enumerate(draft["states"]) if st["id"] == state_id), None)
            if idx is None:
                raise ValidationError("State not found.", 404)
            if draft["states"][idx].get("locations") and not force:
                raise ValidationError(
                    "This state still has cities/stations. Remove them first or confirm force delete.", 409
                )
            draft["states"].pop(idx)

        inventory, _ = self._mutate(updater)
        return inventory

    # --- Cities / Stations ---

    def add_location(self, state_id, name, assets=None):
        clean_name = clean_text(name, "City / station name", max_len=140, required=True)

        def updater(draft):
            st = next((item for item in draft["states"] if item["id"] == state_id), None)
            if st is None:
                raise ValidationError("State not found.", 404)
            for loc in st["locations"]:
                if loc["name"].casefold() == clean_name.casefold():
                    raise ValidationError("A city/station with that name already exists in this state.", 409)
            valid_media = {m["id"] for m in draft["media"]}
            norm_assets = [normalize_asset(a, valid_media) for a in (assets or [])]
            loc_id = unique_slug(clean_name, {loc["id"] for loc in st["locations"]})
            st["locations"].append({"id": loc_id, "name": clean_name, "assets": norm_assets})
            return loc_id

        inventory, loc_id = self._mutate(updater)
        st = next(item for item in inventory["states"] if item["id"] == state_id)
        return inventory, next(loc for loc in st["locations"] if loc["id"] == loc_id)

    def update_location(self, state_id, location_id, *, name=None, assets=None):
        def updater(draft):
            st = next((item for item in draft["states"] if item["id"] == state_id), None)
            if st is None:
                raise ValidationError("State not found.", 404)
            loc = next((item for item in st["locations"] if item["id"] == location_id), None)
            if loc is None:
                raise ValidationError("City / station not found.", 404)
            if name is not None:
                clean_name = clean_text(name, "City / station name", max_len=140, required=True)
                for other in st["locations"]:
                    if other["id"] != location_id and other["name"].casefold() == clean_name.casefold():
                        raise ValidationError("Another city/station in this state already has that name.", 409)
                loc["name"] = clean_name
            if assets is not None:
                if not isinstance(assets, list):
                    raise ValidationError("Assets must be a list.")
                valid_media = {m["id"] for m in draft["media"]}
                loc["assets"] = [normalize_asset(a, valid_media) for a in assets]
            return location_id

        inventory, lid = self._mutate(updater)
        st = next(item for item in inventory["states"] if item["id"] == state_id)
        return inventory, next(loc for loc in st["locations"] if loc["id"] == lid)

    def delete_location(self, state_id, location_id):
        def updater(draft):
            st = next((item for item in draft["states"] if item["id"] == state_id), None)
            if st is None:
                raise ValidationError("State not found.", 404)
            idx = next((i for i, item in enumerate(st["locations"]) if item["id"] == location_id), None)
            if idx is None:
                raise ValidationError("City / station not found.", 404)
            st["locations"].pop(idx)

        inventory, _ = self._mutate(updater)
        return inventory

    # --- Media Types ---

    def add_media(self, name, *, alias=None, area_approximate=False, preview=None):
        clean_name = clean_text(name, "Media type name", max_len=120, required=True)
        clean_alias = clean_text(alias, "Alias", max_len=120) if alias else None
        if clean_alias == clean_name:
            clean_alias = None
        preview_path = clean_preview(preview)

        def updater(draft):
            for item in draft["media"]:
                if item["name"].casefold() == clean_name.casefold():
                    raise ValidationError("A media type with that name already exists.", 409)
            media_id = unique_slug(clean_name, {m["id"] for m in draft["media"]})
            draft["media"].append({
                "id": media_id,
                "name": clean_name,
                "alias": clean_alias,
                "preview": preview_path,
                "areaApproximate": bool(area_approximate),
            })
            return media_id

        inventory, media_id = self._mutate(updater)
        return inventory, next(m for m in inventory["media"] if m["id"] == media_id)

    def update_media(self, media_id, *, name=None, alias=None, alias_set=False, area_approximate=None, preview=None):
        def updater(draft):
            item = next((m for m in draft["media"] if m["id"] == media_id), None)
            if item is None:
                raise ValidationError("Media type not found.", 404)
            if name is not None:
                clean_name = clean_text(name, "Media type name", max_len=120, required=True)
                for other in draft["media"]:
                    if other["id"] != media_id and other["name"].casefold() == clean_name.casefold():
                        raise ValidationError("Another media type already has that name.", 409)
                item["name"] = clean_name
            if alias_set:
                clean_alias = clean_text(alias, "Alias", max_len=120) if alias else None
                item["alias"] = None if clean_alias == item["name"] else clean_alias
            if area_approximate is not None:
                item["areaApproximate"] = bool(area_approximate)
            if preview is not None:
                item["preview"] = clean_preview(preview)
            return media_id

        inventory, mid = self._mutate(updater)
        return inventory, next(m for m in inventory["media"] if m["id"] == mid)

    def delete_media(self, media_id, *, force=False):
        def updater(draft):
            idx = next((i for i, m in enumerate(draft["media"]) if m["id"] == media_id), None)
            if idx is None:
                raise ValidationError("Media type not found.", 404)
            in_use = sum(
                1
                for st in draft["states"]
                for loc in st.get("locations", [])
                for asset in loc.get("assets", [])
                if asset.get("mediaId") == media_id
            )
            if in_use and not force:
                raise ValidationError(
                    f"This media type is used in {in_use} inventory row(s). Remove those rows first or confirm force delete.",
                    409,
                )
            for st in draft["states"]:
                for loc in st.get("locations", []):
                    loc["assets"] = [a for a in loc.get("assets", []) if a.get("mediaId") != media_id]
            draft["media"].pop(idx)

        inventory, _ = self._mutate(updater)
        return inventory
