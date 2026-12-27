"""Build the railway explorer data from the 11 Dec inventory workbook.

Writes data/assets.json, data/assets.js, and assets/photos/manifest.json.
Copies the six outdoor-LED reference photos out of the Northgate / HCG deck.
"""

from __future__ import annotations

import json
import zipfile
from collections import defaultdict
from pathlib import Path

import openpyxl

ROOT = Path(__file__).resolve().parents[1]
XLSX = Path(
    r"c:\Users\accou\AppData\Local\Packages\5319275A.WhatsAppDesktop_cv1g1gvanyjgm"
    r"\LocalState\sessions\FCD7A4D7AA901CFE926A6D9079CB2A6616CEC8DD\transfers"
    r"\2026-50\Pearl x Lampads Railway Branding Assets Dt.11.12.26.xlsx"
)
PPTX = Path(
    r"c:\Users\accou\AppData\Local\Packages\5319275A.WhatsAppDesktop_cv1g1gvanyjgm"
    r"\LocalState\sessions\FCD7A4D7AA901CFE926A6D9079CB2A6616CEC8DD\transfers"
    r"\2026-50\Winpy_PPT_Northgate_HCG_Indore.pptx"
)

STATE_ORDER = [
    "Karnataka",
    "Goa",
    "Tamil Nadu",
    "Andhra Pradesh",
    "Maharashtra",
]

# On-screen name, Noble Tech alias (only when it is a clear one-to-one), approximate area.
MEDIA = [
    ("ddis", "DDIS", "DDIS", True),
    ("led-video-walls", "LED Video Walls", "Videowall", False),
    ("platform-tvs", "Platform TVs", "Platform Displays", True),
    ("backlit-flex-boards", "Backlit Flex Boards", "Backlit Flex Boards", False),
    ("premium-frontlit-boards", "Premium Frontlit Boards", None, False),
    ("ceiling-hanging-frontlit-boards", "Ceiling Hanging Frontlit Boards", None, False),
    ("large-hoardings", "Large Hoardings", "large Billboards", False),
    ("flag-poles", "Flag Poles", "Flag Poles", False),
    ("rub-frontlit-hoardings", "RUB Frontlit Hoardings", "RUB", False),
    ("arch-gates-gantry", "Arch Gates / Gantry", None, False),
]

LED_PHOTOS = [
    (
        "ppt/media/image1.jpg",
        "reference.jpg",
        "Supplied site / reference photograph",
        "Reference",
    ),
    (
        "ppt/media/image2.png",
        "northgate-daytime.png",
        "Daytime installation",
        "Northgate",
    ),
    (
        "ppt/media/image3.png",
        "northgate-proposed.png",
        "Proposed design",
        "Northgate",
    ),
    (
        "ppt/media/image4.png",
        "northgate-executed.png",
        "Executed in the same manner",
        "Northgate",
    ),
    (
        "ppt/media/image5.jpg",
        "hcg-pylon.jpg",
        "Outdoor LED pylon display",
        "HCG Indore",
    ),
    (
        "ppt/media/image6.jpg",
        "hcg-installation.jpg",
        "Outdoor LED display installation",
        "HCG Indore",
    ),
]

LED_MODEL = {
    "name": "Aaztec P2.5",
    "summary": "Portrait outdoor LED for an entrance or visitor-facing position.",
    "specs": [
        {"label": "Format", "value": "Portrait, about 5:11"},
        {"label": "Active face", "value": "1,600 × 3,520 mm (1.6 × 3.52 m)"},
        {"label": "Pitch", "value": "2.5 mm"},
        {"label": "Resolution", "value": "640 × 1408 pixels (901,120)"},
        {
            "label": "Control",
            "value": "NovaStar TB40, Android player, CMS with a 3-year provision",
        },
        {
            "label": "Warranty",
            "value": "3-year complete LED display warranty, as offered",
        },
    ],
    "note": "Station walls in the inventory use many other sizes. This is the supplied outdoor LED model, kept separate from those sizes.",
    "disclaimer": "These photographs are reference projects from the outdoor LED deck, not pictures of the listed stations.",
}


def slug(value: str) -> str:
    out = []
    prev_dash = False
    for ch in value.lower():
        if ch.isascii() and ch.isalnum():
            out.append(ch)
            prev_dash = False
        elif not prev_dash:
            out.append("-")
            prev_dash = True
    return "".join(out).strip("-")


def round_area(value: float) -> float:
    return round(float(value), 4)


def copy_photos() -> list[dict]:
    dest_dir = ROOT / "assets" / "photos" / "led-video-walls"
    dest_dir.mkdir(parents=True, exist_ok=True)
    photos = []
    with zipfile.ZipFile(PPTX) as deck:
        for source, filename, caption, project in LED_PHOTOS:
            target = dest_dir / filename
            target.write_bytes(deck.read(source))
            photos.append(
                {
                    "category": "LED Video Walls",
                    "src": f"assets/photos/led-video-walls/{filename}",
                    "caption": caption,
                    "project": project,
                }
            )
    manifest_path = ROOT / "assets" / "photos" / "manifest.json"
    manifest_path.write_text(
        json.dumps(photos, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return photos


def load_rows() -> list[dict]:
    wb = openpyxl.load_workbook(XLSX, data_only=True)
    ws = wb["Asset Details"]
    rows = []
    for raw in ws.iter_rows(min_row=2, values_only=True):
        if not any(raw):
            continue
        serial, location, state, category, size, quantity, area, remarks = list(raw[:8]) + [None] * (8 - len(raw[:8]))
        if not location or not state or not category:
            raise SystemExit(f"Incomplete row: {raw}")
        rows.append(
            {
                "serial": serial,
                "location": str(location).strip(),
                "state": str(state).strip(),
                "category": str(category).strip(),
                "size": str(size).strip() if size else "",
                "quantity": int(quantity or 0),
                "area": round_area(area or 0),
                "remarks": str(remarks).strip() if remarks else "",
            }
        )
    return rows


def build() -> dict:
    photos = copy_photos()
    rows = load_rows()
    by_name = {name: media_id for media_id, name, _alias, _approx in MEDIA}
    unknown = sorted({row["category"] for row in rows} - set(by_name))
    if unknown:
        raise SystemExit(f"Unknown media categories: {unknown}")

    states_seen = {row["state"] for row in rows}
    if states_seen != set(STATE_ORDER):
        raise SystemExit(f"Unexpected states: {states_seen}")

    grouped: dict[str, dict[str, list[dict]]] = defaultdict(lambda: defaultdict(list))
    for row in rows:
        grouped[row["state"]][row["location"]].append(row)

    media_index = {media_id: i for i, (media_id, *_rest) in enumerate(MEDIA)}
    national_faces = defaultdict(int)
    national_area = defaultdict(float)
    national_locations = defaultdict(set)
    national_states = defaultdict(set)

    states = []
    for state_name in STATE_ORDER:
        locations = []
        used_ids: set[str] = set()
        state_media_faces = defaultdict(int)
        state_media_area = defaultdict(float)
        state_media_locations = defaultdict(int)

        for location_name in sorted(grouped[state_name], key=lambda n: n.casefold()):
            location_id = slug(location_name)
            base = location_id
            n = 2
            while location_id in used_ids:
                location_id = f"{base}-{n}"
                n += 1
            used_ids.add(location_id)

            assets = []
            present = set()
            for row in grouped[state_name][location_name]:
                media_id = by_name[row["category"]]
                assets.append(
                    {
                        "mediaId": media_id,
                        "size": row["size"],
                        "quantity": row["quantity"],
                        "area": row["area"],
                        "remarks": row["remarks"],
                    }
                )
                present.add(media_id)
                national_faces[media_id] += row["quantity"]
                national_area[media_id] += row["area"]
                state_media_faces[media_id] += row["quantity"]
                state_media_area[media_id] += row["area"]
            for media_id in present:
                national_locations[media_id].add((state_name, location_name))
                national_states[media_id].add(state_name)
                state_media_locations[media_id] += 1

            assets.sort(key=lambda asset: media_index[asset["mediaId"]])
            faces = sum(asset["quantity"] for asset in assets)
            locations.append(
                {
                    "id": location_id,
                    "name": location_name,
                    "faces": faces,
                    "formats": len(present),
                    "area": round_area(sum(asset["area"] for asset in assets)),
                    "assets": assets,
                }
            )

        media_rollups = []
        for media_id, _name, _alias, _approx in MEDIA:
            if state_media_faces[media_id] <= 0 and state_media_locations[media_id] == 0:
                continue
            media_rollups.append(
                {
                    "id": media_id,
                    "faces": state_media_faces[media_id],
                    "area": round_area(state_media_area[media_id]),
                    "locations": state_media_locations[media_id],
                }
            )

        states.append(
            {
                "id": slug(state_name),
                "name": state_name,
                "locationsCount": len(locations),
                "faces": sum(location["faces"] for location in locations),
                "area": round_area(sum(location["area"] for location in locations)),
                "media": media_rollups,
                "locations": locations,
            }
        )

    catalog = []
    for media_id, name, alias, approximate in MEDIA:
        entry = {
            "id": media_id,
            "name": name,
            "alias": alias if alias and alias != name else None,
            "preview": f"assets/previews/{media_id}.svg",
            "areaApproximate": approximate,
            "recorded": national_faces[media_id] > 0,
            "faces": national_faces[media_id],
            "area": round_area(national_area[media_id]),
            "locations": len(national_locations[media_id]),
            "states": len(national_states[media_id]),
        }
        if media_id == "led-video-walls":
            entry["cardImage"] = "assets/photos/led-video-walls/northgate-executed.png"
            entry["model"] = LED_MODEL
        catalog.append(entry)

    payload = {
        "title": "Pearl × Lampads",
        "eyebrow": "Railway branding",
        "summary": "South India station branding. Choose a state, then a format or a station.",
        "notes": [
            "Figures from the 11 December 2026 inventory.",
            "Flag poles are not yet recorded.",
            "Platform and DDIS areas are approximate.",
        ],
        "totals": {
            "states": len(states),
            "locations": sum(state["locationsCount"] for state in states),
            "faces": sum(state["faces"] for state in states),
            "area": round_area(sum(state["area"] for state in states)),
        },
        "media": catalog,
        "photos": photos,
        "states": states,
    }

    expected_faces = 1418
    if payload["totals"]["faces"] != expected_faces:
        raise SystemExit(f"Face total {payload['totals']['faces']} != {expected_faces}")
    if payload["totals"]["locations"] != 108:
        raise SystemExit(f"Location total {payload['totals']['locations']} != 108")

    data_dir = ROOT / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    (data_dir / "assets.json").write_text(text, encoding="utf-8")
    js = "window.INVENTORY = " + text.replace("<", "\\u003c") + ";\n"
    (data_dir / "assets.js").write_text(js, encoding="utf-8")
    return payload


if __name__ == "__main__":
    built = build()
    print(
        f"{built['totals']['states']} states, "
        f"{built['totals']['locations']} locations, "
        f"{built['totals']['faces']} faces, "
        f"{built['totals']['area']} sq ft"
    )
    for state in built["states"]:
        print(f"  {state['name']}: {state['locationsCount']} locations, {state['faces']} faces")
