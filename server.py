"""Serve the public inventory, admin console, catalogue exports, and private S3 photos."""

import argparse
import hashlib
import hmac
import logging
import os
import threading
import time
import uuid
from collections import OrderedDict, deque
from io import BytesIO
from pathlib import Path, PurePosixPath

from flask import Flask, Response, jsonify, make_response, request, send_file, send_from_directory
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from PIL import Image, ImageOps
from waitress import serve

from catalogue_export import build_pdf_catalogue, build_xlsx_catalogue, catalogue_title_and_filename
from inventory_storage import InventoryStore, ValidationError, resolve_catalogue_selection
from photo_storage import ID_RE, S3_ERRORS, SCOPE_RE, PhotoStore, StorageError

ROOT = Path(__file__).resolve().parent
SEED_INVENTORY = ROOT / "data" / "assets.json"
PORT = 8765
MAX_EDGE = 1600
MAX_PIXELS = 32_000_000
MAX_UPLOAD = 40 * 1024 * 1024
MAX_FILE = 12 * 1024 * 1024
MAX_FILES = 12
SESSION_COOKIE = "pearl_admin"
SESSION_MAX_AGE = 12 * 60 * 60
HTTP_OPTIONS = {
    "host": "127.0.0.1",
    "port": PORT,
    "threads": 4,
    "max_request_body_size": MAX_UPLOAD,
    # Nginx overwrites X-Forwarded-For and X-Forwarded-Proto from the real connection.
    "trusted_proxy": "127.0.0.1",
    "trusted_proxy_headers": {"x-forwarded-for", "x-forwarded-proto"},
}
PUBLIC_FILES = {
    "index.html", "app.js", "styles.css",
    "admin.html", "admin.js", "admin.css",
    "data/assets.js", "data/assets.json",
    "pearl-logo.png", "pearl-logo-light.png", "station-bg.jpg", "train-sprite.jpg", "train-sprite.png",
}
ASSET_SUFFIXES = {".avif", ".gif", ".jpeg", ".jpg", ".json", ".png", ".svg", ".webp"}
LOG = logging.getLogger(__name__)


def public_row(row):
    return {
        "id": row["id"],
        "scope": row["scope"],
        "name": row["name"],
        "addedAt": row["addedAt"],
        "src": f"/api/photos/file/{row['id']}",
    }


def clean_name(name):
    base = str(name or "photo.jpg").replace("\\", "/").rsplit("/", 1)[-1].strip() or "photo.jpg"
    return base[:120]


def to_jpeg(raw):
    with Image.open(BytesIO(raw)) as image:
        if image.width * image.height > MAX_PIXELS:
            raise ValueError("Too many pixels")
        image = ImageOps.exif_transpose(image)
        transparent = "A" in image.getbands() or "transparency" in image.info
        image = image.convert("RGBA" if transparent else "RGB")
        image.thumbnail((MAX_EDGE, MAX_EDGE))
        if transparent:
            canvas = Image.new("RGB", image.size, (255, 255, 255))
            canvas.paste(image, mask=image.getchannel("A"))
            image = canvas
        out = BytesIO()
        image.save(out, format="JPEG", quality=82, optimize=True)
        return out.getvalue()


def create_app(store, password=None, inventory_store=None):
    if password is None:
        password = os.environ.get("PHOTO_UPLOAD_PASSWORD", "")
    if not password.strip():
        raise ValueError("Set PHOTO_UPLOAD_PASSWORD before starting the website")
    expected_password = password.strip().encode("utf-8")
    pw_fingerprint = hashlib.sha256(expected_password).hexdigest()[:16]
    signing_secret = hashlib.sha256(
        expected_password + b":" + os.environ.get("ADMIN_SESSION_SECRET", "pearl-railway-admin").encode("utf-8")
    ).hexdigest()
    serializer = URLSafeTimedSerializer(signing_secret, salt="pearl-admin-session")

    if inventory_store is None and store is not None:
        inventory_store = InventoryStore(store.client, store.bucket, SEED_INVENTORY)

    app = Flask(__name__, static_folder=None)
    app.config.update(MAX_CONTENT_LENGTH=MAX_UPLOAD, MAX_FORM_PARTS=32)
    failures = OrderedDict()
    auth_lock = threading.Lock()

    def error(message, status):
        return jsonify(error=message), status

    def is_https():
        return request.is_secure or request.headers.get("X-Forwarded-Proto", "").lower() == "https"

    def has_admin_session():
        token = request.cookies.get(SESSION_COOKIE)
        if not token:
            return False
        try:
            data = serializer.loads(token, max_age=SESSION_MAX_AGE)
        except (BadSignature, SignatureExpired):
            return False
        return isinstance(data, dict) and hmac.compare_digest(str(data.get("fp", "")), pw_fingerprint)

    def authorize(given):
        ip = request.remote_addr
        now = time.monotonic()
        with auth_lock:
            recent = failures.get(ip, deque())
            while recent and recent[0] <= now - 600:
                recent.popleft()
            if len(recent) >= 30:
                return error("Too many tries. Wait a few minutes.", 429)
            if isinstance(given, str) and hmac.compare_digest(
                given.strip().encode("utf-8", errors="surrogatepass"), expected_password
            ):
                return None
            recent.append(now)
            failures[ip] = recent
            failures.move_to_end(ip)
            if len(failures) > 4096:
                failures.popitem(last=False)
        return error("Incorrect password.", 401)

    def require_admin():
        if not has_admin_session():
            return error("Admin sign-in required.", 401)
        return None

    def password_payload():
        request.max_content_length = 4096
        return request.get_json(silent=True)

    def json_body(limit=256 * 1024):
        request.max_content_length = limit
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            raise ValidationError("Request body must be a JSON object.")
        return payload

    def storage_error(exc):
        app.logger.error("Storage request failed: %s", exc)
        return error("The storage service is temporarily unavailable. Try again shortly.", 503)

    for exc in (*S3_ERRORS, StorageError):
        app.register_error_handler(exc, storage_error)

    @app.errorhandler(ValidationError)
    def validation_error(exc):
        return error(str(exc), exc.status)

    @app.errorhandler(413)
    def too_large(_exc):
        return error("That request is too large.", 413)

    @app.after_request
    def response_headers(response):
        if request.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    # --- Public Inventory & Auth ---

    @app.get("/api/inventory")
    def get_inventory():
        if inventory_store is None:
            return error("Inventory store is not configured.", 503)
        return jsonify(inventory_store.get_inventory())

    @app.post("/api/auth")
    def check_password():
        payload = password_payload()
        if not isinstance(payload, dict):
            return error("The password could not be read.", 400)
        return authorize(payload.get("password")) or jsonify(ok=True)

    # --- Admin Session ---

    @app.get("/api/admin/session")
    def admin_session():
        return jsonify(authenticated=has_admin_session())

    @app.post("/api/admin/login")
    def admin_login():
        payload = password_payload()
        if not isinstance(payload, dict):
            return error("The password could not be read.", 400)
        denied = authorize(payload.get("password"))
        if denied:
            return denied
        token = serializer.dumps({"fp": pw_fingerprint})
        resp = make_response(jsonify(ok=True))
        resp.set_cookie(
            SESSION_COOKIE,
            token,
            max_age=SESSION_MAX_AGE,
            httponly=True,
            samesite="Lax",
            secure=is_https(),
            path="/",
        )
        return resp

    @app.post("/api/admin/logout")
    def admin_logout():
        resp = make_response(jsonify(ok=True))
        resp.delete_cookie(SESSION_COOKIE, path="/")
        return resp

    @app.get("/api/admin/previews")
    def admin_previews():
        denied = require_admin()
        if denied:
            return denied
        previews_dir = ROOT / "assets" / "previews"
        files = sorted(
            f"assets/previews/{p.name}"
            for p in previews_dir.glob("*.svg")
            if p.is_file()
        )
        return jsonify(previews=files)

    # --- Admin Inventory CRUD ---

    @app.post("/api/admin/states")
    def admin_add_state():
        denied = require_admin()
        if denied:
            return denied
        payload = json_body()
        inventory, state = inventory_store.add_state(payload.get("name"))
        return jsonify(state=state, inventory=inventory), 201

    @app.put("/api/admin/states/<state_id>")
    def admin_update_state(state_id):
        denied = require_admin()
        if denied:
            return denied
        payload = json_body()
        inventory, state = inventory_store.update_state(
            state_id,
            name=payload.get("name") if "name" in payload else None,
            move=payload.get("move"),
        )
        return jsonify(state=state, inventory=inventory)

    @app.delete("/api/admin/states/<state_id>")
    def admin_delete_state(state_id):
        denied = require_admin()
        if denied:
            return denied
        force = request.args.get("force") in ("1", "true", "yes")
        inventory = inventory_store.delete_state(state_id, force=force)
        return jsonify(ok=True, inventory=inventory)

    @app.post("/api/admin/states/<state_id>/locations")
    def admin_add_location(state_id):
        denied = require_admin()
        if denied:
            return denied
        payload = json_body()
        inventory, location = inventory_store.add_location(
            state_id, payload.get("name"), payload.get("assets")
        )
        return jsonify(location=location, inventory=inventory), 201

    @app.put("/api/admin/states/<state_id>/locations/<location_id>")
    def admin_update_location(state_id, location_id):
        denied = require_admin()
        if denied:
            return denied
        payload = json_body()
        inventory, location = inventory_store.update_location(
            state_id,
            location_id,
            name=payload.get("name") if "name" in payload else None,
            assets=payload.get("assets") if "assets" in payload else None,
        )
        return jsonify(location=location, inventory=inventory)

    @app.delete("/api/admin/states/<state_id>/locations/<location_id>")
    def admin_delete_location(state_id, location_id):
        denied = require_admin()
        if denied:
            return denied
        inventory = inventory_store.delete_location(state_id, location_id)
        return jsonify(ok=True, inventory=inventory)

    @app.post("/api/admin/media")
    def admin_add_media():
        denied = require_admin()
        if denied:
            return denied
        payload = json_body()
        inventory, media = inventory_store.add_media(
            payload.get("name"),
            alias=payload.get("alias"),
            area_approximate=payload.get("areaApproximate", False),
            preview=payload.get("preview"),
        )
        return jsonify(media=media, inventory=inventory), 201

    @app.put("/api/admin/media/<media_id>")
    def admin_update_media(media_id):
        denied = require_admin()
        if denied:
            return denied
        payload = json_body()
        inventory, media = inventory_store.update_media(
            media_id,
            name=payload.get("name") if "name" in payload else None,
            alias=payload.get("alias"),
            alias_set="alias" in payload,
            area_approximate=payload.get("areaApproximate") if "areaApproximate" in payload else None,
            preview=payload.get("preview") if "preview" in payload else None,
        )
        return jsonify(media=media, inventory=inventory)

    @app.delete("/api/admin/media/<media_id>")
    def admin_delete_media(media_id):
        denied = require_admin()
        if denied:
            return denied
        force = request.args.get("force") in ("1", "true", "yes")
        inventory = inventory_store.delete_media(media_id, force=force)
        return jsonify(ok=True, inventory=inventory)

    # --- S3 Photos API (supports public password gate AND admin session) ---

    @app.get("/api/photos")
    def list_photos():
        return jsonify(photos=[public_row(row) for row in store.list_photos()])

    @app.post("/api/photos")
    def upload_photos():
        if not has_admin_session():
            denied = authorize(request.form.get("password"))
            if denied:
                return denied
        scope = request.form.get("scope", "")
        if not SCOPE_RE.fullmatch(scope):
            return error("That station or format is not valid.", 400)
        source_id = request.form.get("sourceId", "")
        source_id = source_id if ID_RE.fullmatch(source_id) else ""
        items = [item for item in request.files.getlist("file") if item.filename][:MAX_FILES]
        if not items and not source_id:
            return error("Choose a picture.", 400)
        prepared = []
        for item in items:
            raw = item.stream.read(MAX_FILE + 1)
            if len(raw) > MAX_FILE:
                continue
            try:
                jpeg = to_jpeg(raw)
            except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
                continue
            photo_id = uuid.uuid4().hex
            prepared.append(({
                "id": photo_id,
                "scope": scope,
                "name": clean_name(item.filename),
                "addedAt": int(time.time() * 1000),
                "file": f"{photo_id}.jpg",
            }, jpeg))
        saved = store.add_photos(prepared, source_id)
        if not saved:
            return error("That picture could not be saved. Use a JPG or PNG.", 400)
        return jsonify(photos=[public_row(row) for row in saved])

    @app.patch("/api/admin/photos/<photo_id>")
    def admin_update_photo(photo_id):
        denied = require_admin()
        if denied:
            return denied
        if not ID_RE.fullmatch(photo_id):
            return error("Photo not found.", 404)
        payload = json_body()
        try:
            updated = store.update_photo(
                photo_id,
                scope=payload.get("scope") if "scope" in payload else None,
                name=payload.get("name") if "name" in payload else None,
            )
        except ValueError as exc:
            return error(str(exc), 400)
        if updated is None:
            return error("Photo not found.", 404)
        return jsonify(photo=public_row(updated))

    @app.delete("/api/photos/<photo_id>")
    def delete_photo(photo_id):
        if not ID_RE.fullmatch(photo_id):
            return error("Photo not found.", 404)
        if not has_admin_session():
            payload = password_payload()
            if not isinstance(payload, dict):
                return error("The password could not be read.", 400)
            denied = authorize(payload.get("password"))
            if denied:
                return denied
        if not store.delete_photo(photo_id):
            return error("That photo is already gone.", 404)
        return jsonify(ok=True)

    @app.get("/api/photos/file/<photo_id>")
    def get_photo(photo_id):
        raw = store.get_photo(photo_id) if ID_RE.fullmatch(photo_id) else None
        if raw is None:
            return error("Photo not found.", 404)
        return send_file(BytesIO(raw), mimetype="image/jpeg", conditional=False)

    # --- Catalogue Downloads (PDF & Excel) ---

    def _parse_catalogue_selection():
        if inventory_store is None:
            raise StorageError("Inventory store is not configured.")
        inventory = inventory_store.get_inventory()
        if request.method == "POST":
            payload = json_body(64 * 1024)
            cities = payload.get("cities") or []
            states = payload.get("states") or []
            include_all = bool(payload.get("all", False))
        else:
            cities = request.args.getlist("city")
            states = request.args.getlist("state")
            include_all = request.args.get("all") in ("1", "true", "yes")
        selected = resolve_catalogue_selection(
            inventory, cities=cities, states=states, include_all=include_all
        )
        if not selected:
            raise ValidationError("Select at least one valid city or state to generate a catalogue.")
        return inventory, selected

    @app.route("/api/catalogue/pdf", methods=["GET", "POST"])
    def download_catalogue_pdf():
        inventory, selected = _parse_catalogue_selection()
        pdf_bytes = build_pdf_catalogue(inventory, selected, store, ROOT)
        _, filename = catalogue_title_and_filename(selected, "pdf")
        return Response(
            pdf_bytes,
            mimetype="application/pdf",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @app.route("/api/catalogue/xlsx", methods=["GET", "POST"])
    def download_catalogue_xlsx():
        inventory, selected = _parse_catalogue_selection()
        xlsx_bytes = build_xlsx_catalogue(inventory, selected, store)
        _, filename = catalogue_title_and_filename(selected, "xlsx")
        return Response(
            xlsx_bytes,
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    # --- Pages & Static Assets ---

    @app.get("/admin")
    @app.get("/admin/")
    def admin_page():
        return send_from_directory(ROOT, "admin.html")

    @app.get("/", defaults={"filename": "index.html"})
    @app.get("/<path:filename>")
    def public_file(filename):
        parts = filename.split("/")
        public_asset = (
            parts[0] == "assets"
            and all(part and not part.startswith(".") and "\\" not in part for part in parts)
            and PurePosixPath(filename).suffix.lower() in ASSET_SUFFIXES
        )
        if filename not in PUBLIC_FILES and not public_asset:
            return error("Not found.", 404)
        return send_from_directory(ROOT, filename)

    return app


def recover_in_background(store):
    while True:
        time.sleep(60)
        try:
            store.recover_pending()
        except (*S3_ERRORS, StorageError) as exc:
            LOG.error("Photo recovery will retry: %s", exc)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command")
    migrate = commands.add_parser("migrate-photos", help="Import a legacy photo-store into an unused S3 index")
    migrate.add_argument("directory", type=Path)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    try:
        store = PhotoStore.from_env()
        if args.command == "migrate-photos":
            print(f"Migrated {store.migrate(args.directory)} photo(s) to {store.bucket}")
            return
        inventory_store = InventoryStore(store.client, store.bucket, SEED_INVENTORY)
        app = create_app(store, inventory_store=inventory_store)
        store.recover_pending()
        inventory_store.get_inventory()
    except (*S3_ERRORS, StorageError, OSError, ValueError) as exc:
        parser.exit(1, f"{exc}\n")

    threading.Thread(target=recover_in_background, args=(store,), daemon=True).start()
    serve(app, **HTTP_OPTIONS)


if __name__ == "__main__":
    main()
