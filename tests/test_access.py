import unittest
from io import BytesIO
from unittest.mock import patch

import boto3
from moto import mock_aws
from PIL import Image

from photo_storage import PhotoStore
from server import ROOT, create_app

BUCKET = "pearl-railway-photos"
PASSWORD = "test-super-password"
USER_PW = "member-password"
SCOPE = "place:goa/canacona/ddis"
OTHER = "station:karnataka/shivamogga-shimoga"
CATALOGUE = "/api/catalogue/xlsx?city=goa/canacona"


class AccessTests(unittest.TestCase):
    def setUp(self):
        aws = mock_aws()
        aws.start()
        self.addCleanup(aws.stop)
        fast = patch("access_control.HASH_METHOD", "pbkdf2:sha256:1000")
        fast.start()
        self.addCleanup(fast.stop)
        self.s3 = boto3.client("s3", region_name="ap-south-1")
        self.s3.create_bucket(Bucket=BUCKET, CreateBucketConfiguration={"LocationConstraint": "ap-south-1"})
        self.store = PhotoStore(self.s3, BUCKET)
        self.store.migrate(ROOT / "photo-store")
        self.app = create_app(self.store, PASSWORD)
        self.owner = self.login("superadmin", PASSWORD)

    def login(self, username, password=USER_PW, expect=200):
        client = self.app.test_client()
        res = client.post("/api/admin/login", json={"username": username, "password": password})
        self.assertEqual(res.status_code, expect, res.json)
        return client

    def create(self, by, username, role="user", assignments=("goa/canacona",), expect=201):
        res = by.post("/api/admin/accounts", json={
            "username": username, "name": username.title(), "role": role,
            "password": USER_PW, "assignments": list(assignments),
        })
        self.assertEqual(res.status_code, expect, res.json)
        return res.json.get("account")

    def upload(self, client, scope=SCOPE):
        buf = BytesIO()
        Image.new("RGB", (40, 30), "teal").save(buf, "PNG")
        buf.seek(0)
        return client.post("/api/photos", data={"scope": scope, "file": (buf, "site.png")})

    def live(self):
        return {p["id"]: p for p in self.app.test_client().get("/api/photos").json["photos"]}

    def pending_files(self):
        return self.s3.list_objects_v2(Bucket=BUCKET, Prefix="photos/pending/").get("KeyCount", 0)

    def decide(self, client, req, decision="approve", **body):
        return client.post(f"/api/admin/requests/{req['id']}/{decision}", json=body)

    def test_role_hierarchy(self):
        admin = self.create(self.owner, "boss", "admin")
        boss = self.login("boss")
        self.create(boss, "boss2", "admin", expect=403)
        self.create(self.owner, "boss3", "superadmin", expect=400)
        self.create(boss, "boss", expect=409)
        user = self.create(boss, "worker")
        self.assertNotIn("passwordHash", user)
        self.assertEqual([a["username"] for a in boss.get("/api/admin/accounts").json["accounts"]], ["worker"])
        self.assertEqual(boss.delete(f"/api/admin/accounts/{admin['id']}").status_code, 403)
        self.assertEqual(boss.patch("/api/admin/accounts/superadmin", json={"active": False}).status_code, 403)

        worker = self.login("worker")
        self.assertEqual(worker.get("/api/admin/accounts").status_code, 403)
        self.assertEqual(worker.post("/api/admin/states", json={"name": "Kerala"}).status_code, 403)
        self.assertEqual(worker.put("/api/admin/download-password", json={"password": "abcdef"}).status_code, 403)

        boss.patch(f"/api/admin/accounts/{user['id']}", json={"active": False})
        self.assertFalse(worker.get("/api/admin/session").json["authenticated"])
        self.login("worker", expect=401)
        boss.patch(f"/api/admin/accounts/{user['id']}", json={"active": True, "password": "another-password"})
        self.login("worker", "another-password")

    def test_password_hierarchy(self):
        admin = self.create(self.owner, "boss", "admin")
        other = self.create(self.owner, "boss2", "admin")
        user = self.create(self.owner, "worker")
        boss, worker = self.login("boss"), self.login("worker")
        own = {"currentPassword": USER_PW, "newPassword": "changed-password"}
        reset = lambda client, target: client.patch(
            f"/api/admin/accounts/{target}", json={"password": "changed-password"}).status_code

        for client in (boss, worker):
            self.assertEqual(client.post("/api/account/password", json=own).status_code, 403)
        for target in (admin["id"], other["id"], "superadmin"):
            self.assertEqual(reset(boss, target), 403)
        self.assertEqual(reset(worker, user["id"]), 403)

        self.assertEqual(reset(boss, user["id"]), 200)
        self.assertFalse(worker.get("/api/admin/session").json["authenticated"])
        self.login("worker", "changed-password")
        self.assertEqual(reset(self.owner, admin["id"]), 200)
        self.login("boss", "changed-password")

    def test_superadmin_password_change_and_recovery(self):
        res = self.owner.post("/api/account/password", json={"currentPassword": PASSWORD, "newPassword": "brand-new-pw"})
        self.assertEqual(res.status_code, 200)
        self.assertTrue(self.owner.get("/api/admin/session").json["authenticated"])
        self.login("superadmin", PASSWORD, expect=401)
        self.app = create_app(PhotoStore(self.s3, BUCKET), PASSWORD)
        self.login("superadmin", "brand-new-pw")
        self.app = create_app(PhotoStore(self.s3, BUCKET), "recovery-password")
        self.login("superadmin", "recovery-password")

    def test_approval_flow(self):
        self.create(self.owner, "worker")
        self.create(self.owner, "other", assignments=["karnataka"])
        self.create(self.owner, "boss", "admin")
        worker, other, boss = self.login("worker"), self.login("other"), self.login("boss")
        self.assertEqual(self.upload(worker, OTHER).status_code, 403)

        res = self.upload(worker)
        self.assertEqual(res.status_code, 202)
        req = res.json["requests"][0]
        self.assertNotIn(req["photoId"], self.live())
        self.assertEqual(self.app.test_client().get(f"/api/photos/file/{req['photoId']}").status_code, 404)
        self.assertEqual(worker.get(req["src"]).status_code, 200)
        self.assertEqual(other.get(req["src"]).status_code, 404)
        self.assertEqual(other.get("/api/requests").json["requests"], [])
        self.assertEqual(boss.get("/api/requests").json["pendingCount"], 1)
        self.assertEqual(self.decide(worker, req).status_code, 403)

        self.assertEqual(self.decide(boss, req).status_code, 200)
        self.assertEqual(self.decide(self.owner, req).status_code, 409)
        self.assertEqual(self.pending_files(), 0)
        pid = req["photoId"]
        self.assertIn(pid, self.live())

        url = f"/api/admin/photos/{pid}"
        self.assertEqual(worker.patch(url, json={"scope": OTHER}).status_code, 403)
        edit = worker.patch(url, json={"name": "Front gate"}).json["requests"][0]
        self.assertEqual(worker.delete(f"/api/photos/{pid}").status_code, 409)
        self.decide(boss, edit)
        self.assertEqual(self.live()[pid]["name"], "Front gate")

        removal = worker.delete(f"/api/photos/{pid}").json["requests"][0]
        self.decide(boss, removal, "reject", note="Keep it")
        self.assertIn(pid, self.live())
        mine = {r["id"]: r for r in worker.get("/api/requests").json["requests"]}
        self.assertEqual((mine[removal["id"]]["status"], mine[removal["id"]]["note"]), ("rejected", "Keep it"))

        stale = worker.delete(f"/api/photos/{pid}").json["requests"][0]
        boss.patch(url, json={"name": "Renamed"})
        self.assertEqual(self.decide(boss, stale).status_code, 409)
        self.assertEqual(other.post(f"/api/requests/{stale['id']}/cancel").status_code, 404)
        self.assertEqual(worker.post(f"/api/requests/{stale['id']}/cancel").status_code, 200)
        self.decide(boss, worker.delete(f"/api/photos/{pid}").json["requests"][0])
        self.assertNotIn(pid, self.live())

    def test_deleting_user_cancels_pending(self):
        user = self.create(self.owner, "worker", assignments=["goa"])
        self.assertEqual(self.upload(self.login("worker")).status_code, 202)
        self.owner.delete(f"/api/admin/accounts/{user['id']}")
        self.assertEqual(self.owner.get("/api/requests").json["pendingCount"], 0)
        self.assertEqual(self.pending_files(), 0)

    def test_download_password(self):
        visitor = self.app.test_client()
        self.assertEqual(visitor.get(CATALOGUE).status_code, 401)
        self.assertEqual(visitor.post("/api/catalogue/pdf", json={"all": True}).status_code, 401)
        self.assertEqual(visitor.post("/api/catalogue/unlock", json={"password": ""}).status_code, 403)
        self.assertEqual(self.owner.get(CATALOGUE).status_code, 200)

        self.owner.put("/api/admin/download-password", json={"password": "open-sesame"})
        self.assertEqual(visitor.post("/api/catalogue/unlock", json={"password": "nope"}).status_code, 401)
        self.assertEqual(visitor.post("/api/catalogue/unlock", json={"password": "open-sesame"}).status_code, 200)
        self.assertEqual(visitor.get(CATALOGUE).status_code, 200)
        self.owner.put("/api/admin/download-password", json={"password": "new-secret"})
        self.assertEqual(visitor.get(CATALOGUE).status_code, 401)

    def video(self, client, data=b"\x00\x00\x00\x18ftypisom" + bytes(2000), scope=SCOPE):
        return client.post("/api/videos", data={"scope": scope, "file": (BytesIO(data), "clip.mp4")})

    def test_video_upload_limit_and_approval(self):
        self.create(self.owner, "worker")
        worker = self.login("worker")
        self.assertEqual(worker.get("/api/video-limit").json["limitMb"], 50)
        self.assertEqual(worker.put("/api/admin/video-limit", json={"limitMb": 5}).status_code, 403)
        self.assertEqual(self.owner.put("/api/admin/video-limit", json={"limitMb": 0}).status_code, 400)
        self.assertEqual(self.owner.put("/api/admin/video-limit", json={"limitMb": 1}).json["limitMb"], 1)
        head = b"\x00\x00\x00\x18ftypisom"
        self.assertEqual(self.video(worker, head + bytes(1024 * 1024)).status_code, 413)
        self.assertEqual(self.video(worker, head + bytes(3 * 1024 * 1024)).status_code, 413)
        self.assertEqual(self.video(worker, b"not a video at all").status_code, 400)
        self.assertEqual(self.video(worker, scope=OTHER).status_code, 403)

        req = self.video(worker).json["requests"][0]
        self.assertEqual(req["kind"], "video")
        self.assertNotIn(req["photoId"], self.live())
        part = self.owner.get(req["src"], headers={"Range": "bytes=4-7"})
        self.assertEqual((part.status_code, part.data), (206, b"ftyp"))
        self.assertEqual(self.decide(self.owner, req).status_code, 200)
        self.assertEqual(self.pending_files(), 0)

        live = self.live()[req["photoId"]]
        visitor = self.app.test_client()
        full = visitor.get(live["src"])
        self.assertEqual((full.status_code, full.mimetype, len(full.data)), (200, "video/mp4", live["size"]))
        self.assertEqual(visitor.get(live["src"], headers={"Range": "bytes=99999-"}).status_code, 416)
        self.assertEqual(self.owner.get("/api/catalogue/pdf?city=goa/canacona").status_code, 200)
        self.assertEqual(self.video(self.owner).json["photos"][0]["kind"], "video")

    def test_cross_site_post_blocked(self):
        res = self.owner.post("/api/admin/states", json={"name": "Kerala"}, headers={"Origin": "https://evil.example"})
        self.assertEqual(res.status_code, 403)


if __name__ == "__main__":
    unittest.main()
