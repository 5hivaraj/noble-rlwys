import json
import os
import unittest
from http.client import HTTPConnection
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from unittest.mock import patch

import boto3
from botocore.exceptions import ClientError
from moto import mock_aws
from PIL import Image
from waitress import create_server, wasyncore

from photo_storage import INDEX_KEY, PhotoStore, StorageError
from server import HTTP_OPTIONS, ROOT, create_app

BUCKET = "pearl-railway-photos"
REGION = "ap-south-1"
PASSWORD = "test-only-password"
SCOPE = "station:karnataka/shivamogga-shimoga"


def image_file():
    buffer = BytesIO()
    Image.new("RGBA", (1800, 40), (255, 0, 0, 0)).save(buffer, "PNG")
    buffer.seek(0)
    return buffer


class PhotoTests(unittest.TestCase):
    def setUp(self):
        self.aws = mock_aws()
        self.aws.start()
        self.addCleanup(self.aws.stop)
        self.s3 = boto3.client("s3", region_name=REGION)
        self.s3.create_bucket(Bucket=BUCKET, CreateBucketConfiguration={"LocationConstraint": REGION})
        self.s3.put_public_access_block(
            Bucket=BUCKET,
            PublicAccessBlockConfiguration={
                "BlockPublicAcls": True,
                "IgnorePublicAcls": True,
                "BlockPublicPolicy": True,
                "RestrictPublicBuckets": True,
            },
        )
        self.store = PhotoStore(self.s3, BUCKET)
        with patch.dict(os.environ, {"PHOTO_UPLOAD_PASSWORD": PASSWORD}):
            self.app = create_app(self.store)
        self.app.testing = True
        self.browser = self.app.test_client()

    def login(self, password=PASSWORD):
        return self.browser.post("/api/admin/login", json={"username": "superadmin", "password": password})

    def upload(self, **fields):
        self.login()
        return self.browser.post(
            "/api/photos", data={"scope": SCOPE, "file": (image_file(), "Sign.png"), **fields}
        )

    def migrate_real_backup(self):
        source = ROOT / "photo-store"
        index = (source / "index.json").read_bytes()
        self.assertEqual(self.store.migrate(source), len(json.loads(index)))
        return source, index, json.loads(index)

    def unavailable(self):
        return ClientError({"Error": {"Code": "ServiceUnavailable", "Message": "test failure"}}, "test")

    def s3_keys(self):
        return {row["Key"] for row in self.s3.list_objects_v2(Bucket=BUCKET).get("Contents", [])}

    def test_existing_photo_migration_and_new_browser_upload_view_delete(self):
        source, legacy_index, rows = self.migrate_real_backup()
        self.assertEqual(self.store.migrate(source), len(rows))
        self.assertEqual(json.loads(self.store.read_object(INDEX_KEY)[0]), rows)
        self.assertEqual((source / "index.json").read_bytes(), legacy_index)
        other_browser = self.app.test_client()

        for row in rows:
            response = other_browser.get(f"/api/photos/file/{row['id']}")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.data, (source / "files" / row["file"]).read_bytes())

        response = self.upload()
        self.assertEqual(response.status_code, 200, response.json)
        photo = response.json["photos"][0]
        self.assertEqual(other_browser.get("/api/photos").json["photos"][-1], photo)
        picture = other_browser.get(photo["src"])
        self.assertEqual(picture.content_type, "image/jpeg")
        with Image.open(BytesIO(picture.data)) as resized:
            self.assertEqual(resized.size, (1600, 36))
            self.assertEqual(resized.getpixel((0, 0)), (255, 255, 255))
        key = f"photos/{photo['id']}.jpg"
        self.assertIn(key, self.s3_keys())
        self.assertTrue(all(
            grant["Grantee"]["Type"] == "CanonicalUser"
            for grant in self.s3.get_object_acl(Bucket=BUCKET, Key=key)["Grants"]
        ))

        self.assertEqual(self.browser.delete(f"/api/photos/{photo['id']}", json={"password": PASSWORD}).status_code, 200)
        self.assertNotIn(key, self.s3_keys())
        other_browser = create_app(PhotoStore(self.s3, BUCKET), PASSWORD).test_client()
        self.assertEqual(other_browser.get(photo["src"]).status_code, 404)
        self.assertEqual(len(other_browser.get("/api/photos").json["photos"]), len(rows))
        with self.assertRaises(StorageError):
            # A different index cannot be installed over the existing one.
            with TemporaryDirectory() as directory:
                root = Path(directory)
                (root / "index.json").write_text("[]", encoding="utf-8")
                self.store.migrate(root)

    def test_auth_validation_and_public_files(self):
        self.migrate_real_backup()
        original_keys = self.s3_keys()
        self.assertEqual(self.browser.post("/api/admin/login", json=[]).status_code, 400)
        self.assertEqual(self.login("x" * 4096).status_code, 413)
        self.assertEqual(self.login("wrong").status_code, 401)
        # The old shared photo password no longer authorizes changes.
        shared = {"password": PASSWORD, "scope": SCOPE, "file": (image_file(), "Sign.png")}
        self.assertEqual(self.browser.post("/api/photos", data=shared).status_code, 401)
        existing = self.browser.get("/api/photos").json["photos"][0]["id"]
        self.assertEqual(self.browser.delete(f"/api/photos/{existing}", json={"password": PASSWORD}).status_code, 401)
        self.assertEqual(self.upload(scope="other").status_code, 400)
        self.assertEqual(self.upload(file=(BytesIO(b"not an image"), "bad.png")).status_code, 400)
        self.assertEqual(self.s3_keys(), original_keys)
        for path in ("/", "/app.js", "/data/assets.js", "/assets/photos/manifest.json"):
            with self.subTest(path=path), self.browser.get(path) as response:
                self.assertEqual(response.status_code, 200)
        for path in ("/server.py", "/photo-store/index.json", "/photo-store/password.txt", "/deploy/pearl-railway.service", "/.env"):
            with self.subTest(path=path):
                self.assertEqual(self.browser.get(path).status_code, 404)
                self.assertEqual(self.browser.head(path).status_code, 404)
        with patch.dict(os.environ, {"PHOTO_UPLOAD_PASSWORD": ""}), self.assertRaises(ValueError):
            create_app(self.store)

    def test_browser_local_photo_migration_id_is_idempotent(self):
        _, _, rows = self.migrate_real_backup()
        old_source = rows[0]["sourceId"]
        self.assertEqual(self.upload(sourceId=old_source).json["photos"][0]["id"], rows[0]["id"])
        source = "new-browser-photo-id"
        first = self.upload(sourceId=source).json["photos"]
        self.assertEqual(self.upload(sourceId=source).json["photos"], first)
        self.assertEqual(len(self.browser.get("/api/photos").json["photos"]), len(rows) + 1)

    def test_waitress_serves_the_photo_api_over_http(self):
        _, _, rows = self.migrate_real_backup()
        socket_map = {}
        listener = create_server(self.app, map=socket_map, **{**HTTP_OPTIONS, "port": 0})
        stop = Event()

        def listen():
            while not stop.is_set():
                wasyncore.loop(timeout=0.05, count=1, map=socket_map)

        worker = Thread(target=listen, daemon=True)
        worker.start()
        client = HTTPConnection("127.0.0.1", listener.effective_port, timeout=5)
        try:
            client.request("GET", "/api/photos", headers={"Connection": "close"})
            response = client.getresponse()
            self.assertEqual(response.status, 200)
            self.assertEqual([photo["id"] for photo in json.loads(response.read())["photos"]], [
                row["id"] for row in rows
            ])
        finally:
            client.close()
            stop.set()
            worker.join(timeout=5)
            listener.task_dispatcher.shutdown()
            wasyncore.close_all(socket_map)

    def test_missing_or_damaged_index_is_not_replaced_by_upload(self):
        with self.assertLogs(self.app.logger, level="ERROR"):
            self.assertEqual(self.upload().status_code, 503)
        self.assertEqual(self.s3_keys(), set())
        self.s3.put_object(Bucket=BUCKET, Key=INDEX_KEY, Body=b"invalid")
        with self.assertLogs(self.app.logger, level="ERROR"):
            self.assertEqual(self.upload().status_code, 503)
        self.assertEqual(self.store.read_object(INDEX_KEY)[0], b"invalid")

    def test_retry_interrupted_import_without_overwriting_objects(self):
        put_index = self.store.write_index
        with patch.object(self.store, "write_index", side_effect=self.unavailable()):
            with self.assertRaises(ClientError):
                self.store.migrate(ROOT / "photo-store")
        self.assertNotIn(INDEX_KEY, self.s3_keys())
        self.assertGreater(len(self.s3_keys()), 0)
        with patch.object(self.store, "write_index", wraps=put_index) as write:
            self.migrate_real_backup()
            write.assert_called_once()

    def test_partial_upload_is_hidden_and_recovered(self):
        _, _, before = self.migrate_real_backup()
        expected_keys = self.s3_keys()
        put = self.s3.put_object
        photo_puts = 0

        def fail_second_picture(**kwargs):
            nonlocal photo_puts
            if kwargs["Key"].startswith("photos/"):
                photo_puts += 1
                if photo_puts == 2:
                    raise self.unavailable()
            return put(**kwargs)

        with patch.object(self.s3, "put_object", side_effect=fail_second_picture):
            with self.assertLogs(self.app.logger, level="ERROR"):
                response = self.upload(file=[(image_file(), "first.png"), (image_file(), "second.png")])
                self.assertEqual(response.status_code, 503)
        self.assertEqual(len(self.s3_keys() - expected_keys), 1)
        restarted = PhotoStore(self.s3, BUCKET)
        self.assertEqual(restarted.list_photos(), before)
        restarted.recover_pending()
        self.assertEqual(self.s3_keys(), expected_keys)
        self.assertEqual(json.loads(restarted.read_object(INDEX_KEY)[0]), before)

    def test_committed_upload_survives_lost_index_write_response(self):
        self.migrate_real_backup()
        put = self.s3.put_object

        def lose_response(**kwargs):
            result = put(**kwargs)
            if kwargs["Key"] == INDEX_KEY and b'"uploading"' not in kwargs["Body"]:
                raise self.unavailable()
            return result

        with patch.object(self.s3, "put_object", side_effect=lose_response):
            with self.assertLogs(self.app.logger, level="ERROR"):
                self.assertEqual(self.upload(sourceId="result-lost").status_code, 503)
        restarted = PhotoStore(self.s3, BUCKET)
        restarted.recover_pending()
        saved = self.upload(sourceId="result-lost").json["photos"][0]
        self.assertIn(f"photos/{saved['id']}.jpg", self.s3_keys())
        self.assertEqual(self.browser.get(saved["src"]).status_code, 200)

    def test_failed_delete_hides_photo_and_can_resume_after_restart(self):
        self.migrate_real_backup()
        saved = self.upload().json["photos"][0]
        photo_id = saved["id"]
        with patch.object(self.s3, "delete_object", side_effect=self.unavailable()):
            with self.assertLogs(self.app.logger, level="ERROR"):
                response = self.browser.delete(f"/api/photos/{photo_id}", json={"password": PASSWORD})
                self.assertEqual(response.status_code, 503)
        self.assertEqual(self.browser.get(saved["src"]).status_code, 404)
        self.assertIn(f"photos/{photo_id}.jpg", self.s3_keys())
        restarted = PhotoStore(self.s3, BUCKET)
        restarted.recover_pending()
        self.assertNotIn(f"photos/{photo_id}.jpg", self.s3_keys())
        self.assertNotIn(photo_id, {row["id"] for row in json.loads(restarted.read_object(INDEX_KEY)[0])})


if __name__ == "__main__":
    unittest.main()
