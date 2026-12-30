"""Accounts, photo approval requests, and the catalogue download password, stored in S3."""

import copy
import hashlib
import hmac
import json
import logging
import re
import threading
import time
import uuid

from botocore.exceptions import ClientError
from werkzeug.security import check_password_hash, generate_password_hash

from inventory_storage import ValidationError, clean_text
from photo_storage import S3_ERRORS, SCOPE_RE, StorageError, is_missing, is_video, media_type

ACCESS_KEY = "access.json"
HASH_METHOD = "scrypt"
USERNAME_RE = re.compile(r"[a-z0-9][a-z0-9._@-]{2,59}")
SUPERADMIN_ID = "superadmin"
ADMIN_ROLES = ("superadmin", "admin")
MAX_PENDING_PER_USER = 100
MAX_HISTORY = 300
DEFAULT_VIDEO_MB = 50
MAX_VIDEO_MB = 500
LOG = logging.getLogger(__name__)


def now_ms():
    return int(time.time() * 1000)


def hash_password(password):
    return generate_password_hash(password, method=HASH_METHOD)


def verify_password(stored, given):
    return bool(stored) and isinstance(given, str) and check_password_hash(stored, given.strip())


def clean_password(value, min_len=8):
    password = value.strip() if isinstance(value, str) else ""
    if len(password) < min_len:
        raise ValidationError(f"Password must be at least {min_len} characters.")
    if len(password) > 128:
        raise ValidationError("Password must be 128 characters or fewer.")
    return password


def clean_username(value):
    username = str(value or "").strip().lower()
    if not USERNAME_RE.fullmatch(username):
        raise ValidationError("Username must be 3–60 characters: letters, numbers, dots, dashes, underscores, or @.")
    return username


def is_admin(account):
    return bool(account) and account["role"] in ADMIN_ROLES


def scope_parts(scope):
    parts = scope.split(":", 1)[1].split("/")
    return parts[0], parts[1], parts[2] if len(parts) == 3 else None


def can_manage_scope(account, scope):
    if is_admin(account):
        return True
    state_id, loc_id, _ = scope_parts(scope)
    assigned = account.get("assignments", [])
    return state_id in assigned or f"{state_id}/{loc_id}" in assigned


def scope_exists(inventory, scope):
    state_id, loc_id, media_id = scope_parts(scope)
    state = next((s for s in inventory["states"] if s["id"] == state_id), None)
    if not state or not any(loc["id"] == loc_id for loc in state["locations"]):
        return False
    return media_id is None or any(m["id"] == media_id for m in inventory["media"])


def clean_assignments(value, inventory):
    if not isinstance(value, list):
        raise ValidationError("Assignments must be a list.")
    valid = set()
    for state in inventory["states"]:
        valid.add(state["id"])
        valid.update(f"{state['id']}/{loc['id']}" for loc in state["locations"])
    chosen = []
    for item in value:
        if not isinstance(item, str) or item not in valid:
            raise ValidationError(f"Unknown state or station: {item}")
        if item not in chosen:
            chosen.append(item)
    # A whole state already covers each of its stations.
    return [item for item in chosen if "/" not in item or item.split("/")[0] not in chosen]


def public_account(account):
    return {key: account.get(key) for key in (
        "id", "username", "name", "role", "active", "assignments", "createdBy", "createdAt",
    )}


def pending_key(req):
    return f"photos/pending/{req['id']}.{req.get('ext', 'jpg')}"


class AccessStore:
    """One app process owns this document; S3 conditional writes guard against outside edits."""

    def __init__(self, photo_store, bootstrap_password, superadmin_username="superadmin"):
        self.photos = photo_store
        self.client = photo_store.client
        self.bucket = photo_store.bucket
        self.bootstrap = bootstrap_password.strip()
        self.bootstrap_fp = hashlib.sha256(b"pearl-bootstrap:" + self.bootstrap.encode("utf-8")).hexdigest()
        self.superadmin_username = clean_username(superadmin_username)
        self.lock = threading.RLock()
        self.snapshot = None
        self._dummy_hash = None

    # --- Storage ---

    def _blank(self):
        return {
            "accounts": [{
                "id": SUPERADMIN_ID, "username": self.superadmin_username, "name": "Super Admin",
                "role": "superadmin", "active": True, "assignments": [], "passwordHash": None,
                "sessionVersion": 0, "createdBy": "", "createdAt": now_ms(),
            }],
            "bootstrap": self.bootstrap_fp,
            "requests": [],
            "download": None,
        }

    def _load(self):
        try:
            raw, etag = self.photos.read_object(ACCESS_KEY)
        except ClientError as exc:
            if not is_missing(exc):
                raise
            doc, etag = self._blank(), None
        else:
            try:
                doc = json.loads(raw)
            except (ValueError, UnicodeError) as exc:
                raise StorageError("Invalid access JSON in S3.") from exc
            if not isinstance(doc, dict) or not isinstance(doc.get("accounts"), list):
                raise StorageError("Invalid access document in S3.")
            if doc.get("bootstrap") != self.bootstrap_fp:
                # Changing PHOTO_UPLOAD_PASSWORD on the server recovers the super admin login.
                owner = next(a for a in doc["accounts"] if a["id"] == SUPERADMIN_ID)
                owner["passwordHash"] = None
                owner["sessionVersion"] += 1
                doc["bootstrap"] = self.bootstrap_fp
        self.snapshot = (time.monotonic() + 30, doc)
        return doc, etag

    def read(self):
        snapshot = self.snapshot
        if snapshot and snapshot[0] > time.monotonic():
            return snapshot[1]
        with self.lock:
            snapshot = self.snapshot
            if snapshot and snapshot[0] > time.monotonic():
                return snapshot[1]
            return self._load()[0]

    def _write(self, doc, etag):
        self.snapshot = None
        self.client.put_object(
            Bucket=self.bucket, Key=ACCESS_KEY,
            Body=json.dumps(doc, ensure_ascii=False).encode("utf-8"),
            ContentType="application/json",
            **({"IfNoneMatch": "*"} if etag is None else {"IfMatch": etag}),
        )
        self.snapshot = (time.monotonic() + 30, doc)

    def _mutate(self, updater):
        with self.lock:
            current, etag = self._load()
            doc = copy.deepcopy(current)
            result = updater(doc)
            self._write(doc, etag)
            return result

    def _drop_pending(self, reqs):
        for req in reqs:
            try:
                self.client.delete_object(Bucket=self.bucket, Key=pending_key(req))
            except S3_ERRORS as exc:
                LOG.warning("Could not remove pending upload %s: %s", req["id"], exc)

    # --- Accounts ---

    def _check(self, account, password):
        if not isinstance(password, str):
            return False
        if account["id"] == SUPERADMIN_ID and not account.get("passwordHash"):
            return hmac.compare_digest(
                password.strip().encode("utf-8", errors="surrogatepass"), self.bootstrap.encode("utf-8")
            )
        return verify_password(account.get("passwordHash"), password)

    def authenticate(self, username, password):
        username = str(username or "").strip().lower()
        account = next((a for a in self.read()["accounts"] if a["username"] == username), None)
        if account is None:
            # Spend comparable time so response timing does not reveal usernames.
            self._dummy_hash = self._dummy_hash or hash_password(uuid.uuid4().hex)
            verify_password(self._dummy_hash, password)
            return None
        if not self._check(account, password) or not account["active"]:
            return None
        return account

    def get_account(self, account_id):
        return next((a for a in self.read()["accounts"] if a["id"] == account_id), None)

    def list_accounts(self, actor):
        return [a for a in self.read()["accounts"] if actor["role"] == "superadmin" or a["role"] == "user"]

    @staticmethod
    def _managed(doc, actor, account_id):
        account = next((a for a in doc["accounts"] if a["id"] == account_id), None)
        if account is None:
            raise ValidationError("Account not found.", 404)
        allowed = {"superadmin": ("admin", "user"), "admin": ("user",)}.get(actor["role"], ())
        if account["role"] not in allowed:
            raise ValidationError("You cannot manage this account.", 403)
        return account

    def create_account(self, actor, payload, inventory):
        role = payload.get("role") or "user"
        if role not in ("admin", "user"):
            raise ValidationError("Role must be admin or user.")
        if role == "admin" and actor["role"] != "superadmin":
            raise ValidationError("Only the super admin can create admins.", 403)
        username = clean_username(payload.get("username"))
        name = clean_text(payload.get("name"), "Name", max_len=80) or username
        assignments = clean_assignments(payload.get("assignments") or [], inventory) if role == "user" else []
        account = {
            "id": uuid.uuid4().hex, "username": username, "name": name, "role": role, "active": True,
            "assignments": assignments, "passwordHash": hash_password(clean_password(payload.get("password"))),
            "sessionVersion": 0, "createdBy": actor["username"], "createdAt": now_ms(),
        }

        def updater(doc):
            if any(a["username"] == username for a in doc["accounts"]):
                raise ValidationError("That username is already taken.", 409)
            doc["accounts"].append(account)
            return account

        return self._mutate(updater)

    def update_account(self, actor, account_id, payload, inventory):
        new_hash = hash_password(clean_password(payload["password"])) if payload.get("password") else None

        def updater(doc):
            account = self._managed(doc, actor, account_id)
            if "name" in payload:
                account["name"] = clean_text(payload["name"], "Name", max_len=80) or account["username"]
            if "assignments" in payload and account["role"] == "user":
                account["assignments"] = clean_assignments(payload["assignments"], inventory)
            if "active" in payload:
                active = bool(payload["active"])
                if not active and account["active"]:
                    account["sessionVersion"] += 1
                account["active"] = active
            if new_hash:
                account["passwordHash"] = new_hash
                account["sessionVersion"] += 1
            return account

        return self._mutate(updater)

    def delete_account(self, actor, account_id):
        def updater(doc):
            account = self._managed(doc, actor, account_id)
            doc["accounts"].remove(account)
            dropped = []
            for req in doc["requests"]:
                if req["userId"] == account_id and req["status"] == "pending":
                    self._close(req, "cancelled", actor, "Account was deleted.")
                    if req["action"] == "add":
                        dropped.append(req)
            return dropped

        self._drop_pending(self._mutate(updater))

    def change_own_password(self, account, current, new):
        # Only the super admin changes their own password; everyone else asks the role above.
        if account["role"] == "admin":
            raise ValidationError("Only the super admin can change an admin's password.", 403)
        if account["role"] != "superadmin":
            raise ValidationError("Ask an admin to change your password.", 403)
        if not self._check(account, current):
            raise ValidationError("Current password is incorrect.")
        new_hash = hash_password(clean_password(new))

        def updater(doc):
            target = next((a for a in doc["accounts"] if a["id"] == account["id"]), None)
            if target is None:
                raise ValidationError("Account not found.", 404)
            target["passwordHash"] = new_hash
            target["sessionVersion"] += 1
            return target

        return self._mutate(updater)

    # --- Catalogue download password ---

    def download_settings(self):
        return self.read().get("download")

    def set_download_password(self, actor, password):
        settings = {
            "passwordHash": hash_password(clean_password(password, min_len=6)),
            "version": uuid.uuid4().hex, "updatedBy": actor["username"], "updatedAt": now_ms(),
        }
        self._mutate(lambda doc: doc.update(download=settings))
        return settings

    def clear_download_password(self):
        self._mutate(lambda doc: doc.update(download=None))

    # --- Video upload limit ---

    def video_limit_mb(self):
        return self.read().get("videoLimitMb", DEFAULT_VIDEO_MB)

    def set_video_limit_mb(self, value):
        try:
            limit = int(str(value).strip())
        except ValueError:
            limit = 0
        if not 1 <= limit <= MAX_VIDEO_MB:
            raise ValidationError(f"Video limit must be a whole number from 1 to {MAX_VIDEO_MB} MB.")
        self._mutate(lambda doc: doc.update(videoLimitMb=limit))
        return limit

    # --- Approval requests ---

    def list_requests(self, account):
        rows = self.read()["requests"]
        if not is_admin(account):
            rows = [r for r in rows if r["userId"] == account["id"]]
        return sorted(rows, key=lambda r: r["createdAt"], reverse=True)

    def get_request(self, request_id):
        return next((r for r in self.read()["requests"] if r["id"] == request_id), None)

    @staticmethod
    def _require_scope(account, scope, inventory):
        if not isinstance(scope, str) or not SCOPE_RE.fullmatch(scope) or not scope_exists(inventory, scope):
            raise ValidationError("That station or format is not valid.")
        if not can_manage_scope(account, scope):
            raise ValidationError("This station is not assigned to you.", 403)

    def check_upload_scope(self, account, scope, inventory):
        self._require_scope(account, scope, inventory)

    @staticmethod
    def _new_request(account, action, photo_id, scope, name, before=None):
        return {
            "id": uuid.uuid4().hex, "action": action, "status": "pending",
            "userId": account["id"], "username": account["username"], "userName": account["name"],
            "photoId": photo_id, "scope": scope, "name": name, "before": before,
            "createdAt": now_ms(), "reviewedBy": "", "reviewedAt": None, "note": "",
        }

    @staticmethod
    def _close(req, status, actor, note=""):
        req.update(status=status, reviewedBy=actor["username"], reviewedAt=now_ms(), note=note)

    @staticmethod
    def _add_requests(doc, account, new_rows):
        pending = [r for r in doc["requests"] if r["status"] == "pending"]
        if sum(r["userId"] == account["id"] for r in pending) + len(new_rows) > MAX_PENDING_PER_USER:
            raise ValidationError("You have too many pending requests. Wait for an admin to review them.", 429)
        busy = {r["photoId"] for r in pending if r["action"] != "add"}
        if any(r["photoId"] in busy for r in new_rows):
            raise ValidationError("A change for this photo is already waiting for approval.", 409)
        history = sorted((r for r in doc["requests"] if r["status"] != "pending"), key=lambda r: r["reviewedAt"])
        doc["requests"] = history[-MAX_HISTORY:] + pending + new_rows
        return new_rows

    def submit_uploads(self, account, prepared, inventory):
        rows = []
        for row, raw in prepared:
            self._require_scope(account, row["scope"], inventory)
            req = self._new_request(account, "add", row["id"], row["scope"], row["name"])
            if is_video(row):
                req.update(kind="video", ext=row["file"].rsplit(".", 1)[-1], size=row["size"])
            rows.append((req, raw))
        new_rows = [req for req, _ in rows]
        # Validate limits before uploading any files.
        self._add_requests(copy.deepcopy(self.read()), account, new_rows)
        try:
            for (req, raw), (row, _) in zip(rows, prepared):
                self.photos.store_object(pending_key(req), raw, media_type(row))
        except S3_ERRORS:
            self._drop_pending(new_rows)
            raise
        try:
            return self._mutate(lambda doc: self._add_requests(doc, account, new_rows))
        except ValidationError:
            self._drop_pending(new_rows)
            raise

    def submit_change(self, account, action, photo_id, inventory, scope=None, name=None):
        photo = next((p for p in self.photos.list_photos() if p["id"] == photo_id), None)
        if photo is None:
            raise ValidationError("Photo not found.", 404)
        if not can_manage_scope(account, photo["scope"]):
            raise ValidationError("This station is not assigned to you.", 403)
        before = {"scope": photo["scope"], "name": photo["name"]}
        new_scope, new_name = photo["scope"], photo["name"]
        if action == "edit":
            if scope is not None and scope != photo["scope"]:
                self._require_scope(account, scope, inventory)
                new_scope = scope
            if name is not None:
                new_name = str(name).replace("\\", "/").rsplit("/", 1)[-1].strip()[:120]
                if not new_name:
                    raise ValidationError("Photo name cannot be empty.")
            if (new_scope, new_name) == (photo["scope"], photo["name"]):
                raise ValidationError("Nothing was changed.")
        req = self._new_request(account, action, photo_id, new_scope, new_name, before)
        if is_video(photo):
            req.update(kind="video", size=photo.get("size"))
        self._mutate(lambda doc: self._add_requests(doc, account, [req]))
        return req

    def pending_image(self, req):
        try:
            return self.photos.read_object(pending_key(req))[0]
        except ClientError as exc:
            if is_missing(exc):
                return None
            raise

    @staticmethod
    def _open_request(doc, request_id):
        req = next((r for r in doc["requests"] if r["id"] == request_id), None)
        if req is None:
            raise ValidationError("Request not found.", 404)
        if req["status"] != "pending":
            raise ValidationError(f"This request was already {req['status']}.", 409)
        return req

    def _apply(self, req, inventory):
        """Apply a request to live photos. Safe to repeat if saving the decision failed."""
        live = next((p for p in self.photos.list_photos() if p["id"] == req["photoId"]), None)
        if req["action"] == "add":
            if live:
                return
            if not scope_exists(inventory, req["scope"]):
                raise ValidationError("That station or format no longer exists. Reject this request.", 409)
            row = {"id": req["photoId"], "scope": req["scope"], "name": req["name"],
                   "addedAt": now_ms(), "file": f"{req['photoId']}.{req.get('ext', 'jpg')}"}
            if is_video(req):
                row.update(kind="video", size=req["size"])
                head = self.photos.open_range(pending_key(req), "bytes=0-0")
                if head:
                    head["Body"].close()
                raw = ("copy", pending_key(req)) if head else None
            else:
                raw = self.pending_image(req)
            if raw is None:
                raise ValidationError("The uploaded file is missing. Reject this request.", 409)
            self.photos.recover_pending()
            self.photos.add_photos([(row, raw)], "")
            return
        if req["action"] == "delete":
            if live and {"scope": live["scope"], "name": live["name"]} != req["before"]:
                raise ValidationError("This photo changed after the request was made. Reject this request.", 409)
            self.photos.delete_photo(req["photoId"])
            return
        if live is None:
            raise ValidationError("This photo no longer exists. Reject this request.", 409)
        current = {"scope": live["scope"], "name": live["name"]}
        wanted = {"scope": req["scope"], "name": req["name"]}
        if current == wanted:
            return
        if current != req["before"]:
            raise ValidationError("This photo changed after the request was made. Reject this request.", 409)
        if req["scope"] != live["scope"] and not scope_exists(inventory, req["scope"]):
            raise ValidationError("That station or format no longer exists. Reject this request.", 409)
        self.photos.update_photo(req["photoId"], scope=req["scope"], name=req["name"])

    def decide(self, actor, request_id, status, inventory, note=""):
        note = clean_text(note, "Note", max_len=300)
        with self.lock:
            current, etag = self._load()
            doc = copy.deepcopy(current)
            req = self._open_request(doc, request_id)
            if status == "cancelled" and req["userId"] != actor["id"]:
                raise ValidationError("Request not found.", 404)
            if status == "approved":
                self._apply(req, inventory)
            self._close(req, status, actor, note)
            self._write(doc, etag)
        if req["action"] == "add":
            self._drop_pending([req])
        return req
