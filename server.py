"""Serve the public inventory, staff console, catalogue exports, and private S3 photos."""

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
from urllib.parse import urlsplit

from flask import Flask, Response, g, jsonify, make_response, request, send_file, send_from_directory
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from PIL import Image, ImageOps
from waitress import serve

from access_control import MAX_VIDEO_MB, AccessStore, pending_key, is_admin, public_account, verify_password
from catalogue_export import build_pdf_catalogue, build_xlsx_catalogue, catalogue_title_and_filename
from inventory_storage import InventoryStore, ValidationError, resolve_catalogue_selection
from photo_storage import ID_RE, S3_ERRORS, SCOPE_RE, VIDEO_TYPES, PhotoStore, StorageError, is_video, object_key

ROOT = Path(__file__).resolve().parent
SEED_INVENTORY = ROOT / "data" / "assets.json"
PORT = 8765
MAX_EDGE = 1600
MAX_PIXELS = 32_000_000
MAX_UPLOAD = 40 * 1024 * 1024
MB = 1024 * 1024
VIDEO_CHUNK = 4 * MB
MAX_FILE = 12 * 1024 * 1024
MAX_FILES = 12
SESSION_COOKIE = "pearl_admin"
SESSION_MAX_AGE = 12 * 60 * 60
DOWNLOAD_COOKIE = "pearl_download"
DOWNLOAD_MAX_AGE = 4 * 60 * 60
HTTP_OPTIONS = {
    "host": "127.0.0.1",
    "port": PORT,
    "threads": 4,
    "max_request_body_size": (MAX_VIDEO_MB + 1) * MB,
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
    extra = {"kind": "video", "size": row.get("size")} if is_video(row) else {}
    return {
        **extra,
        "id": row["id"],
        "scope": row["scope"],
        "name": row["name"],
        "addedAt": row["addedAt"],
        "src": f"/api/photos/file/{row['id']}",
    }


def clean_name(name):
    base = str(name or "photo.jpg").replace("\\", "/").rsplit("/", 1)[-1].strip() or "photo.jpg"
    return base[:120]


def video_ext(head):
    """Identify a browser-playable video container from its first bytes."""
    if head[:4] == b"\x1a\x45\xdf\xa3":
        return "webm" if b"webm" in head[:64] else None
    if head[4:8] == b"ftyp":
        brand = head[8:12]
        if brand in (b"heic", b"heix", b"mif1", b"msf1", b"avif", b"avis", b"M4A ", b"M4B "):
            return None
        return "mov" if brand == b"qt  " else "mp4"
    return None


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
    signing_secret = hashlib.sha256(
        expected_password + b":" + os.environ.get("ADMIN_SESSION_SECRET", "pearl-railway-admin").encode("utf-8")
    ).hexdigest()
    serializer = URLSafeTimedSerializer(signing_secret, salt="pearl-account-session")
    download_serializer = URLSafeTimedSerializer(signing_secret, salt="pearl-download-access")

    if inventory_store is None and store is not None:
        inventory_store = InventoryStore(store.client, store.bucket, SEED_INVENTORY)
    access = AccessStore(store, password, os.environ.get("SUPERADMIN_USERNAME", "superadmin"))

    app = Flask(__name__, static_folder=None)
    app.config.update(MAX_CONTENT_LENGTH=MAX_UPLOAD, MAX_FORM_PARTS=32)
    failures = OrderedDict()
    auth_lock = threading.Lock()

    def error(message, status):
        return jsonify(error=message), status

    def is_https():
        return request.is_secure or request.headers.get("X-Forwarded-Proto", "").lower() == "https"

    def read_cookie(name, signer, max_age):
        token = request.cookies.get(name)
        if not token:
            return None
        try:
            data = signer.loads(token, max_age=max_age)
        except (BadSignature, SignatureExpired):
            return None
        return data if isinstance(data, dict) else None

    def set_cookie(resp, name, value, max_age):
        resp.set_cookie(name, value, max_age=max_age, httponly=True, samesite="Lax", secure=is_https(), path="/")
        return resp

    def current_account():
        if "account" not in g:
            g.account = None
            data = read_cookie(SESSION_COOKIE, serializer, SESSION_MAX_AGE)
            if data:
                account = access.get_account(data.get("id"))
                if account and account["active"] and account["sessionVersion"] == data.get("v"):
                    g.account = account
        return g.account

    def session_response(account):
        token = serializer.dumps({"id": account["id"], "v": account["sessionVersion"]})
        resp = make_response(jsonify(ok=True, account=public_account(account)))
        return set_cookie(resp, SESSION_COOKIE, token, SESSION_MAX_AGE)

    def guarded_check(check, message):
        ip = request.remote_addr
        now = time.monotonic()
        with auth_lock:
            recent = failures.get(ip, deque())
            while recent and recent[0] <= now - 600:
                recent.popleft()
            if len(recent) >= 30:
                return None, error("Too many tries. Wait a few minutes.", 429)
        result = check()
        if result:
            return result, None
        with auth_lock:
            failures.setdefault(ip, deque()).append(now)
            failures.move_to_end(ip)
            if len(failures) > 4096:
                failures.popitem(last=False)
        return None, error(message, 401)

    def require_account():
        if not current_account():
            return error("Sign-in required.", 401)
        return None

    def require_admin():
        account = current_account()
        if not account:
            return error("Admin sign-in required.", 401)
        if not is_admin(account):
            return error("Only admins can do this.", 403)
        return None

    @app.before_request
    def same_origin_only():
        origin = request.headers.get("Origin")
        if request.method not in ("GET", "HEAD", "OPTIONS") and origin:
            if urlsplit(origin).netloc != request.host:
                return error("Cross-site request blocked.", 403)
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

    # --- Accounts & Sessions ---

    @app.get("/api/admin/session")
    def admin_session():
        account = current_account()
        return jsonify(authenticated=bool(account), account=public_account(account) if account else None)

    @app.post("/api/admin/login")
    def admin_login():
        payload = password_payload()
        if not isinstance(payload, dict):
            return error("The password could not be read.", 400)
        account, denied = guarded_check(
            lambda: access.authenticate(payload.get("username"), payload.get("password")),
            "Incorrect username or password.",
        )
        return denied or session_response(account)

    @app.post("/api/admin/logout")
    def admin_logout():
        resp = make_response(jsonify(ok=True))
        resp.delete_cookie(SESSION_COOKIE, path="/")
        return resp

    @app.post("/api/account/password")
    def change_password():
        denied = require_account()
        if denied:
            return denied
        payload = json_body(4096)
        account = access.change_own_password(
            current_account(), payload.get("currentPassword"), payload.get("newPassword")
        )
        return session_response(account)

    @app.get("/api/admin/accounts")
    def list_accounts():
        denied = require_admin()
        if denied:
            return denied
        return jsonify(accounts=[public_account(a) for a in access.list_accounts(current_account())])

    @app.post("/api/admin/accounts")
    def create_account():
        denied = require_admin()
        if denied:
            return denied
        account = access.create_account(current_account(), json_body(), inventory_store.get_inventory())
        return jsonify(account=public_account(account)), 201

    @app.patch("/api/admin/accounts/<account_id>")
    def update_account(account_id):
        denied = require_admin()
        if denied:
            return denied
        account = access.update_account(current_account(), account_id, json_body(), inventory_store.get_inventory())
        return jsonify(account=public_account(account))

    @app.delete("/api/admin/accounts/<account_id>")
    def delete_account(account_id):
        denied = require_admin()
        if denied:
            return denied
        access.delete_account(current_account(), account_id)
        return jsonify(ok=True)

    # --- Photo Approval Requests ---

    def request_row(req, live_ids):
        src = None
        if req["action"] == "add" and req["status"] == "pending":
            src = f"/api/requests/{req['id']}/image"
        elif req["photoId"] in live_ids:
            src = f"/api/photos/file/{req['photoId']}"
        return {**req, "src": src}

    def pending_response(rows):
        live_ids = {p["id"] for p in store.list_photos()}
        return jsonify(pending=True, photos=[], requests=[request_row(r, live_ids) for r in rows]), 202

    @app.get("/api/requests")
    def list_requests():
        denied = require_account()
        if denied:
            return denied
        account = current_account()
        rows = access.list_requests(account)
        live_ids = {p["id"] for p in store.list_photos()}
        return jsonify(
            account=public_account(account),
            pendingCount=sum(r["status"] == "pending" for r in rows),
            requests=[request_row(r, live_ids) for r in rows],
        )

    @app.get("/api/requests/<request_id>/image")
    def request_image(request_id):
        denied = require_account()
        if denied:
            return denied
        account = current_account()
        req = access.get_request(request_id)
        raw = None
        if req and req["action"] == "add" and req["status"] == "pending" and (
            is_admin(account) or req["userId"] == account["id"]
        ):
            if is_video(req):
                return stream_video(pending_key(req), req["size"], req["ext"])
            raw = access.pending_image(req)
        if raw is None:
            return error("Photo not found.", 404)
        return send_file(BytesIO(raw), mimetype="image/jpeg", conditional=False)

    @app.post("/api/admin/requests/<request_id>/<decision>")
    def decide_request(request_id, decision):
        denied = require_admin()
        if denied:
            return denied
        status = {"approve": "approved", "reject": "rejected"}.get(decision)
        if not status:
            return error("Not found.", 404)
        payload = json_body(4096)
        req = access.decide(current_account(), request_id, status, inventory_store.get_inventory(), payload.get("note"))
        return jsonify(request=req)

    @app.post("/api/requests/<request_id>/cancel")
    def cancel_request(request_id):
        denied = require_account()
        if denied:
            return denied
        return jsonify(request=access.decide(current_account(), request_id, "cancelled", None))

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

    # --- S3 Photos API (admins apply directly; users submit for approval) ---

    @app.get("/api/photos")
    def list_photos():
        return jsonify(photos=[public_row(row) for row in store.list_photos()])

    @app.post("/api/photos")
    def upload_photos():
        denied = require_account()
        if denied:
            return denied
        account = current_account()
        scope = request.form.get("scope", "")
        if not SCOPE_RE.fullmatch(scope):
            return error("That station or format is not valid.", 400)
        source_id = request.form.get("sourceId", "")
        source_id = source_id if ID_RE.fullmatch(source_id) else ""
        if not is_admin(account):
            source_id = ""
            access.check_upload_scope(account, scope, inventory_store.get_inventory())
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
        if not is_admin(account):
            if not prepared:
                return error("That picture could not be saved. Use a JPG or PNG.", 400)
            return pending_response(access.submit_uploads(account, prepared, inventory_store.get_inventory()))
        saved = store.add_photos(prepared, source_id)
        if not saved:
            return error("That picture could not be saved. Use a JPG or PNG.", 400)
        return jsonify(photos=[public_row(row) for row in saved])

    @app.get("/api/video-limit")
    def get_video_limit():
        denied = require_account()
        if denied:
            return denied
        return jsonify(limitMb=access.video_limit_mb(), maxMb=MAX_VIDEO_MB)

    @app.put("/api/admin/video-limit")
    def set_video_limit():
        denied = require_admin()
        if denied:
            return denied
        limit = access.set_video_limit_mb(json_body(4096).get("limitMb"))
        return jsonify(limitMb=limit, maxMb=MAX_VIDEO_MB)

    @app.post("/api/videos")
    def upload_video():
        denied = require_account()
        if denied:
            return denied
        account = current_account()
        limit_mb = access.video_limit_mb()
        too_big = f"Videos must be {limit_mb} MB or smaller."
        request.max_content_length = (limit_mb + 1) * MB
        if (request.content_length or 0) > request.max_content_length:
            return error(too_big, 413)
        scope = request.form.get("scope", "")
        if not SCOPE_RE.fullmatch(scope):
            return error("That station or format is not valid.", 400)
        if not is_admin(account):
            access.check_upload_scope(account, scope, inventory_store.get_inventory())
        item = request.files.get("file")
        if not item or not item.filename:
            return error("Choose a video.", 400)
        stream = item.stream
        size = stream.seek(0, os.SEEK_END)
        stream.seek(0)
        if size > limit_mb * MB:
            return error(too_big, 413)
        ext = video_ext(stream.read(64))
        if not ext:
            return error("That video could not be saved. Use an MP4, MOV, or WebM file.", 400)
        video_id = uuid.uuid4().hex
        prepared = [({
            "id": video_id, "scope": scope, "name": clean_name(item.filename),
            "addedAt": int(time.time() * 1000), "file": f"{video_id}.{ext}", "kind": "video", "size": size,
        }, stream)]
        if not is_admin(account):
            return pending_response(access.submit_uploads(account, prepared, inventory_store.get_inventory()))
        return jsonify(photos=[public_row(row) for row in store.add_photos(prepared, "")])

    def stream_video(key, size, ext):
        """Serve a video with byte ranges so browsers can seek."""
        # Chrome plays H.264 QuickTime files more reliably when labelled as MP4.
        mimetype = VIDEO_TYPES["mp4" if ext == "mov" else ext]
        headers = {"Accept-Ranges": "bytes"}
        status, byte_range = 200, None
        wanted = request.range
        if wanted and wanted.units == "bytes" and len(wanted.ranges) == 1:
            span = wanted.range_for_length(size)
            if span is None:
                return Response(status=416, headers={"Content-Range": f"bytes */{size}"})
            start, stop = span
            stop = min(stop, start + VIDEO_CHUNK)
            byte_range = f"bytes={start}-{stop - 1}"
            headers["Content-Range"] = f"bytes {start}-{stop - 1}/{size}"
            status = 206
        obj = store.open_range(key, byte_range)
        if obj is None:
            return error("Video not found.", 404)
        body = obj["Body"]
        headers["Content-Length"] = str(obj["ContentLength"])
        if request.method == "HEAD":
            body.close()
            return Response(status=status, mimetype=mimetype, headers=headers)

        def chunks():
            try:
                yield from body.iter_chunks(256 * 1024)
            finally:
                body.close()

        resp = Response(chunks(), status=status, mimetype=mimetype, headers=headers)
        resp.call_on_close(body.close)
        return resp

    @app.patch("/api/admin/photos/<photo_id>")
    def admin_update_photo(photo_id):
        denied = require_account()
        if denied:
            return denied
        if not ID_RE.fullmatch(photo_id):
            return error("Photo not found.", 404)
        payload = json_body()
        if not is_admin(current_account()):
            return pending_response([access.submit_change(
                current_account(), "edit", photo_id, inventory_store.get_inventory(),
                scope=payload.get("scope"), name=payload.get("name"),
            )])
        if "scope" in payload and not isinstance(payload["scope"], str):
            return error("Invalid photo scope.", 400)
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
        denied = require_account()
        if denied:
            return denied
        if not is_admin(current_account()):
            return pending_response([access.submit_change(
                current_account(), "delete", photo_id, inventory_store.get_inventory()
            )])
        if not store.delete_photo(photo_id):
            return error("That photo is already gone.", 404)
        return jsonify(ok=True)

    @app.get("/api/photos/file/<photo_id>")
    def get_photo(photo_id):
        row = store.find_photo(photo_id) if ID_RE.fullmatch(photo_id) else None
        if row and is_video(row):
            return stream_video(object_key(row), row["size"], row["file"].rsplit(".", 1)[-1])
        raw = store.get_photo(photo_id) if row else None
        if raw is None:
            return error("Photo not found.", 404)
        return send_file(BytesIO(raw), mimetype="image/jpeg", conditional=False)

    # --- Catalogue Downloads (PDF & Excel) ---

    def download_unlocked():
        if is_admin(current_account()):
            return True
        data = read_cookie(DOWNLOAD_COOKIE, download_serializer, DOWNLOAD_MAX_AGE)
        settings = access.download_settings() if data else None
        return bool(settings) and data.get("v") == settings["version"]

    def download_status():
        settings = access.download_settings() or {}
        return jsonify(configured=bool(settings), updatedBy=settings.get("updatedBy"),
                       updatedAt=settings.get("updatedAt"))

    @app.get("/api/catalogue/access")
    def catalogue_access():
        return jsonify(unlocked=download_unlocked(), configured=bool(access.download_settings()))

    @app.post("/api/catalogue/unlock")
    def catalogue_unlock():
        payload = password_payload()
        if not isinstance(payload, dict):
            return error("The password could not be read.", 400)
        settings = access.download_settings()
        if not settings:
            return error("Downloads are not available yet. Please contact an admin.", 403)
        _, denied = guarded_check(
            lambda: verify_password(settings["passwordHash"], payload.get("password")), "Incorrect password."
        )
        if denied:
            return denied
        token = download_serializer.dumps({"v": settings["version"]})
        return set_cookie(make_response(jsonify(ok=True)), DOWNLOAD_COOKIE, token, DOWNLOAD_MAX_AGE)

    @app.route("/api/admin/download-password", methods=["GET", "PUT", "DELETE"])
    def admin_download_password():
        denied = require_admin()
        if denied:
            return denied
        if request.method == "PUT":
            access.set_download_password(current_account(), json_body(4096).get("password"))
        elif request.method == "DELETE":
            access.clear_download_password()
        return download_status()

    def _parse_catalogue_selection():
        if not download_unlocked():
            raise ValidationError("Enter the download password to get this catalogue.", 401)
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
