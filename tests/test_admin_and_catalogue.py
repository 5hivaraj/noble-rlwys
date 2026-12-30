import json
import os
import unittest
from io import BytesIO
from unittest.mock import patch

import boto3
import openpyxl
from moto import mock_aws
from PIL import Image

from catalogue_export import format_sizes_text, group_photos_by_format
from inventory_storage import INVENTORY_KEY
from photo_storage import PhotoStore
from server import ROOT, create_app

BUCKET = "pearl-railway-photos"
REGION = "ap-south-1"
PASSWORD = "test-admin-password"


def make_png(color=(29, 140, 147)):
    buf = BytesIO()
    Image.new("RGB", (600, 400), color).save(buf, "PNG")
    buf.seek(0)
    return buf


class AdminAndCatalogueTests(unittest.TestCase):
    def setUp(self):
        self.aws = mock_aws()
        self.aws.start()
        self.addCleanup(self.aws.stop)
        self.s3 = boto3.client("s3", region_name=REGION)
        self.s3.create_bucket(Bucket=BUCKET, CreateBucketConfiguration={"LocationConstraint": REGION})
        self.store = PhotoStore(self.s3, BUCKET)
        self.store.migrate(ROOT / "photo-store")
        with patch.dict(os.environ, {"PHOTO_UPLOAD_PASSWORD": PASSWORD}):
            self.app = create_app(self.store)
        self.app.testing = True
        self.client = self.app.test_client()

    def login(self):
        res = self.client.post("/api/admin/login", json={"username": "superadmin", "password": PASSWORD})
        self.assertEqual(res.status_code, 200)
        return res

    def test_inventory_auto_seeds_to_s3_and_serves_admin_assets(self):
        res = self.client.get("/api/inventory")
        self.assertEqual(res.status_code, 200)
        inv = res.json
        self.assertEqual(inv["totals"]["states"], 5)
        self.assertEqual(inv["totals"]["locations"], 108)
        keys = {obj["Key"] for obj in self.s3.list_objects_v2(Bucket=BUCKET).get("Contents", [])}
        self.assertIn(INVENTORY_KEY, keys)
        for path in ("/admin", "/admin.js", "/admin.css", "/assets/previews/default.svg"):
            with self.subTest(path=path), self.client.get(path) as r:
                self.assertEqual(r.status_code, 200)

    def test_admin_auth_required_for_mutations(self):
        self.assertFalse(self.client.get("/api/admin/session").json["authenticated"])
        self.assertEqual(self.client.post("/api/admin/states", json={"name": "Kerala"}).status_code, 401)
        self.assertEqual(self.client.post("/api/admin/media", json={"name": "Standee"}).status_code, 401)
        self.assertEqual(self.client.post("/api/admin/login", json={"username": "superadmin", "password": "wrong"}).status_code, 401)

        self.login()
        self.assertTrue(self.client.get("/api/admin/session").json["authenticated"])
        self.client.post("/api/admin/logout")
        self.assertFalse(self.client.get("/api/admin/session").json["authenticated"])

    def test_admin_crud_states_cities_media_and_rollups(self):
        self.login()

        # Add new media type
        m_res = self.client.post(
            "/api/admin/media",
            json={"name": "Digital Standees", "alias": "LED Standees", "areaApproximate": False},
        )
        self.assertEqual(m_res.status_code, 201)
        media_id = m_res.json["media"]["id"]
        self.assertEqual(media_id, "digital-standees")

        # Add new state
        s_res = self.client.post("/api/admin/states", json={"name": "Kerala"})
        self.assertEqual(s_res.status_code, 201)
        state_id = s_res.json["state"]["id"]
        self.assertEqual(state_id, "kerala")

        # Reorder state up
        move_res = self.client.put(f"/api/admin/states/{state_id}", json={"move": "up"})
        self.assertEqual(move_res.status_code, 200)
        self.assertEqual(move_res.json["inventory"]["states"][-2]["id"], state_id)

        # Add city under new state
        c_res = self.client.post(f"/api/admin/states/{state_id}/locations", json={"name": "Kochi Jn"})
        self.assertEqual(c_res.status_code, 201)
        loc_id = c_res.json["location"]["id"]

        # Update city inventory rows and verify recomputed rollups
        u_res = self.client.put(
            f"/api/admin/states/{state_id}/locations/{loc_id}",
            json={
                "name": "Ernakulam Jn",
                "assets": [
                    {"mediaId": media_id, "size": "6 x 3 ft", "quantity": 10, "area": 180.0, "remarks": "Concourse"},
                    {"mediaId": "led-video-walls", "size": "20 x 10 ft", "quantity": 2, "area": 400.0, "remarks": "Entry"},
                ],
            },
        )
        self.assertEqual(u_res.status_code, 200)
        loc = u_res.json["location"]
        self.assertEqual(loc["name"], "Ernakulam Jn")
        self.assertEqual(loc["faces"], 12)
        self.assertEqual(loc["formats"], 2)
        self.assertEqual(loc["area"], 580.0)

        # Cannot delete state or media in use without force
        self.assertEqual(self.client.delete(f"/api/admin/states/{state_id}").status_code, 409)
        self.assertEqual(self.client.delete(f"/api/admin/media/{media_id}").status_code, 409)

        # Force delete media removes its asset rows cleanly
        del_m = self.client.delete(f"/api/admin/media/{media_id}?force=1")
        self.assertEqual(del_m.status_code, 200)
        kerala = next(s for s in del_m.json["inventory"]["states"] if s["id"] == state_id)
        self.assertEqual(kerala["faces"], 2)

        # Delete city then state
        self.assertEqual(self.client.delete(f"/api/admin/states/{state_id}/locations/{loc_id}").status_code, 200)
        self.assertEqual(self.client.delete(f"/api/admin/states/{state_id}").status_code, 200)

    def test_admin_s3_photo_upload_move_and_delete_via_session(self):
        self.login()
        up = self.client.post(
            "/api/photos",
            data={"scope": "station:karnataka/shivamogga-shimoga", "file": (make_png(), "platform1.png")},
        )
        self.assertEqual(up.status_code, 200)
        photo_id = up.json["photos"][0]["id"]

        # Reassign photo to a specific format & rename
        patch_res = self.client.patch(
            f"/api/admin/photos/{photo_id}",
            json={"scope": "place:karnataka/shivamogga-shimoga/led-video-walls", "name": "Main Entry LED.jpg"},
        )
        self.assertEqual(patch_res.status_code, 200)
        self.assertEqual(patch_res.json["photo"]["scope"], "place:karnataka/shivamogga-shimoga/led-video-walls")
        self.assertEqual(patch_res.json["photo"]["name"], "Main Entry LED.jpg")

        # Delete using session cookie (no password body required)
        del_res = self.client.delete(f"/api/photos/{photo_id}")
        self.assertEqual(del_res.status_code, 200)

    def test_pdf_and_excel_catalogue_single_multi_and_state(self):
        self.login()
        # Add a fresh photo to a city so PDF embeds S3 images
        up = self.client.post(
            "/api/photos",
            data={"scope": "station:karnataka/shivamogga-shimoga", "file": (make_png(), "shimoga-site.png")},
        )
        self.assertEqual(up.status_code, 200)

        # Single city PDF
        pdf_res = self.client.get("/api/catalogue/pdf?city=karnataka/shivamogga-shimoga")
        self.assertEqual(pdf_res.status_code, 200)
        self.assertEqual(pdf_res.mimetype, "application/pdf")
        self.assertTrue(pdf_res.data.startswith(b"%PDF-"))
        self.assertIn("shivamogga-shimoga.pdf", pdf_res.headers["Content-Disposition"])

        # Multi-city POST PDF
        inv = self.client.get("/api/inventory").json
        ka_cities = [f"karnataka/{loc['id']}" for loc in inv["states"][0]["locations"][:3]]
        multi_pdf = self.client.post("/api/catalogue/pdf", json={"cities": ka_cities})
        self.assertEqual(multi_pdf.status_code, 200)
        self.assertTrue(multi_pdf.data.startswith(b"%PDF-"))

        # State-wide Excel (.xlsx)
        xlsx_res = self.client.get("/api/catalogue/xlsx?state=goa")
        self.assertEqual(xlsx_res.status_code, 200)
        self.assertIn("goa.xlsx", xlsx_res.headers["Content-Disposition"])
        wb = openpyxl.load_workbook(BytesIO(xlsx_res.data))
        self.assertEqual(wb.sheetnames, ["Summary", "Inventory Details", "Format Summary"])
        goa = next(s for s in inv["states"] if s["id"] == "goa")
        # Summary sheet has header at row 4, cities from row 5, plus total row
        self.assertEqual(wb["Summary"].max_row, 4 + len(goa["locations"]) + 1)

        # Reject empty selection
        self.assertEqual(self.client.get("/api/catalogue/pdf?city=invalid/none").status_code, 400)


class PhotoGroupingTests(unittest.TestCase):
    media = {"ddis": {"name": "DDIS"}, "led": {"name": "LED Video Walls", "alias": "Videowall"}}
    assets = [
        {"mediaId": "ddis", "size": "Each 32 inches", "quantity": 3},
        {"mediaId": "led", "size": "Each 8 ft × 4 ft", "quantity": 2},
        {"mediaId": "led", "size": "Each 10 ft × 6 ft", "quantity": 1},
        {"mediaId": "led", "size": "Each 8 ft × 4 ft", "quantity": 4},
    ]

    @staticmethod
    def photo(media_id=None):
        return {"scope": f"place:ka/city/{media_id}" if media_id else "station:ka/city"}

    def test_groups_follow_inventory_order_with_totals(self):
        photos = [self.photo(), self.photo("led"), self.photo("gone"), self.photo("ddis"), self.photo("led")]
        groups = group_photos_by_format(photos, self.assets, self.media)
        self.assertEqual([g["title"] for g in groups], ["DDIS", "LED Video Walls", "gone", "Station Overview"])
        self.assertEqual([g["quantity"] for g in groups], [3, 7, None, None])
        self.assertEqual(len(groups[1]["photos"]), 2)
        self.assertEqual(format_sizes_text(groups[0]["sizes"]), "Size: 32 inches")
        self.assertEqual(format_sizes_text(groups[1]["sizes"]), "Sizes (qty): 8 ft × 4 ft (6) · 10 ft × 6 ft (1)")

    def test_photo_limit_is_shared_across_formats(self):
        photos = [self.photo("led")] * 20 + [self.photo("ddis")]
        groups = group_photos_by_format(photos, self.assets, self.media, limit=12)
        self.assertEqual([len(g["photos"]) for g in groups], [1, 11])

    def test_many_sizes_are_summarised(self):
        sizes = [(f"{n} ft", 1) for n in range(9)]
        self.assertTrue(format_sizes_text(sizes).endswith("+3 more"))
        self.assertEqual(format_sizes_text([("", 5)]), "")


if __name__ == "__main__":
    unittest.main()
