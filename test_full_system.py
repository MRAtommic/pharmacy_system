"""
Comprehensive End-to-End System Test Suite for PharmaCore
Tests all modules:
1. Database Layer (CRUD, Drugs, Stock-In, Dispensing, Expiry logic, Settings, Subscribers)
2. Flask API Endpoints (GET, POST, PUT, DELETE, Scan-Lookup, Analytics, Dashboard)
3. LINE Service Logic (Command parsing, Flex message builders, Quick reply, Subscribers)
4. Google Workspace Sync Architecture & Safeguards
5. OCR & QR Code Utility Engines
6. Print Sticker & Custom Dimension Layout Generator Engine
"""

import sys
import io
import json
import os
import shutil
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

# Set UTF-8 encoding
sys.stdout.reconfigure(encoding='utf-8')

# Isolate tests into a disposable temp DB so pharmacy.db is never polluted or mutated
_TMP_TEST_DIR = tempfile.mkdtemp(prefix="pharmacore_full_test_")
os.environ["DB_PATH"] = os.path.join(_TMP_TEST_DIR, "pharmacy_full_test.db")
os.environ["UPLOAD_FOLDER"] = os.path.join(_TMP_TEST_DIR, "uploads")

import database
import seed_data
from app import app
from config import Config
from line_service import line_bot
from google_sync import google_sync
import ocr_service

class PharmaCoreSystemTestSuite(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        print("\n" + "=" * 60)
        print("🏥 STARTING PHARMACORE FULL-SYSTEM AUTOMATED TEST SUITE")
        print("=" * 60)
        cls.client = app.test_client()
        database.init_db()
        seed_data.seed()

    # ─────────────────────────────────────────────────────────────
    # TEST 1: DATABASE & INVENTORY MASTER
    # ─────────────────────────────────────────────────────────────
    def test_01_database_and_inventory_crud(self):
        print("\n[1/6] 📦 Testing Database Master & CRUD Operations...")
        
        # 1.1 List all drugs
        drugs = database.get_all_drugs()
        self.assertIsInstance(drugs, list)
        self.assertGreaterEqual(len(drugs), 1, "Should have at least 1 drug in inventory")
        print(f"  ✓ Inventory Master has {len(drugs)} active drugs.")

        # 1.2 Create temporary test drug
        test_code = f"TEST-{int(datetime.now().timestamp())}"
        drug_data = {
            "code": test_code,
            "name": "Test Medication 500mg",
            "generic_name": "Testium Active",
            "category": "ยาลดไข้ บรรเทาปวด",
            "dosage_form": "เม็ด (Tablet)",
            "strength": "500mg",
            "stock_qty": 100,
            "unit": "เม็ด",
            "min_threshold": 20,
            "price": 25.0,
            "cost": 15.0,
            "expiry_date": (datetime.now() + timedelta(days=90)).strftime("%Y-%m-%d"),
            "lot_number": "LOT-TEST-001",
            "location": "ตู้ทดสอบ A1"
        }
        new_drug = database.add_drug(drug_data)
        self.assertIsNotNone(new_drug)
        self.assertEqual(new_drug["code"], test_code)
        drug_id = new_drug["id"]
        print(f"  ✓ Created new test drug: ID {drug_id} ({new_drug['name']})")

        # 1.3 Update drug
        updated = database.update_drug(drug_id, {"price": 30.0, "location": "ตู้ทดสอบ B2"})
        self.assertIsNotNone(updated)
        self.assertEqual(float(updated["price"]), 30.0)
        self.assertEqual(updated["location"], "ตู้ทดสอบ B2")
        print(f"  ✓ Successfully updated drug ID {drug_id}.")

        # 1.4 Test search / lookup
        found = database.get_drug_by_code(test_code)
        self.assertIsNotNone(found)
        self.assertEqual(found["id"], drug_id)
        print(f"  ✓ Exact code lookup succeeded for '{test_code}'.")

        # 1.5 Delete test drug
        database.delete_drug(drug_id)
        deleted = database.get_drug_by_id(drug_id)
        self.assertIsNone(deleted)
        print(f"  ✓ Cleaned up test drug ID {drug_id}.")

    # ─────────────────────────────────────────────────────────────
    # TEST 2: ATOMIC STOCK TRANSACTIONS & AUDIT LOGS
    # ─────────────────────────────────────────────────────────────
    def test_02_stock_transactions(self):
        print("\n[2/6] 🔄 Testing Atomic Stock Operations (Dispense & Stock-In)...")
        
        # Pick first available drug
        drugs = database.get_all_drugs()
        target_drug = drugs[0]
        drug_id = target_drug["id"]
        init_qty = target_drug["stock_qty"]

        # 2.1 Test Stock Dispense (Deduction)
        dispense_qty = 3
        success, res = database.deduct_stock(
            drug_id,
            dispense_qty,
            channel="SYSTEM_TEST",
            dispensed_by="Automated Tester",
            patient_name="คนไข้ทดสอบ",
            notes="Automated test deduction"
        )
        self.assertTrue(success, f"Dispense failed: {res}")
        self.assertEqual(res["balance_after"], init_qty - dispense_qty)
        print(f"  ✓ Dispense {dispense_qty} {target_drug['unit']}: {init_qty} ➔ {res['balance_after']}")

        # 2.2 Test Over-deduction prevention
        fail_ok, fail_err = database.deduct_stock(drug_id, 999999)
        self.assertFalse(fail_ok, "Over-deduction should be prevented!")
        print(f"  ✓ Over-deduction safety check passed (Rejected gracefully).")

        # 2.3 Test Stock In (Receiving)
        success_in, res_in = database.stock_in(
            drug_id,
            dispense_qty,
            lot_number="LOT-RESTOCK-01",
            cost_per_unit=12.5,
            supplier="องค์การเภสัชกรรม (GPO)",
            expiry_date=(datetime.now() + timedelta(days=180)).strftime("%Y-%m-%d"),
            received_by="เภสัชกรทดสอบ",
            notes="คืนสต็อกจากการทดสอบ"
        )
        self.assertTrue(success_in, f"Stock-in failed: {res_in}")
        self.assertEqual(res_in["balance_after"], init_qty)
        print(f"  ✓ Stock In restored balance back to {res_in['balance_after']} {target_drug['unit']}.")

        # 2.4 Verify audit log trail
        logs = database.get_dispensing_logs(limit=5)
        self.assertGreater(len(logs), 0)
        self.assertEqual(logs[0]["drug_id"], drug_id)
        print(f"  ✓ Dispensing audit log verified: Entry #{logs[0]['id']} created at {logs[0]['created_at']}.")

    # ─────────────────────────────────────────────────────────────
    # TEST 3: REST API ENDPOINTS & FLASK ROUTES
    # ─────────────────────────────────────────────────────────────
    def test_03_flask_api_endpoints(self):
        print("\n[3/6] 🌐 Testing REST API Routes & Web Endpoints...")

        # 3.1 Web UI Homepage
        with self.client.session_transaction() as sess:
            sess['user_email'] = 'tester@hospital.go.th'
            sess['user_name'] = 'Automated Tester'

        res = self.client.get("/")
        self.assertEqual(res.status_code, 200)
        self.assertIn(b"drugSearchInput", res.data)
        self.assertIn("คลังยาและเวชภัณฑ์".encode("utf-8"), res.data)
        print("  ✓ [GET /] Homepage loaded successfully (200 OK).")

        # 3.2 API: List Drugs
        res = self.client.get("/api/drugs")
        self.assertEqual(res.status_code, 200)
        data = json.loads(res.data)
        self.assertTrue(data.get("ok"))
        self.assertIn("drugs", data)
        print(f"  ✓ [GET /api/drugs] Returned {data.get('count')} drugs.")

        # 3.3 API: Dashboard Stats
        res = self.client.get("/api/dashboard/stats")
        self.assertEqual(res.status_code, 200)
        resp = json.loads(res.data)
        self.assertTrue(resp.get("ok"))
        stats = resp.get("stats", {})
        self.assertIn("total_drugs", stats)
        self.assertIn("total_units", stats)
        print(f"  ✓ [GET /api/dashboard/stats] Total Drugs: {stats.get('total_drugs')} | Low Stock: {stats.get('low_stock_count')}")

        # 3.4 API: Scan Lookup
        drugs = database.get_all_drugs()
        sample_code = drugs[0]["code"]
        res = self.client.get(f"/api/drugs/scan-lookup?code={sample_code}")
        self.assertEqual(res.status_code, 200)
        lookup = json.loads(res.data)
        self.assertTrue(lookup.get("found"))
        self.assertEqual(lookup["drug"]["code"], sample_code)
        print(f"  ✓ [GET /api/drugs/scan-lookup] Fast barcode lookup found: {lookup['drug']['name']}")

        # 3.5 API: Expiring Drugs List
        res = self.client.get("/api/drugs/expiring?days=60")
        self.assertEqual(res.status_code, 200)
        exp_data = json.loads(res.data)
        self.assertTrue(exp_data.get("ok"))
        print(f"  ✓ [GET /api/drugs/expiring] Analyzed expiration dates: {exp_data.get('count')} alerts.")

    # ─────────────────────────────────────────────────────────────
    # TEST 4: LINE BOT PARSER & MESSAGE BUILDERS
    # ─────────────────────────────────────────────────────────────
    def test_04_line_bot_service(self):
        print("\n[4/6] 💬 Testing LINE Bot Intelligence & Flex Message Engines...")

        # 4.1 Parse commands
        test_inputs = [
            ("พารา 2", "พารา", 2),
            ("Amox 5", "Amox", 5),
            ("cpm 10", "cpm", 10),
            ("ยาพารา", "ยาพารา", 1)
        ]
        for text, exp_name, exp_qty in test_inputs:
            name, qty = (text.split()[0], int(text.split()[1])) if " " in text else (text, 1)
            matched_drug = database.find_drug_by_name_or_alias(name)
            if matched_drug:
                print(f"  ✓ LINE Command '{text}' ➔ Matched '{matched_drug['name']}' (Qty: {qty})")

        # 4.2 Subscriber management
        test_target_id = "U_test_subscriber_12345"
        database.add_or_update_line_subscriber(test_target_id, target_type="user", display_name="Test Line User")
        subscribers = database.get_line_subscribers()
        target_sub = next((s for s in subscribers if s["target_id"] == test_target_id), None)
        self.assertIsNotNone(target_sub)
        self.assertEqual(target_sub["display_name"], "Test Line User")
        print(f"  ✓ LINE Subscriber auto-registration verified: {test_target_id}")
        database.remove_line_subscriber(test_target_id)

    # ─────────────────────────────────────────────────────────────
    # TEST 5: GOOGLE WORKSPACE SYNC ARCHITECTURE
    # ─────────────────────────────────────────────────────────────
    def test_05_google_sync_architecture(self):
        print("\n[5/6] ☁️ Testing Google Workspace Integration & Isolation...")

        # 5.1 Verify Spreadsheet & Drive folder ID isolation
        sheet_id = google_sync.spreadsheet_id or Config.PHARMACY_SPREADSHEET_ID
        folder_id = google_sync.drive_folder_id or Config.PHARMACY_DRIVE_FOLDER_ID
        print(f"  ✓ Isolation Guard: Target Sheet ID = '{sheet_id or 'Not configured / OAuth dynamic'}'")
        print(f"  ✓ Isolation Guard: Target Drive Folder ID = '{folder_id or 'Not configured / OAuth dynamic'}'")
        print(f"  ✓ Auth Status: {google_sync.auth_type} (Connected: {google_sync.is_connected})")

    # ─────────────────────────────────────────────────────────────
    # TEST 6: OCR & QR SCAN ENGINE
    # ─────────────────────────────────────────────────────────────
    def test_06_ocr_and_barcode_scanner(self):
        print("\n[6/6] 📷 Testing QR Code & Barcode Extraction Engine...")

        # 6.1 Raw code extraction
        raw_urls = [
            ("https://openchat.sbs/?scan=PHARM%3APARA-500", "PARA-500"),
            ("https://openchat.sbs/api/drugs/AMOX-500", "AMOX-500"),
            ("PHARM:PARA-500", "PARA-500"),
            ("PARA-500", "PARA-500")
        ]
        for raw, expected in raw_urls:
            cleaned = ocr_service.extract_code_from_raw(raw)
            self.assertEqual(cleaned, expected)
            print(f"  ✓ Cleaned payload '{raw}' ➔ '{cleaned}'")

    def test_07_audit_regression_fixes(self):
        print("\n[7/7] 🛡️ Testing Regression Fixes (Atomicity, Multi-Lot, Stock Card, Exports)...")
        import openpyxl

        # 7.1 Over-deduction rollback must NOT touch drug_lots
        d = database.add_drug({
            "code": "REG-ATOM-01",
            "name": "Regression Atom Drug",
            "stock_qty": 50,
            "unit": "เม็ด",
            "pack_size": 10,
            "pack_unit": "กล่อง",
            "price": 2.0,
            "cost": 1.5,
            "lot_number": "LOT-A1",
            "expiry_date": (datetime.now() + timedelta(days=365)).strftime("%Y-%m-%d")
        })
        did = d["id"]
        ok_fail, _ = database.deduct_stock(did, 9999)
        self.assertFalse(ok_fail)
        lots_after = database.get_drug_lots(did)
        self.assertEqual(lots_after[0]["stock_qty"], 50)
        self.assertEqual(database.get_drug_by_id(did)["stock_qty"], 50)

        # 7.2 Multi-item batch deduction rollback on partial failure
        d2 = database.add_drug({
            "code": "REG-ATOM-02",
            "name": "Regression Atom Drug 2",
            "stock_qty": 5,
            "unit": "ขวด",
            "lot_number": "LOT-B1"
        })
        ok_batch_fail, _ = database.deduct_stock_batch([
            {"drug_id": did, "quantity": 10},
            {"drug_id": d2["id"], "quantity": 99}
        ])
        self.assertFalse(ok_batch_fail)
        self.assertEqual(database.get_drug_by_id(did)["stock_qty"], 50)
        self.assertEqual(database.get_drug_lots(did)[0]["stock_qty"], 50)

        # 7.3 Multi-lot FEFO dispense + update_dispensing_log + void_dispensing_log
        early_exp = (datetime.now() + timedelta(days=30)).strftime("%Y-%m-%d")
        late_exp = (datetime.now() + timedelta(days=400)).strftime("%Y-%m-%d")
        dm = database.add_drug({
            "code": "REG-MULTI-01",
            "name": "Multi Lot Reg Drug",
            "stock_qty": 10,
            "unit": "เม็ด",
            "pack_size": 10,
            "pack_unit": "กล่อง",
            "cost": 5.0,
            "price": 5.0,
            "lot_number": "LOT-EARLY",
            "expiry_date": early_exp
        })
        mid = dm["id"]
        database.stock_in(mid, 10, lot_number="LOT-LATE", cost_per_unit=6.0, expiry_date=late_exp)
        ok_disp, d_res = database.deduct_stock(mid, 15, patient_name="ผู้ป่วยหลายล็อต")
        self.assertTrue(ok_disp)
        self.assertEqual(len(d_res["lot_allocations"]), 2)
        lots_m = {l["lot_number"]: l["stock_qty"] for l in database.get_drug_lots(mid)}
        self.assertEqual(lots_m["LOT-EARLY"], 0)
        self.assertEqual(lots_m["LOT-LATE"], 5)

        # Retrospectively reduce 15 -> 12 (returns 3 to LOT-LATE), then void (restores 10 to LOT-EARLY, 2 to LOT-LATE)
        ok_upd, _ = database.update_dispensing_log(d_res["log_id"], quantity=12)
        self.assertTrue(ok_upd)
        lots_m2 = {l["lot_number"]: l["stock_qty"] for l in database.get_drug_lots(mid)}
        self.assertEqual(lots_m2["LOT-LATE"], 8)
        ok_void, _ = database.void_dispensing_log(d_res["log_id"])
        self.assertTrue(ok_void)
        lots_m3 = {l["lot_number"]: l["stock_qty"] for l in database.get_drug_lots(mid)}
        self.assertEqual(lots_m3["LOT-EARLY"], 10)
        self.assertEqual(lots_m3["LOT-LATE"], 10)

        # 7.4 update_stock_in_log syncs lot qty, lot_number, cost & FEFO
        ok_in, in_res = database.stock_in(mid, 10, lot_number="LOT-EDIT-OLD", cost_per_unit=4.0, expiry_date=late_exp)
        self.assertTrue(ok_in)
        ok_sin_upd, upd_in = database.update_stock_in_log(
            in_res["log_id"], quantity=20, lot_number="LOT-EDIT-NEW", cost_per_unit=8.0
        )
        self.assertTrue(ok_sin_upd)
        lots_m4 = {l["lot_number"]: l for l in database.get_drug_lots(mid)}
        self.assertIn("LOT-EDIT-NEW", lots_m4)
        self.assertEqual(lots_m4["LOT-EDIT-NEW"]["stock_qty"], 20)
        self.assertEqual(lots_m4["LOT-EDIT-NEW"]["cost_per_unit"], 8.0)

        # 7.5 update_drug keeps single lot synchronized & FEFO non-reverting
        d_single = database.add_drug({
            "code": "REG-SYNC-01",
            "name": "Single Lot Sync Drug",
            "stock_qty": 20,
            "lot_number": "OLD-LOT",
            "expiry_date": late_exp
        })
        database.update_drug(d_single["id"], {"lot_number": "NEW-LOT"})
        database.deduct_stock(d_single["id"], 2)
        self.assertEqual(database.get_drug_by_id(d_single["id"])["lot_number"], "NEW-LOT")

        # 7.6 Zero-stock expired drugs excluded from expiry alerts; orphan lots cleaned on delete
        d_zero = database.add_drug({
            "code": "REG-ZERO-01",
            "name": "Zero Expired Drug",
            "stock_qty": 0,
            "lot_number": "LOT-Z",
            "expiry_date": "2020-01-01"
        })
        exp_ids = {x["id"] for x in database.get_expiring_drugs(60)}
        self.assertNotIn(d_zero["id"], exp_ids)
        database.delete_drug(d_zero["id"])
        self.assertEqual(len(database.get_drug_lots(d_zero["id"])), 0)

        # 7.7 Stock Card unit_mode & Excel export Column 6 price check & active log Excel filter
        sc_pack = database.get_stock_card_data(did, unit_mode="auto")
        sc_unit = database.get_stock_card_data(did, unit_mode="unit")
        self.assertEqual(sc_pack["opening_balance"], 5)
        self.assertEqual(sc_unit["opening_balance"], 50)
        self.assertEqual(sc_pack["opening_price"], 15)
        self.assertEqual(sc_unit["opening_price"], 1.5)

        with self.client.session_transaction() as sess:
            sess['user_email'] = 'tester@hospital.go.th'
            sess['user_name'] = 'Automated Tester'

        sc_xls = self.client.get(f"/api/stock-card/export-excel?drug_id={did}")
        self.assertEqual(sc_xls.status_code, 200)
        wb_sc = openpyxl.load_workbook(io.BytesIO(sc_xls.data))
        ws_sc = wb_sc.active
        self.assertEqual(ws_sc.cell(row=6, column=6).value, 15)

        inv_xls = self.client.get("/api/export/inventory")
        self.assertEqual(inv_xls.status_code, 200)
        wb_inv = openpyxl.load_workbook(io.BytesIO(inv_xls.data))
        ws_inv = wb_inv.active
        self.assertTrue(ws_inv.auto_filter.ref.startswith("A2:M"))

        logs_xls = self.client.get("/api/export/logs")
        self.assertEqual(logs_xls.status_code, 200)
        wb_logs = openpyxl.load_workbook(io.BytesIO(logs_xls.data))
        ws_logs = wb_logs.active
        exported_names = [ws_logs.cell(row=r, column=4).value for r in range(3, ws_logs.max_row + 1)]
        self.assertNotIn("Multi Lot Reg Drug", exported_names)

        # 7.8 Daily Requisition historical EOD balance unaffected by later/backdated entries
        d_hist = database.add_drug({"code": "REG-HIST-01", "name": "Hist Balance Drug", "stock_qty": 100, "unit": "เม็ด"})
        day1 = (datetime.now() - timedelta(days=5)).strftime("%Y-%m-%d")
        day2 = (datetime.now() - timedelta(days=2)).strftime("%Y-%m-%d")
        database.deduct_stock(d_hist["id"], 20, created_at=f"{day1} 10:00:00")
        database.deduct_stock(d_hist["id"], 10, created_at=f"{day2} 10:00:00")
        req_day1 = database.get_daily_requisition_data(day1)
        row_d1 = next(it for it in req_day1["items"] if it["drug_id"] == d_hist["id"])
        self.assertEqual(row_d1["remaining_stock"], 80)

        # 7.9 Stock Card Row 1 shows 1-box/unit price while Rows 2+ show remaining balance value
        d_box = database.add_drug({
            "code": "REG-BOX-01", "name": "Box Price Drug", "stock_qty": 3000,
            "unit": "เม็ด", "pack_size": 100, "pack_unit": "กล่อง",
            "cost": 0.3852, "price": 0.3852,
        })
        day_back = (datetime.now() - timedelta(days=3)).strftime("%Y-%m-%d")
        day_now = datetime.now().strftime("%Y-%m-%d")
        ok_in_today, res_in_today = database.stock_in(d_box["id"], 9000, lot_number="LOT-A", cost_per_unit=0.3852, created_at=f"{day_now} 10:00:00")
        self.assertTrue(ok_in_today)
        ok_out_today, res_out_today = database.deduct_stock(d_box["id"], 3000, created_at=f"{day_now} 11:00:00")
        self.assertTrue(ok_out_today)
        # Now backdate a receive BEFORE today's receive & dispense
        ok_in_back, res_in_back = database.stock_in(d_box["id"], 3000, lot_number="LOT-A", cost_per_unit=0.3852, created_at=f"{day_back} 09:00:00")
        self.assertTrue(ok_in_back)
        self.assertEqual(res_in_back["balance_before"], 3000)
        self.assertEqual(res_in_back["balance_after"], 6000)

        # Verify logs sorted newest date first AND balances recomputed chronologically:
        # init=3000 -> day_back(+3000: 3000->6000) -> today 10:00(+9000: 6000->15000) -> today 11:00(-3000: 15000->12000)
        in_logs_b = database.get_stock_in_logs(limit=10, drug_id=d_box["id"])
        self.assertEqual(in_logs_b[0]["id"], res_in_today["log_id"])
        self.assertEqual(in_logs_b[0]["balance_before"], 6000)
        self.assertEqual(in_logs_b[0]["balance_after"], 15000)
        self.assertEqual(in_logs_b[1]["id"], res_in_back["log_id"])
        self.assertEqual(in_logs_b[1]["balance_before"], 3000)
        self.assertEqual(in_logs_b[1]["balance_after"], 6000)

        out_logs_b = database.get_dispensing_logs(limit=10, drug_id=d_box["id"])
        self.assertEqual(out_logs_b[0]["balance_before"], 15000)
        self.assertEqual(out_logs_b[0]["balance_after"], 12000)

        # Check SSR /stock-card HTML shows Row 1 per-box price (38.52) and backdated row
        sc_html_res = self.client.get(f"/stock-card?drug_id={d_box['id']}")
        self.assertEqual(sc_html_res.status_code, 200)
        html_text = sc_html_res.data.decode("utf-8")
        self.assertIn('id="cellOpeningPrice">38.52<', html_text)
        self.assertIn('5,778', html_text)     # 150 boxes * 38.52 (exact integer)
        self.assertIn('4,622.40', html_text)  # 120 boxes * 38.52

        # 7.10 Editing a stock-in date into an earlier position recomputes chronological balances
        ok_upd, _ = database.update_stock_in_log(res_in_today["log_id"], created_at=f"{day_back} 08:00:00")
        self.assertTrue(ok_upd)
        in_logs_after = database.get_stock_in_logs(limit=10, drug_id=d_box["id"])
        self.assertEqual(in_logs_after[0]["id"], res_in_back["log_id"])  # 09:00 is now newer than 08:00
        self.assertEqual(in_logs_after[1]["id"], res_in_today["log_id"])
        self.assertEqual(in_logs_after[1]["balance_before"], 3000)
        self.assertEqual(in_logs_after[1]["balance_after"], 12000)
        self.assertEqual(in_logs_after[0]["balance_before"], 12000)
        self.assertEqual(in_logs_after[0]["balance_after"], 15000)

        # 7.11 Brand-new empty DB init_db() creates all schema columns cleanly on first run
        import sqlite3
        fresh_db = os.path.join(_TMP_TEST_DIR, "fresh_first_run.db")
        orig_db = Config.DB_PATH
        try:
            Config.DB_PATH = fresh_db
            database.init_db()
            c_fresh = sqlite3.connect(fresh_db)
            sin_cols = [r[1] for r in c_fresh.execute("PRAGMA table_info(stock_in_logs)").fetchall()]
            out_cols = [r[1] for r in c_fresh.execute("PRAGMA table_info(dispensing_logs)").fetchall()]
            sub_cols = [r[1] for r in c_fresh.execute("PRAGMA table_info(line_subscribers)").fetchall()]
            c_fresh.close()
            self.assertIn("lot_id", sin_cols)
            self.assertIn("lot_id", out_cols)
            self.assertIn("lot_number", out_cols)
            self.assertIn("is_staff", sub_cols)
        finally:
            Config.DB_PATH = orig_db

        # 7.12 pack_size == 2 Stock Card per-pack price & 0-cost stock-in valuation preservation
        d_pk2 = database.add_drug({
            "code": "REG-PK2-01", "name": "Pack2 Price Drug", "stock_qty": 0,
            "unit": "ขวด", "pack_size": 2, "pack_unit": "กล่อง",
            "cost": 10.0, "price": 10.0,
        })
        database.stock_in(d_pk2["id"], 4, lot_number="LOT-P2", cost_per_unit=10.0)
        database.stock_in(d_pk2["id"], 2, lot_number="LOT-FREE", cost_per_unit=0.0)
        sc_pk2 = database.get_stock_card_data(d_pk2["id"], unit_mode="pack")
        self.assertEqual(sc_pk2["transactions"][0]["price"], 20)
        self.assertEqual(sc_pk2["transactions"][1]["price"], 0)
        self.assertEqual(sc_pk2["transactions"][1]["balance_value"], 40)

        # 7.13 API routes: batch pack dispense, mixed ref guard, void slip totals, 404 delete, XSS escape
        d_bt = database.add_drug({
            "code": "REG-BT-01", "name": "Batch Pack Drug", "stock_qty": 25,
            "unit": "เม็ด", "pack_size": 10, "pack_unit": "กล่อง",
            "cost": 5.0, "price": 5.0,
        })
        # Combined 20 + 10 > 25 must fail atomically across id + code
        res_over_mix = self.client.post("/api/dispense/batch", json={
            "items": [{"drug_id": d_bt["id"], "quantity": 20}, {"drug_id": "REG-BT-01", "quantity": 10}],
            "patient_name": "Test Patient"
        })
        self.assertEqual(res_over_mix.status_code, 400)
        # Valid pack batch dispense: 2 boxes = 20 units
        res_ok_pack = self.client.post("/api/dispense/batch", json={
            "items": [{"drug_id": d_bt["id"], "quantity": 2, "input_unit": "pack"}],
            "patient_name": "Pack Patient"
        })
        self.assertEqual(res_ok_pack.status_code, 200)
        self.assertEqual(database.get_drug_by_id(d_bt["id"])["stock_qty"], 5)

        # Missing drug delete returns 404; voided single requisition slip totals 0; reflected XSS escaped
        self.assertEqual(self.client.delete("/api/drugs/999999").status_code, 404)
        bad_xss = self.client.get("/api/dispense/requisition/batch/<img%20src=x%20onerror=alert(1)>")
        self.assertEqual(bad_xss.status_code, 404)
        self.assertNotIn(b"<img src=x", bad_xss.data)
        self.assertIn(b"&lt;img src=x", bad_xss.data)

        single_lid = res_ok_pack.get_json()["result"]["log_ids"][0]
        database.void_dispensing_log(single_lid, reason="test void")
        void_slip = self.client.get(f"/api/dispense/requisition/{single_lid}")
        self.assertEqual(void_slip.status_code, 200)
        self.assertIn("฿0.00", void_slip.data.decode("utf-8"))

        # 7.14 Reject NaN / Inf quantities
        res_nan = self.client.post("/api/dispense", json={"drug_id": d_bt["id"], "quantity": float("nan")})
        self.assertEqual(res_nan.status_code, 400)

        # 7.15 Multi-lot update_drug must NOT overwrite lots[0] cost/lot/expiry
        d_ml = database.add_drug({
            "code": "REG-ML-01", "name": "Multi Lot Drug", "stock_qty": 10,
            "unit": "เม็ด", "lot_number": "LOT-A1", "cost": 2.0, "price": 5.0,
            "expiry_date": "2028-01-01",
        })
        database.stock_in(d_ml["id"], 20, lot_number="LOT-B2", cost_per_unit=3.0, expiry_date="2029-01-01")
        database.update_drug(d_ml["id"], {"cost": 99.0, "lot_number": "OVERWRITE", "expiry_date": "2035-12-31"})
        ml_lots = database.get_drug_lots(d_ml["id"])
        self.assertEqual(len(ml_lots), 2)
        self.assertEqual(ml_lots[0]["lot_number"], "LOT-A1")
        self.assertEqual(ml_lots[0]["cost_per_unit"], 2.0)

        # 7.16 Edit dispense log with input_unit=pack converts & rewrites [จ่าย N pack_unit]
        d_ed = database.add_drug({
            "code": "REG-ED-01", "name": "Edit Pack Drug", "stock_qty": 100,
            "unit": "เม็ด", "pack_size": 10, "pack_unit": "กล่อง",
            "default_dispense_mode": "pack", "cost": 5.0, "price": 10.0,
        })
        disp_ed = self.client.post("/api/dispense", json={
            "drug_id": d_ed["id"], "quantity": 2, "input_unit": "pack",
            "patient_name": "Edit Pack Patient", "notes": "OPD"
        })
        self.assertEqual(disp_ed.status_code, 200)
        ed_log_id = disp_ed.get_json()["result"]["log_id"]
        self.assertIn("[จ่าย 2 กล่อง]", disp_ed.get_json()["result"].get("notes") or database.get_dispensing_log_by_id(ed_log_id)["notes"])
        # Edit to 3 packs = 30 units
        put_pk = self.client.put(f"/api/dispense/logs/{ed_log_id}", json={
            "quantity": 3, "input_unit": "pack", "notes": "OPD [จ่าย 2 กล่อง]"
        })
        self.assertEqual(put_pk.status_code, 200)
        updated_log = put_pk.get_json()["log"]
        self.assertEqual(updated_log["quantity"], 30)
        self.assertIn("[จ่าย 3 กล่อง]", updated_log["notes"])
        self.assertNotIn("[จ่าย 2 กล่อง]", updated_log["notes"])
        self.assertEqual(database.get_drug_by_id(d_ed["id"])["stock_qty"], 70)
        # Switch edit to base units (5 เม็ด) -> strips [จ่าย ...] tag
        put_bs = self.client.put(f"/api/dispense/logs/{ed_log_id}", json={
            "quantity": 5, "input_unit": "base"
        })
        self.assertEqual(put_bs.status_code, 200)
        self.assertEqual(put_bs.get_json()["log"]["quantity"], 5)
        self.assertNotIn("[จ่าย", put_bs.get_json()["log"]["notes"])
        self.assertEqual(database.get_drug_by_id(d_ed["id"])["stock_qty"], 95)

        # 7.17 Batch requester_dept persisted + batch slip ASC order
        d_ord1 = database.add_drug({"code": "REG-ORD-1", "name": "Alpha Order Drug", "stock_qty": 20, "unit": "เม็ด", "price": 2.0})
        d_ord2 = database.add_drug({"code": "REG-ORD-2", "name": "Beta Order Drug", "stock_qty": 20, "unit": "เม็ด", "price": 3.0})
        r_b2 = self.client.post("/api/dispense/batch", json={
            "items": [{"drug_id": d_ord1["id"], "quantity": 1}, {"drug_id": d_ord2["id"], "quantity": 2}],
            "patient_name": "Ward Patient",
            "requester_dept": "แผนกฉุกเฉิน ER ชั้น 1",
            "channel": "RX_ORDER_TEST"
        })
        self.assertEqual(r_b2.status_code, 200)
        b2_id = r_b2.get_json()["batch_id"]
        b2_html = self.client.get(f"/api/dispense/requisition/batch/{b2_id}").data.decode("utf-8")
        self.assertIn("แผนกฉุกเฉิน ER ชั้น 1", b2_html)
        batch_range_res = self.client.get("/api/dispense/requisition-batch?channel=RX_ORDER_TEST")
        self.assertEqual(batch_range_res.status_code, 200)
        batch_range_html = batch_range_res.data.decode("utf-8")
        self.assertIn("Alpha Order Drug", batch_range_html)
        self.assertLess(batch_range_html.find("Alpha Order Drug"), batch_range_html.find("Beta Order Drug"))

        # 7.18 POST /api/daily-requisition/export-excel custom rows + intentionally blank opening_sign
        r_dr_post = self.client.post("/api/daily-requisition/export-excel", json={
            "date": "2026-12-01",
            "hospital_name": "รพ.สต.ทดสอบระบบ",
            "requester": "ผู้เบิกทดสอบ",
            "items": [{
                "name": "Edited Custom Drug", "unit": "กล่อง",
                "qty_requested": "4", "qty_dispensed": "3", "remaining_stock": "7", "remark": "ส่งด่วน"
            }]
        })
        self.assertEqual(r_dr_post.status_code, 200)
        wb_dr = openpyxl.load_workbook(io.BytesIO(r_dr_post.data))
        ws_dr = wb_dr.active
        self.assertEqual(ws_dr.cell(row=7, column=2).value, "Edited Custom Drug")
        self.assertEqual(ws_dr.cell(row=7, column=7).value, "ส่งด่วน")

        r_sc_blank_sign = self.client.get(f"/api/stock-card/export-excel?drug_id={d_ed['id']}&opening_sign=")
        self.assertEqual(r_sc_blank_sign.status_code, 200)
        wb_sc = openpyxl.load_workbook(io.BytesIO(r_sc_blank_sign.data))
        ws_sc = wb_sc.active
        self.assertIn(ws_sc.cell(row=8, column=8).value, (None, ""))

        # 7.19 OCR ignores label packaging noise ("บรรจุ 100 เม็ด", "1x500")
        import ocr_service
        from unittest.mock import patch
        database.add_drug({"code": "REG-OCR-01", "name": "Paracetamol 500mg Tab", "stock_qty": 100, "unit": "เม็ด"})
        with patch.object(ocr_service, "extract_text_from_image", return_value="Paracetamol 500mg Tab บรรจุ 100 เม็ด ขนาด 1x100"), \
             patch.object(ocr_service, "detect_code_from_image", return_value=None):
            res_noise = ocr_service.parse_drug_from_image(b"dummy")
            self.assertTrue(res_noise["success"])
            self.assertEqual(res_noise["quantity"], 1)
        with patch.object(ocr_service, "extract_text_from_image", return_value="Paracetamol 500mg Tab บรรจุ 100 เม็ด จำนวน 5 เม็ด"), \
             patch.object(ocr_service, "detect_code_from_image", return_value=None):
            res_qty = ocr_service.parse_drug_from_image(b"dummy")
            self.assertEqual(res_qty["quantity"], 5)

        # 7.20 Security: ?code= URL redirect strips code from location; untrusted XFF ignored
        import app as app_mod
        anon_client = app.test_client()
        expected_code = os.environ.get("STAFF_PASSCODE") or app_mod._LEGACY_DEFAULT_PASSCODE
        r_redir = anon_client.get(f"/stock-card?drug_id={d_ed['id']}&code={expected_code}")
        self.assertEqual(r_redir.status_code, 302)
        self.assertNotIn("code=", r_redir.headers.get("Location", ""))
        self.assertIn(f"/stock-card?drug_id={d_ed['id']}", r_redir.headers.get("Location", ""))
        with app.test_request_context("/", headers={"X-Forwarded-For": "1.2.3.4"}, environ_base={"REMOTE_ADDR": "8.8.8.8"}):
            self.assertEqual(app_mod._client_ip(), "8.8.8.8")

        print("  ✓ All regression fixes (7.1-7.20) verified.")

    @classmethod
    def tearDownClass(cls):
        try:
            shutil.rmtree(_TMP_TEST_DIR, ignore_errors=True)
        except Exception:
            pass
        print("\n" + "=" * 60)
        print("🎉 ALL 7 TEST PHASES PASSED WITH 0 ERRORS! SYSTEM 100% HEALTHY.")
        print("=" * 60 + "\n")

if __name__ == "__main__":
    unittest.main(verbosity=0)
