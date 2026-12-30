"""Private S3 photo storage and one-time import of the original photo-store."""

import json
import os
import re
import threading
import time
from contextlib import closing

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

SCOPE_RE = re.compile(r"(station:[a-z0-9-]+/[a-z0-9-]+|place:[a-z0-9-]+/[a-z0-9-]+/[a-z0-9-]+)")
ID_RE = re.compile(r"[A-Za-z0-9-]{8,80}")
INDEX_KEY = "index.json"
STATE = "_storageState"
S3_ERRORS = (BotoCoreError, ClientError)
VIDEO_TYPES = {"mp4": "video/mp4", "mov": "video/quicktime", "webm": "video/webm"}
MEDIA_EXTS = ("jpg", *VIDEO_TYPES)


def is_video(row):
    return row.get("kind") == "video"


def media_type(row):
    return VIDEO_TYPES.get(row["file"].rsplit(".", 1)[-1], "image/jpeg")


class StorageError(RuntimeError):
    pass


def decode_index(raw):
    try:
        rows = json.loads(raw)
    except (ValueError, UnicodeError) as exc:
        raise StorageError("Invalid photo index JSON") from exc
    if not isinstance(rows, list):
        raise StorageError("The photo index must be a list")
    seen = set()
    for row in rows:
        photo_id = row.get("id") if isinstance(row, dict) else None
        if (
            not isinstance(photo_id, str)
            or not ID_RE.fullmatch(photo_id)
            or photo_id in seen
            or not isinstance(row.get("scope"), str)
            or not SCOPE_RE.fullmatch(row["scope"])
            or not isinstance(row.get("name"), str)
            or type(row.get("addedAt")) is not int
            or row.get("file") not in {f"{photo_id}.{ext}" for ext in MEDIA_EXTS}
            or (row.get("file") != f"{photo_id}.jpg") != is_video(row)
            or row.get(STATE) not in (None, "uploading", "deleting")
        ):
            raise StorageError("Invalid or duplicate row in the photo index")
        seen.add(photo_id)
    return rows


def object_key(row):
    return f"photos/{row['file']}"


def is_missing(exc):
    return exc.response["Error"]["Code"] in ("NoSuchKey", "NotFound", "404")


class PhotoStore:
    """Run one app process; its threads share a writer lock. S3 holds all durable state."""

    def __init__(self, client, bucket):
        self.client = client
        self.bucket = bucket
        self.lock = threading.Lock()
        self.snapshot = None

    @classmethod
    def from_env(cls):
        # On EC2 the SDK gets temporary credentials from the instance profile.
        client = boto3.client(
            "s3",
            region_name=os.environ.get("AWS_DEFAULT_REGION", "ap-south-1"),
            config=Config(connect_timeout=3, read_timeout=10, retries={"mode": "standard", "total_max_attempts": 3}),
        )
        return cls(client, os.environ.get("PHOTO_BUCKET", "pearl-railway-photos"))

    def read_object(self, key):
        result = self.client.get_object(Bucket=self.bucket, Key=key)
        with closing(result["Body"]) as body:
            return body.read(), result["ETag"]

    def load_index(self, *, allow_missing=False):
        try:
            raw, etag = self.read_object(INDEX_KEY)
        except ClientError as exc:
            if not is_missing(exc):
                raise
            if allow_missing:
                return [], None
            raise StorageError("S3 photo index is missing; run migrate-photos first") from exc
        rows = decode_index(raw)
        self.snapshot = (time.monotonic() + 5, rows)
        return rows, etag

    def write_index(self, rows, etag):
        # A failed response can mean S3 committed the write. Never trust a stale
        # snapshot afterward; recovery rereads the authoritative index.
        self.snapshot = None
        result = self.client.put_object(
            Bucket=self.bucket,
            Key=INDEX_KEY,
            Body=json.dumps(rows, ensure_ascii=False).encode("utf-8"),
            ContentType="application/json",
            **({"IfNoneMatch": "*"} if etag is None else {"IfMatch": etag}),
        )
        self.snapshot = (time.monotonic() + 5, rows)
        return result["ETag"]

    def list_photos(self):
        snapshot = self.snapshot
        if snapshot is None or snapshot[0] <= time.monotonic():
            with self.lock:
                snapshot = self.snapshot
                if snapshot is None or snapshot[0] <= time.monotonic():
                    rows, _ = self.load_index()
                else:
                    rows = snapshot[1]
        else:
            rows = snapshot[1]
        return [row for row in rows if not row.get(STATE)]

    def find_photo(self, photo_id):
        return next((row for row in self.list_photos() if row["id"] == photo_id), None)

    def open_range(self, key, byte_range=None):
        """Open an object (or part of it) for streaming. Returns None if it is missing."""
        try:
            return self.client.get_object(
                Bucket=self.bucket, Key=key, **({"Range": byte_range} if byte_range else {})
            )
        except ClientError as exc:
            if is_missing(exc):
                return None
            raise

    def store_object(self, key, body, content_type):
        """`body` is bytes, a file object, or ("copy", source_key)."""
        if isinstance(body, tuple):
            self.client.copy_object(
                Bucket=self.bucket, Key=key, CopySource={"Bucket": self.bucket, "Key": body[1]}
            )
        elif isinstance(body, bytes):
            self.client.put_object(Bucket=self.bucket, Key=key, Body=body, ContentType=content_type)
        else:
            # A single PUT streams from disk and needs only the s3:PutObject permission.
            body.seek(0)
            self.client.put_object(Bucket=self.bucket, Key=key, Body=body, ContentType=content_type)

    def get_photo(self, photo_id):
        row = next((row for row in self.list_photos() if row["id"] == photo_id), None)
        if row is None:
            return None
        try:
            raw, _ = self.read_object(object_key(row))
        except ClientError as exc:
            if is_missing(exc):
                return None
            raise
        return raw

    def add_photos(self, prepared, source_id):
        with self.lock:
            rows, etag = self.load_index()
            if source_id:
                for row in rows:
                    if row.get("sourceId") == source_id and not row.get(STATE):
                        return [row]
            if not prepared:
                return []
            new_rows = [row for row, _ in prepared]
            if source_id and len(new_rows) == 1:
                new_rows[0] = {**new_rows[0], "sourceId": source_id}

            pending = rows + [{**row, STATE: "uploading"} for row in new_rows]
            etag = self.write_index(pending, etag)
            for row, (_, raw) in zip(new_rows, prepared):
                self.store_object(object_key(row), raw, media_type(row))
            self.write_index(rows + new_rows, etag)
            return new_rows

    def delete_photo(self, photo_id):
        with self.lock:
            rows, etag = self.load_index()
            row = next((row for row in rows if row["id"] == photo_id), None)
            if row is None or row.get(STATE) == "uploading":
                return False
            kept = [entry for entry in rows if entry["id"] != photo_id]
            if row.get(STATE) != "deleting":
                etag = self.write_index(
                    [{**entry, STATE: "deleting"} if entry is row else entry for entry in rows], etag
                )
            self.client.delete_object(Bucket=self.bucket, Key=object_key(row))
            self.write_index(kept, etag)
            return True

    def update_photo(self, photo_id, *, scope=None, name=None):
        with self.lock:
            rows, etag = self.load_index()
            updated = None
            next_rows = []
            for row in rows:
                if row["id"] == photo_id and not row.get(STATE):
                    copy_row = dict(row)
                    if scope is not None:
                        if not SCOPE_RE.fullmatch(scope):
                            raise ValueError("Invalid photo scope.")
                        copy_row["scope"] = scope
                    if name is not None:
                        clean = str(name).replace("\\", "/").rsplit("/", 1)[-1].strip()[:120]
                        if not clean:
                            raise ValueError("Photo name cannot be empty.")
                        copy_row["name"] = clean
                    updated = copy_row
                    next_rows.append(copy_row)
                else:
                    next_rows.append(row)
            if updated is None:
                return None
            self.write_index(next_rows, etag)
            return updated

    def recover_pending(self):
        """Discard incomplete upload objects and finish interrupted deletes."""
        with self.lock:
            rows, etag = self.load_index()
            for row in rows:
                if row.get(STATE):
                    self.client.delete_object(Bucket=self.bucket, Key=object_key(row))
            kept = [row for row in rows if not row.get(STATE)]
            if len(kept) != len(rows):
                self.write_index(kept, etag)

    def migrate(self, directory):
        """Copy the legacy index and JPEGs once, without modifying the source."""
        rows = decode_index((directory / "index.json").read_bytes())
        files_dir = (directory / "files").resolve()
        for row in rows:
            path = (files_dir / row["file"]).resolve()
            if row.get(STATE) or path.parent != files_dir or not path.is_file():
                raise StorageError(f"Original photo file missing or invalid for {row['id']}")

        with self.lock:
            existing, etag = self.load_index(allow_missing=True)
            if etag is not None:
                if existing == rows:
                    return len(rows)
                raise StorageError("The S3 photo index already exists and differs; refusing to overwrite it")

            for row in rows:
                raw = (files_dir / row["file"]).read_bytes()
                key = object_key(row)
                try:
                    self.client.put_object(
                        Bucket=self.bucket, Key=key, Body=raw, ContentType="image/jpeg", IfNoneMatch="*"
                    )
                except ClientError as exc:
                    if exc.response["Error"]["Code"] not in ("PreconditionFailed", "412"):
                        raise
                    existing_raw, _ = self.read_object(key)
                    if existing_raw != raw:
                        raise StorageError(f"S3 already contains different bytes for {key}") from exc
            self.write_index(rows, None)
            return len(rows)
