"""
Pharmacy Database Layer (SQLite)
Manages drug master, dispensing logs, categories, and audit trail.
"""

import sqlite3
import json
import math
import secrets
import logging
import threading
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from pathlib import Path
from config import Config

logger = logging.getLogger("pharmacore.database")
_db_write_lock = threading.RLock()

BANGKOK_TZ = ZoneInfo("Asia/Bangkok")

def get_now_str():
    return datetime.now(BANGKOK_TZ).strftime("%Y-%m-%d %H:%M:%S")

def to_num(val, default=0):
    """Safely parse numbers without rounding or losing decimal precision (rejects NaN/Inf)."""
    if val is None or val == "":
        return default
    try:
        f = float(val)
        if not math.isfinite(f):
            return default
        return int(f) if f.is_integer() else f
    except (ValueError, TypeError):
        return default

def get_db():
    conn = sqlite3.connect(Config.DB_PATH, timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 10000")
    conn.execute("PRAGMA cache_size = -64000")
    return conn

def init_db():
    conn = get_db()
    with conn:
        # Table: Drugs (Master Inventory)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS drugs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                code TEXT UNIQUE NOT NULL,
                name TEXT NOT NULL,
                generic_name TEXT,
                category TEXT DEFAULT 'ทั่วไป',
                dosage_form TEXT DEFAULT 'เม็ด (Tablet)',
                strength TEXT DEFAULT '',
                stock_qty INTEGER NOT NULL DEFAULT 0,
                unit TEXT DEFAULT 'เม็ด',
                min_threshold INTEGER DEFAULT 10,
                price REAL DEFAULT 0.0,
                cost REAL DEFAULT 0.0,
                expiry_date TEXT,
                lot_number TEXT DEFAULT '',
                location TEXT DEFAULT 'ตู้เก็บยาหลัก',
                qr_payload TEXT,
                instructions TEXT,
                created_at TEXT,
                updated_at TEXT
            )
        """)

        # Migration: Ensure lot_number and image_url exist in existing databases
        try:
            conn.execute("ALTER TABLE drugs ADD COLUMN lot_number TEXT DEFAULT ''")
        except sqlite3.OperationalError:
            pass

        try:
            conn.execute("ALTER TABLE drugs ADD COLUMN image_url TEXT DEFAULT ''")
        except sqlite3.OperationalError:
            pass

        # Migration: packaging (e.g. "10x10"), units per pack (100 tablets per box) and the pack's name
        for col, col_type in [("packaging", "TEXT DEFAULT ''"), ("pack_size", "REAL"), ("pack_unit", "TEXT DEFAULT 'กล่อง'"), ("opening_fiscal_year", "TEXT DEFAULT ''"), ("default_dispense_mode", "TEXT DEFAULT ''")]:
            try:
                conn.execute(f"ALTER TABLE drugs ADD COLUMN {col} {col_type}")
            except sqlite3.OperationalError:
                pass

        # Table: Drug Lots (Sub-batches per Drug Master)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS drug_lots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                drug_id INTEGER NOT NULL,
                lot_number TEXT NOT NULL,
                stock_qty INTEGER NOT NULL DEFAULT 0,
                initial_qty INTEGER NOT NULL DEFAULT 0,
                cost_per_unit REAL DEFAULT 0.0,
                expiry_date TEXT,
                location TEXT DEFAULT '',
                qr_payload TEXT,
                notes TEXT DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT,
                is_active INTEGER DEFAULT 1,
                FOREIGN KEY (drug_id) REFERENCES drugs (id) ON DELETE CASCADE,
                UNIQUE(drug_id, lot_number)
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_drug_lots_drug ON drug_lots(drug_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_drug_lots_exp ON drug_lots(expiry_date)")

        # Data Migration: Populate drug_lots from existing drugs if drug_lots is empty
        try:
            cur = conn.cursor()
            cur.execute("SELECT COUNT(*) FROM drug_lots")
            lots_count = cur.fetchone()[0]
            if lots_count == 0:
                cur.execute("SELECT id, code, name, stock_qty, cost, expiry_date, lot_number, location, created_at FROM drugs")
                drugs_rows = cur.fetchall()
                now_str = get_now_str()
                for dr in drugs_rows:
                    lot_no = (dr["lot_number"] or "").strip() or "LOT-DEFAULT"
                    qr_p = f"{dr['code']}#{lot_no}"
                    cur.execute("""
                        INSERT OR IGNORE INTO drug_lots (
                            drug_id, lot_number, stock_qty, initial_qty, cost_per_unit,
                            expiry_date, location, qr_payload, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """, (
                        dr["id"], lot_no, dr["stock_qty"], dr["stock_qty"], dr["cost"] or 0.0,
                        dr["expiry_date"], dr["location"] or "", qr_p, dr["created_at"] or now_str, now_str
                    ))
        except Exception as e:
            logger.warning(f"Error migrating initial drug_lots: {e}")

        # Table: Dispensing Logs (Stock deductions)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS dispensing_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                drug_id INTEGER,
                drug_code TEXT,
                drug_name TEXT NOT NULL,
                lot_id INTEGER,
                lot_number TEXT DEFAULT '',
                lot_allocations TEXT DEFAULT '',
                quantity INTEGER NOT NULL,
                balance_before INTEGER NOT NULL,
                balance_after INTEGER NOT NULL,
                channel TEXT DEFAULT 'WEB_MANUAL',
                dispensed_by TEXT DEFAULT 'เภสัชกร/เจ้าหน้าที่',
                patient_name TEXT,
                drive_file_id TEXT,
                drive_file_link TEXT,
                notes TEXT,
                synced_to_sheet INTEGER DEFAULT 0,
                created_at TEXT NOT NULL,
                is_voided INTEGER DEFAULT 0,
                void_reason TEXT DEFAULT '',
                voided_by TEXT DEFAULT '',
                voided_at TEXT DEFAULT '',
                batch_id TEXT DEFAULT '',
                requester_dept TEXT DEFAULT '',
                unit_price REAL,
                unit_cost REAL,
                FOREIGN KEY (drug_id) REFERENCES drugs (id) ON DELETE SET NULL
            )
        """)

        # Migration: Ensure void tracking, lot_id, multi-lot allocations, and batch_id columns exist in existing dispensing_logs
        for col, col_type in [
            ("lot_id", "INTEGER"), ("lot_number", "TEXT DEFAULT ''"),
            ("is_voided", "INTEGER DEFAULT 0"), ("void_reason", "TEXT DEFAULT ''"),
            ("voided_by", "TEXT DEFAULT ''"), ("voided_at", "TEXT DEFAULT ''"),
            ("batch_id", "TEXT DEFAULT ''"), ("requester_dept", "TEXT DEFAULT ''"),
            ("lot_allocations", "TEXT DEFAULT ''"),
            ("unit_price", "REAL"), ("unit_cost", "REAL"),
        ]:
            try:
                conn.execute(f"ALTER TABLE dispensing_logs ADD COLUMN {col} {col_type}")
            except sqlite3.OperationalError:
                pass

        # Table: stock adjustments (manual lot edits / lot deletions) so the stock card can always reconcile
        conn.execute("""
            CREATE TABLE IF NOT EXISTS stock_adjustments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                drug_id INTEGER,
                lot_id INTEGER,
                lot_number TEXT,
                quantity_delta REAL NOT NULL,
                reason TEXT DEFAULT '',
                adjusted_by TEXT DEFAULT '',
                created_at TEXT NOT NULL,
                FOREIGN KEY (drug_id) REFERENCES drugs (id) ON DELETE SET NULL
            )
        """)

        # Table: Categories
        conn.execute("""
            CREATE TABLE IF NOT EXISTS categories (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT UNIQUE NOT NULL,
                color TEXT DEFAULT 'teal'
            )
        """)

        # Table: System Settings (e.g. Google Drive/Sheet configuration)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT,
                updated_at TEXT
            )
        """)

        # Table: LINE Notification Subscribers (Users or Groups to alert)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS line_subscribers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                target_id TEXT UNIQUE NOT NULL,
                target_type TEXT DEFAULT 'user',
                display_name TEXT DEFAULT '',
                is_active INTEGER DEFAULT 1,
                is_staff INTEGER DEFAULT 0,
                created_at TEXT,
                last_active TEXT
            )
        """)
        try:
            conn.execute("ALTER TABLE line_subscribers ADD COLUMN is_staff INTEGER DEFAULT 0")
        except sqlite3.OperationalError:
            pass

        # Table: Stock In / Receiving Logs (Batch & Lot Management)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS stock_in_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                drug_id INTEGER,
                drug_code TEXT,
                drug_name TEXT NOT NULL,
                lot_number TEXT,
                lot_id INTEGER,
                quantity INTEGER NOT NULL,
                balance_before INTEGER NOT NULL,
                balance_after INTEGER NOT NULL,
                cost_per_unit REAL DEFAULT 0.0,
                total_cost REAL DEFAULT 0.0,
                supplier TEXT DEFAULT 'องค์การเภสัชกรรม (GPO)',
                expiry_date TEXT,
                received_by TEXT DEFAULT 'เภสัชกร/เจ้าหน้าที่',
                notes TEXT,
                created_at TEXT NOT NULL,
                is_voided INTEGER DEFAULT 0,
                void_reason TEXT,
                voided_by TEXT,
                voided_at TEXT,
                FOREIGN KEY (drug_id) REFERENCES drugs (id) ON DELETE SET NULL
            )
        """)

        # Migration: Ensure existing stock_in_logs allows NULL drug_id and ON DELETE SET NULL
        try:
            cur = conn.cursor()
            cur.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='stock_in_logs'")
            row = cur.fetchone()
            if row and ("ON DELETE CASCADE" in row[0] or "drug_id INTEGER NOT NULL" in row[0]):
                cur.execute("PRAGMA table_info(stock_in_logs)")
                old_cols = [c[1] for c in cur.fetchall()]
                base_cols = [
                    "id", "drug_id", "drug_code", "drug_name", "lot_number", "quantity",
                    "balance_before", "balance_after", "cost_per_unit", "total_cost",
                    "supplier", "expiry_date", "received_by", "notes", "created_at",
                ]
                extra_cols = [c for c in ("lot_id", "is_voided", "void_reason", "voided_by", "voided_at") if c in old_cols]
                copy_cols = ", ".join(base_cols + extra_cols)
                conn.execute("PRAGMA foreign_keys = OFF")
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS stock_in_logs_migrated (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        drug_id INTEGER,
                        drug_code TEXT,
                        drug_name TEXT NOT NULL,
                        lot_number TEXT,
                        lot_id INTEGER,
                        quantity INTEGER NOT NULL,
                        balance_before INTEGER NOT NULL,
                        balance_after INTEGER NOT NULL,
                        cost_per_unit REAL DEFAULT 0.0,
                        total_cost REAL DEFAULT 0.0,
                        supplier TEXT DEFAULT 'องค์การเภสัชกรรม (GPO)',
                        expiry_date TEXT,
                        received_by TEXT DEFAULT 'เภสัชกร/เจ้าหน้าที่',
                        notes TEXT,
                        created_at TEXT NOT NULL,
                        is_voided INTEGER DEFAULT 0,
                        void_reason TEXT,
                        voided_by TEXT,
                        voided_at TEXT,
                        FOREIGN KEY (drug_id) REFERENCES drugs (id) ON DELETE SET NULL
                    )
                """)
                conn.execute(f"INSERT INTO stock_in_logs_migrated ({copy_cols}) SELECT {copy_cols} FROM stock_in_logs")
                conn.execute("DROP TABLE stock_in_logs")
                conn.execute("ALTER TABLE stock_in_logs_migrated RENAME TO stock_in_logs")
                conn.execute("PRAGMA foreign_keys = ON")
        except Exception as e:
            logger.warning(f"Error migrating stock_in_logs FK constraint: {e}")

        # Indexes for fast search
        conn.execute("CREATE INDEX IF NOT EXISTS idx_drugs_name ON drugs(name)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_drugs_code ON drugs(code)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_logs_created ON dispensing_logs(created_at)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_logs_batch_id ON dispensing_logs(batch_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_subscribers_target ON line_subscribers(target_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_stock_in_created ON stock_in_logs(created_at)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_stock_in_drug ON stock_in_logs(drug_id)")

        # Migration: Add lot_id and void tracking columns to stock_in_logs if missing
        try:
            cur = conn.cursor()
            cur.execute("PRAGMA table_info(stock_in_logs)")
            existing_stock_in_cols = [c[1] for c in cur.fetchall()]
            for col_name, col_def in (
                ("lot_id", "INTEGER"),
                ("is_voided", "INTEGER DEFAULT 0"),
                ("void_reason", "TEXT"),
                ("voided_by", "TEXT"),
                ("voided_at", "TEXT"),
            ):
                if col_name not in existing_stock_in_cols:
                    conn.execute(f"ALTER TABLE stock_in_logs ADD COLUMN {col_name} {col_def}")
        except Exception as e:
            logger.warning(f"Error migrating stock_in_logs columns: {e}")

        # Table: Authenticated Users (Google OAuth login)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                email TEXT UNIQUE NOT NULL,
                name TEXT DEFAULT '',
                picture_url TEXT DEFAULT '',
                google_sub TEXT DEFAULT '',
                last_login TEXT,
                is_active INTEGER DEFAULT 1,
                created_at TEXT
            )
        """)

        # Table: Audit Logs (who did what)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS audit_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_email TEXT NOT NULL,
                user_name TEXT DEFAULT '',
                action TEXT NOT NULL,
                target_type TEXT DEFAULT '',
                target_id TEXT DEFAULT '',
                target_name TEXT DEFAULT '',
                detail TEXT DEFAULT '',
                ip_address TEXT DEFAULT '',
                created_at TEXT NOT NULL
            )
        """)

        conn.execute("CREATE INDEX IF NOT EXISTS idx_audit_email ON audit_logs(user_email)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_audit_created ON audit_logs(created_at)")

        # Auto-seeding of sample drugs is disabled so inventory remains clean
        pass
    conn.close()

# ─────────────────────────────────────────────────────────────
# Settings Management
# ─────────────────────────────────────────────────────────────

def get_setting(key, default=None):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT value FROM settings WHERE key = ?", (key,))
    row = cursor.fetchone()
    conn.close()
    return row[0] if row else default

# ─────────────────────────────────────────────────────────────
# User Authentication & Audit Log
# ─────────────────────────────────────────────────────────────

# Duplicate user & audit helpers removed (canonical versions defined below near app settings)

def set_setting(key, value):
    conn = get_db()
    now = get_now_str()
    with conn:
        conn.execute("""
            INSERT INTO settings (key, value, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
        """, (key, str(value), now))
    conn.close()

def get_all_settings():
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT key, value FROM settings")
    rows = cursor.fetchall()
    conn.close()
    return {row[0]: row[1] for row in rows}

# ─────────────────────────────────────────────────────────────
# LINE Subscribers Management
# ─────────────────────────────────────────────────────────────

def add_or_update_line_subscriber(target_id, target_type='user', display_name=''):
    """Record or update a LINE user or group that interacts with the bot."""
    if not target_id or str(target_id).strip() in ('', 'unknown', 'None'):
        return False
    target_id = str(target_id).strip()
    target_type = str(target_type or 'user').strip()
    display_name = str(display_name or '').strip()
    now = get_now_str()

    conn = get_db()
    with conn:
        conn.execute("""
            INSERT INTO line_subscribers (target_id, target_type, display_name, is_active, created_at, last_active)
            VALUES (?, ?, ?, 1, ?, ?)
            ON CONFLICT(target_id) DO UPDATE SET
                target_type = excluded.target_type,
                display_name = CASE WHEN excluded.display_name != '' THEN excluded.display_name ELSE line_subscribers.display_name END,
                is_active = 1,
                last_active = excluded.last_active
        """, (target_id, target_type, display_name, now, now))
    conn.close()
    return True

def get_line_subscribers():
    """Get all active LINE notification subscribers."""
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM line_subscribers WHERE is_active = 1 ORDER BY last_active DESC")
    rows = [dict(r) for r in cursor.fetchall()]
    conn.close()
    return rows

def remove_line_subscriber(target_id):
    """Deactivate or delete a LINE subscriber."""
    conn = get_db()
    with conn:
        conn.execute("UPDATE line_subscribers SET is_active = 0 WHERE target_id = ?", (target_id,))
    conn.close()
    return True

def is_line_subscriber_staff(target_id):
    """Check if a LINE user has been verified with staff privileges."""
    if not target_id or str(target_id).strip() in ('', 'unknown', 'None'):
        return False
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT is_staff FROM line_subscribers WHERE target_id = ?", (str(target_id).strip(),))
    row = cursor.fetchone()
    conn.close()
    return bool(row and row[0])

def set_line_subscriber_staff(target_id, is_staff=1):
    """Grant or revoke staff dispensing privileges for a LINE user."""
    if not target_id:
        return False
    conn = get_db()
    with conn:
        conn.execute("UPDATE line_subscribers SET is_staff = ? WHERE target_id = ?", (int(is_staff), str(target_id).strip()))
    conn.close()
    return True

# ─────────────────────────────────────────────────────────────
# Drug Expiry & Inventory Query Operations
# ─────────────────────────────────────────────────────────────

def parse_expiry_date(date_str):
    """Parse expiry date string into datetime.date object. Handles Buddhist Era (พ.ศ.) automatically."""
    if not date_str:
        return None
    cleaned = str(date_str).strip()
    if not cleaned:
        return None
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%Y/%m/%d", "%d-%m-%Y"):
        try:
            d = datetime.strptime(cleaned, fmt).date()
            if d.year > 2400:  # Thai Buddhist Era year (พ.ศ. 2560+ -> 2017+)
                d = d.replace(year=d.year - 543)
            return d
        except ValueError:
            pass
    return None

def _annotate_expiry_fields(record, today=None):
    """Populate days_left, days_until_expiry, urgency, and color metadata from expiry_date."""
    if today is None:
        today = datetime.now(BANGKOK_TZ).date()
    exp_date = parse_expiry_date(record.get("expiry_date"))
    if exp_date:
        days_left = (exp_date - today).days
        record["days_left"] = days_left
        record["days_until_expiry"] = days_left
        record["is_expired"] = days_left < 0
        record["is_expiring_soon"] = days_left <= 60
        if days_left < 0:
            record["urgency"] = "expired"
            record["urgency_text"] = f"หมดอายุแล้ว ({abs(days_left)} วัน)"
            record["status_color"] = "#EF4444"
        elif days_left <= 30:
            record["urgency"] = "critical"
            record["urgency_text"] = f"ด่วนมาก ({days_left} วัน)"
            record["status_color"] = "#F43F5E"
        elif days_left <= 60:
            record["urgency"] = "warning"
            record["urgency_text"] = f"ใกล้หมด ({days_left} วัน)"
            record["status_color"] = "#F59E0B"
        else:
            record["urgency"] = "normal"
            record["urgency_text"] = f"ปกติ ({days_left} วัน)"
            record["status_color"] = "#10B981"
    else:
        record["days_left"] = None
        record["days_until_expiry"] = None
        record["is_expired"] = False
        record["is_expiring_soon"] = False
        record["urgency"] = "unknown"
        record["urgency_text"] = "-"
        record["status_color"] = "#64748B"
    return exp_date


def _mark_fefo_recommended(lots):
    """Flag the first active lot with remaining stock > 0 as FEFO recommended."""
    marked = False
    for lot in lots:
        is_rec = (not marked) and bool(lot.get("is_active", 1)) and float(lot.get("stock_qty") or 0) > 0
        lot["is_fefo_recommended"] = is_rec
        if is_rec:
            marked = True


def _get_in_stock_expiry_records(conn=None, max_days=60):
    """Evaluate in-stock drugs using earliest active lot with stock > 0 (fallback to drug expiry)."""
    should_close = conn is None
    if conn is None:
        conn = get_db()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM drugs WHERE stock_qty > 0")
        drug_rows = [dict(r) for r in cursor.fetchall()]

        cursor.execute("""
            SELECT drug_id, lot_number, expiry_date, stock_qty, id
            FROM drug_lots
            WHERE is_active = 1 AND stock_qty > 0 AND expiry_date IS NOT NULL AND TRIM(expiry_date) != ''
            ORDER BY drug_id ASC, id ASC
        """)
        lot_rows = [dict(r) for r in cursor.fetchall()]
    finally:
        if should_close:
            conn.close()

    today = datetime.now(BANGKOK_TZ).date()
    earliest_lot_by_drug = {}
    for l in lot_rows:
        p = parse_expiry_date(l.get("expiry_date"))
        if not p:
            continue
        did = l["drug_id"]
        cur = earliest_lot_by_drug.get(did)
        if cur is None or (p, l["id"]) < (cur[0], cur[2]):
            earliest_lot_by_drug[did] = (p, l, l["id"])

    results = []
    for d in drug_rows:
        d_copy = dict(d)
        lot_pick = earliest_lot_by_drug.get(d["id"])
        if lot_pick:
            d_copy["expiry_date"] = lot_pick[1].get("expiry_date") or d_copy.get("expiry_date") or ""
            if lot_pick[1].get("lot_number"):
                d_copy["lot_number"] = lot_pick[1]["lot_number"]
        exp_date = _annotate_expiry_fields(d_copy, today)
        if not exp_date:
            continue
        if max_days is not None and d_copy["days_left"] > max_days:
            continue
        results.append(d_copy)

    results.sort(key=lambda x: x["days_left"])
    return results


def get_expiring_drugs(days=60):
    """
    Get all in-stock drugs expiring within specified days (or already expired).
    Evaluates active lots with stock > 0 first and sorts by days_left ascending.
    """
    return _get_in_stock_expiry_records(max_days=days)

def get_drug_lots(drug_id, active_only=False):
    """
    Fetch all lots for a specific drug, ordered by expiry_date ASC (FEFO).
    Calculates days_left, urgency status, FEFO flag, and returns list of lot dicts.
    """
    conn = get_db()
    cursor = conn.cursor()
    query = "SELECT * FROM drug_lots WHERE drug_id = ?"
    params = [drug_id]
    if active_only:
        query += " AND stock_qty > 0 AND is_active = 1"
    query += " ORDER BY CASE WHEN expiry_date IS NULL OR expiry_date = '' THEN 1 ELSE 0 END, expiry_date ASC, id ASC"
    cursor.execute(query, params)
    rows = [dict(r) for r in cursor.fetchall()]
    conn.close()

    today = datetime.now(BANGKOK_TZ).date()
    for lot in rows:
        _annotate_expiry_fields(lot, today)
    _mark_fefo_recommended(rows)
    return rows

def get_lot_by_id(lot_id):
    """Fetch single lot by its ID with parent drug details."""
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT l.*, d.name as drug_name, d.code as drug_code, d.unit as drug_unit, 
               d.category as drug_category, d.dosage_form as drug_dosage_form, 
               d.instructions as drug_instructions, d.price as drug_price
        FROM drug_lots l
        JOIN drugs d ON l.drug_id = d.id
        WHERE l.id = ?
    """, (lot_id,))
    row = cursor.fetchone()
    conn.close()
    if not row:
        return None
    lot = dict(row)
    _annotate_expiry_fields(lot)
    return lot

def sync_drug_master_fefo(drug_id, conn=None):
    """
    Recalculate drug master record's total stock_qty, FEFO expiry_date,
    and current active lot_number based on active lots in drug_lots.
    Can be run within an existing connection transaction or opens get_db().
    """
    should_close = False
    if conn is None:
        conn = get_db()
        should_close = True
    
    try:
        cur = conn.cursor()
        # Sum total stock across active lots
        cur.execute("SELECT COUNT(*), COALESCE(ROUND(SUM(stock_qty), 6), 0) FROM drug_lots WHERE drug_id = ? AND is_active = 1", (drug_id,))
        lot_count, total_stock = cur.fetchone()
        if not lot_count:
            return

        # Get earliest active lot with stock > 0 for FEFO tracking
        cur.execute("""
            SELECT lot_number, expiry_date 
            FROM drug_lots 
            WHERE drug_id = ? AND is_active = 1 AND stock_qty > 0
            ORDER BY CASE WHEN expiry_date IS NULL OR expiry_date = '' THEN 1 ELSE 0 END, expiry_date ASC, id ASC
            LIMIT 1
        """, (drug_id,))
        earliest = cur.fetchone()
        
        now = get_now_str()
        if earliest:
            cur.execute("""
                UPDATE drugs 
                SET stock_qty = ?, lot_number = ?, expiry_date = ?, updated_at = ?
                WHERE id = ?
            """, (total_stock, earliest["lot_number"] or "", earliest["expiry_date"] or "", now, drug_id))
        else:
            # Fallback if all lots empty: keep total_stock
            cur.execute("""
                UPDATE drugs 
                SET stock_qty = ?, updated_at = ?
                WHERE id = ?
            """, (total_stock, now, drug_id))
        
        if should_close:
            conn.commit()
    finally:
        if should_close:
            conn.close()

def update_lot(lot_id, lot_number=None, stock_qty=None, expiry_date=None, cost_per_unit=None, notes=None, adjusted_by=""):
    """
    Update an existing drug lot record atomically and synchronize the parent drug master (stock_qty, FEFO lot/expiry).
    """
    with _db_write_lock:
        conn = get_db()
        try:
            with conn:
                cur = conn.cursor()
                cur.execute("SELECT * FROM drug_lots WHERE id = ?", (lot_id,))
                lot = cur.fetchone()
                if not lot:
                    return {"ok": False, "error": "ไม่พบข้อมูลล็อตยา"}
                lot = dict(lot)
                drug_id = lot["drug_id"]

                # Fetch drug code to recalculate qr_payload if lot_number changes
                cur.execute("SELECT code FROM drugs WHERE id = ?", (drug_id,))
                drug_row = cur.fetchone()
                drug_code = drug_row["code"] if drug_row else ""

                new_lot_number = lot["lot_number"] if lot_number is None else str(lot_number).strip()
                if not new_lot_number:
                    return {"ok": False, "error": "กรุณาระบุเลขล็อต"}

                # Check unique constraint on (drug_id, lot_number) for other lots
                cur.execute("SELECT id FROM drug_lots WHERE drug_id = ? AND lot_number = ? AND id != ?", (drug_id, new_lot_number, lot_id))
                if cur.fetchone():
                    return {"ok": False, "error": f"เลขล็อต '{new_lot_number}' ซ้ำกับล็อตอื่นของยานี้"}

                try:
                    if stock_qty is None:
                        new_stock_qty = lot["stock_qty"]
                    else:
                        f_qty = float(stock_qty)
                        if not math.isfinite(f_qty) or f_qty < 0:
                            return {"ok": False, "error": "จำนวนคงเหลือต้องเป็นตัวเลขตั้งแต่ 0 ขึ้นไป"}
                        new_stock_qty = int(f_qty) if f_qty.is_integer() else f_qty
                except (ValueError, TypeError):
                    return {"ok": False, "error": "จำนวนคงเหลือต้องเป็นตัวเลขตั้งแต่ 0 ขึ้นไป"}

                new_expiry = lot["expiry_date"] if expiry_date is None else (str(expiry_date).strip() if expiry_date else "")
                try:
                    if cost_per_unit is None:
                        new_cost = lot["cost_per_unit"]
                    elif cost_per_unit in ("", None):
                        new_cost = 0.0
                    else:
                        f_c = float(cost_per_unit)
                        if not math.isfinite(f_c) or f_c < 0:
                            return {"ok": False, "error": "ราคาทุนต่อหน่วยต้องไม่ติดลบ"}
                        new_cost = f_c
                except (ValueError, TypeError):
                    new_cost = lot["cost_per_unit"]
                new_notes = lot["notes"] if notes is None else (str(notes).strip() if notes else "")

                qr_payload = f"{drug_code}#{new_lot_number}"
                now = get_now_str()

                cur.execute("""
                    UPDATE drug_lots
                    SET lot_number = ?, stock_qty = ?, expiry_date = ?, cost_per_unit = ?, notes = ?, qr_payload = ?, updated_at = ?
                    WHERE id = ?
                """, (new_lot_number, new_stock_qty, new_expiry, new_cost, new_notes, qr_payload, now, lot_id))

                # A manual change of the lot quantity must be visible in the stock card
                delta = float(new_stock_qty) - float(lot["stock_qty"] or 0)
                if abs(delta) > 1e-9:
                    cur.execute("""
                        INSERT INTO stock_adjustments (drug_id, lot_id, lot_number, quantity_delta, reason, adjusted_by, created_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                    """, (drug_id, lot_id, new_lot_number, delta, "แก้ไขจำนวนในล็อต", adjusted_by or "", now))

                # Synchronize drug master record & weighted cost
                sync_drug_master_fefo(drug_id, conn=conn)
                _recalc_drug_weighted_cost_in_tx(cur, drug_id, now_str=now)
                _recompute_drug_log_balances_in_tx(cur, drug_id)

            return {"ok": True, "lot_id": lot_id, "drug_id": drug_id, "message": "อัปเดตข้อมูลล็อตเรียบร้อยแล้ว"}
        except Exception as e:
            conn.rollback()
            logger.error(f"Error updating lot {lot_id}: {e}")
            return {"ok": False, "error": str(e)}
        finally:
            conn.close()

def delete_lot(lot_id, adjusted_by=""):
    """
    Delete a lot atomically and synchronize parent drug master.
    """
    with _db_write_lock:
        conn = get_db()
        try:
            with conn:
                cur = conn.cursor()
                cur.execute("SELECT * FROM drug_lots WHERE id = ?", (lot_id,))
                lot = cur.fetchone()
                if not lot:
                    return {"ok": False, "error": "ไม่พบข้อมูลล็อตยา"}
                lot = dict(lot)
                drug_id = lot["drug_id"]

                # Check total lots of this drug
                cur.execute("SELECT COUNT(*) FROM drug_lots WHERE drug_id = ?", (drug_id,))
                total_lots = cur.fetchone()[0]
                if total_lots <= 1:
                    return {"ok": False, "error": "ไม่สามารถลบล็อตสุดท้ายได้ (ยาต้องมีอย่างน้อย 1 ล็อต หากไม่ต้องการใช้ยานี้ ให้ลบที่ตัวยา)"}

                if float(lot.get("stock_qty") or 0) > 0:
                    cur.execute("""
                        INSERT INTO stock_adjustments (drug_id, lot_id, lot_number, quantity_delta, reason, adjusted_by, created_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                    """, (drug_id, lot_id, lot.get("lot_number") or "", -float(lot["stock_qty"]), "ลบล็อต", adjusted_by or "", get_now_str()))

                cur.execute("DELETE FROM drug_lots WHERE id = ?", (lot_id,))
                sync_drug_master_fefo(drug_id, conn=conn)
                _recalc_drug_weighted_cost_in_tx(cur, drug_id, now_str=get_now_str())
                _recompute_drug_log_balances_in_tx(cur, drug_id)
            return {"ok": True, "drug_id": drug_id, "message": "ลบล็อตยาเรียบร้อยแล้ว"}
        except Exception as e:
            conn.rollback()
            logger.error(f"Error deleting lot {lot_id}: {e}")
            return {"ok": False, "error": str(e)}
        finally:
            conn.close()

def get_all_drugs(search_query=None, category=None, low_stock_only=False, expiring_soon_days=None):
    """Fetch drugs with optional search, expiration filters, and attached active lots."""
    conn = get_db()
    cursor = conn.cursor()
    query = "SELECT * FROM drugs WHERE 1=1"
    params = []

    if search_query:
        raw_q = search_query.strip().lower()
        alias_q = THAI_DRUG_ALIASES.get(raw_q, raw_q)
        query += " AND (LOWER(name) LIKE ? OR LOWER(code) LIKE ? OR LOWER(generic_name) LIKE ?"
        params.extend([f"%{raw_q}%", f"%{raw_q}%", f"%{raw_q}%"])
        if alias_q != raw_q:
            query += " OR LOWER(name) LIKE ? OR LOWER(generic_name) LIKE ?"
            params.extend([f"%{alias_q}%", f"%{alias_q}%"])
        query += ")"

    if category and category != "all":
        query += " AND category = ?"
        params.append(category)

    if low_stock_only:
        query += " AND stock_qty <= min_threshold"

    query += " ORDER BY name ASC"
    cursor.execute(query, params)
    rows = [dict(row) for row in cursor.fetchall()]

    # Batch fetch all lots in single query for optimal performance
    cur_lots = conn.cursor()
    cur_lots.execute("""
        SELECT * FROM drug_lots 
        ORDER BY CASE WHEN expiry_date IS NULL OR expiry_date = '' THEN 1 ELSE 0 END, expiry_date ASC, id ASC
    """)
    all_lots_rows = [dict(r) for r in cur_lots.fetchall()]
    conn.close()

    # Calculate days_left and urgency for each drug & lot
    today = datetime.now(BANGKOK_TZ).date()

    lots_by_drug = {}
    for lot in all_lots_rows:
        _annotate_expiry_fields(lot, today)
        d_id = lot["drug_id"]
        if d_id not in lots_by_drug:
            lots_by_drug[d_id] = []
        lots_by_drug[d_id].append(lot)

    for d_lots in lots_by_drug.values():
        _mark_fefo_recommended(d_lots)

    processed = []
    for d in rows:
        _annotate_expiry_fields(d, today)

        if expiring_soon_days is not None:
            max_days = int(expiring_soon_days)
            if d["days_left"] is None or d["days_left"] > max_days or float(d.get("stock_qty") or 0) <= 0:
                continue

        drug_lots = lots_by_drug.get(d["id"], [])
        d["lots"] = drug_lots
        d["lot_count"] = len(drug_lots)
        d["active_lot_count"] = sum(1 for l in drug_lots if l.get("stock_qty", 0) > 0 and l.get("is_active", 1) == 1)

        processed.append(d)

    return processed

def get_drug_by_id(drug_id):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM drugs WHERE id = ?", (drug_id,))
    row = cursor.fetchone()
    conn.close()
    return dict(row) if row else None

def get_drug_by_code(code):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM drugs WHERE UPPER(code) = UPPER(?)", (code.strip(),))
    row = cursor.fetchone()
    conn.close()
    return dict(row) if row else None

# Common Thai medical aliases & abbreviations mapping
THAI_DRUG_ALIASES = {
    "พารา": "paracetamol",
    "พาราเซตามอล": "paracetamol",
    "พาราเซต": "paracetamol",
    "อะม็อกซี่": "amoxicillin",
    "อาม็อกซี่": "amoxicillin",
    "แอมม็อก": "amoxicillin",
    "ไอบู": "ibuprofen",
    "ไอบูโพรเฟน": "ibuprofen",
    "โอมีพราโซล": "omeprazole",
    "ยาลดกรด": "antacid",
    "แอนตาซิล": "antacid",
    "เซทิริซีน": "cetirizine",
    "เซทริซีน": "cetirizine",
    "แนค": "nac",
    "แนคลอง": "nac",
    "วิตซี": "vitamin c",
    "วิตามินซี": "vitamin c",
    "อ็อกเมนติน": "augmentin",
    "ออคเมนติน": "augmentin",
    "น้ำเกลือ": "saline",
}

def find_drug_by_name_or_alias(query_str):
    """
    Find best matching drug by name, code, or alias (case-insensitive & fuzzy substring).
    Useful for LINE text commands like 'พารา 2' or 'Amox 1'.
    """
    if not query_str:
        return None
    raw_q = query_str.strip().lower()
    
    # Check Thai alias mapping
    q = THAI_DRUG_ALIASES.get(raw_q, raw_q)
    
    conn = get_db()
    cursor = conn.cursor()
    
    # 1. Exact match on code, name, or generic_name
    cursor.execute("SELECT * FROM drugs WHERE LOWER(code) = ? OR LOWER(name) = ? OR LOWER(generic_name) = ?", (q, q, q))
    row = cursor.fetchone()
    if row:
        conn.close()
        return dict(row)

    # 2. Starts with query
    cursor.execute("SELECT * FROM drugs WHERE LOWER(name) LIKE ? OR LOWER(generic_name) LIKE ?", (f"{q}%", f"{q}%"))
    row = cursor.fetchone()
    if row:
        conn.close()
        return dict(row)

    # 3. Substring match (name, generic_name, or code only - avoid instructions/warnings)
    cursor.execute("SELECT * FROM drugs WHERE LOWER(name) LIKE ? OR LOWER(generic_name) LIKE ? OR LOWER(code) LIKE ?", (f"%{q}%", f"%{q}%", f"%{q}%"))
    rows = cursor.fetchall()
    conn.close()
    
    if rows:
        # Return shortest matching name (most relevant)
        sorted_rows = sorted(rows, key=lambda r: len(r["name"]))
        return dict(sorted_rows[0])
    
    return None

def _norm_pack_size(value):
    """Units per pack (e.g. 100 tablets per box). Anything not greater than 1 means 'no pack' -> None."""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return _clean_num(v) if v > 1 else None


def add_drug(data):
    """Insert a new drug into inventory."""
    conn = get_db()
    now = get_now_str()
    code = (data.get("code") or "").strip()
    if not code:
        # Generate automatic code
        cursor = conn.cursor()
        cursor.execute("SELECT COUNT(*) FROM drugs")
        count = cursor.fetchone()[0] + 1
        code = f"MED-{count:04d}"

    qr_payload = data.get("qr_payload") or f"PHARM:{code}"

    with conn:
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO drugs (
                code, name, generic_name, category, dosage_form, strength,
                stock_qty, unit, min_threshold, price, cost, expiry_date,
                lot_number, location, image_url, qr_payload, instructions, created_at, updated_at,
                packaging, pack_size, pack_unit, opening_fiscal_year, default_dispense_mode
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            code,
            data.get("name", "").strip(),
            data.get("generic_name", "").strip(),
            data.get("category", "ทั่วไป"),
            data.get("dosage_form", "เม็ด (Tablet)"),
            data.get("strength", "").strip(),
            to_num(data.get("stock_qty"), 0) if to_num(data.get("stock_qty"), 0) >= 0 else (_ for _ in ()).throw(ValueError("จำนวนคงเหลือเริ่มต้นต้องไม่ติดลบ")),
            data.get("unit", "เม็ด").strip(),
            to_num(data.get("min_threshold"), 10),
            float(data.get("price") or 0.0),
            float(data.get("cost") or 0.0),
            data.get("expiry_date", ""),
            data.get("lot_number", "").strip(),
            data.get("location", "ตู้เก็บยาหลัก"),
            data.get("image_url", "").strip(),
            qr_payload,
            data.get("instructions", ""),
            now,
            now,
            (data.get("packaging") or "").strip(),
            _norm_pack_size(data.get("pack_size")),
            (data.get("pack_unit") or "กล่อง").strip() or "กล่อง",
            str(data.get("opening_fiscal_year") or "").strip(),
            str(data.get("default_dispense_mode") or "").strip().lower()
        ))
        drug_id = cursor.lastrowid

        # Automatically create initial lot entry in drug_lots
        init_stock = to_num(data.get("stock_qty"), 0)
        init_lot = (data.get("lot_number") or "").strip() or f"LOT-{datetime.now(BANGKOK_TZ).strftime('%y%m%d')}"
        init_exp = (data.get("expiry_date") or "").strip()
        init_cost = float(data.get("cost") or 0.0)
        init_loc = (data.get("location") or "ตู้เก็บยาหลัก").strip()
        lot_qr = f"{code}#{init_lot}"

        received_at = str(data.get("received_date") or data.get("created_at") or "").strip().replace("T", " ")
        if received_at:
            if len(received_at) == 10:
                received_at = f"{received_at} {now[11:]}"
            elif len(received_at) == 16:
                received_at = f"{received_at}:00"
        lot_created_at = received_at or now

        cursor.execute("""
            INSERT OR IGNORE INTO drug_lots (
                drug_id, lot_number, stock_qty, initial_qty, cost_per_unit,
                expiry_date, location, qr_payload, created_at, updated_at, is_active
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
        """, (drug_id, init_lot, init_stock, init_stock, init_cost, init_exp, init_loc, lot_qr, lot_created_at, now))
        lot_id = cursor.lastrowid

        if received_at and init_stock > 0:
            cursor.execute("""
                INSERT INTO stock_in_logs (
                    drug_id, drug_code, drug_name, lot_number, lot_id, quantity,
                    balance_before, balance_after, cost_per_unit, total_cost,
                    supplier, expiry_date, received_by, notes, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                drug_id,
                code,
                data.get("name", "").strip(),
                init_lot,
                lot_id,
                init_stock,
                0,
                init_stock,
                init_cost,
                round(float(init_stock) * init_cost, 2),
                (data.get("supplier") or "องค์การเภสัชกรรม (GPO)").strip(),
                init_exp,
                (data.get("received_by") or "ผู้ดูแลระบบคลังยา").strip(),
                (data.get("notes") or "รับเข้าตอนเพิ่มรายการยา").strip(),
                received_at,
            ))
    conn.close()
    return get_drug_by_id(drug_id)

def update_drug(drug_id, data):
    """Update existing drug details and keep primary FEFO lot metadata synchronized."""
    conn = get_db()
    now = get_now_str()
    with conn:
        cur = conn.cursor()
        cur.execute("SELECT code FROM drugs WHERE id = ?", (drug_id,))
        code_row = cur.fetchone()
        drug_code = code_row["code"] if code_row else ""

        cur.execute("""
            UPDATE drugs SET
                name = COALESCE(?, name),
                generic_name = COALESCE(?, generic_name),
                category = COALESCE(?, category),
                dosage_form = COALESCE(?, dosage_form),
                strength = COALESCE(?, strength),
                stock_qty = COALESCE(?, stock_qty),
                unit = COALESCE(?, unit),
                min_threshold = COALESCE(?, min_threshold),
                price = COALESCE(?, price),
                cost = COALESCE(?, cost),
                expiry_date = COALESCE(?, expiry_date),
                lot_number = COALESCE(?, lot_number),
                location = COALESCE(?, location),
                image_url = COALESCE(?, image_url),
                instructions = COALESCE(?, instructions),
                updated_at = ?
            WHERE id = ?
        """, (
            data.get("name"),
            data.get("generic_name"),
            data.get("category"),
            data.get("dosage_form"),
            data.get("strength"),
            data.get("stock_qty"),
            data.get("unit"),
            data.get("min_threshold"),
            data.get("price"),
            data.get("cost"),
            data.get("expiry_date"),
            data.get("lot_number"),
            data.get("location"),
            data.get("image_url"),
            data.get("instructions"),
            now,
            drug_id
        ))

        pack_updates = {}
        if "packaging" in data:
            pack_updates["packaging"] = (data.get("packaging") or "").strip()
        if "pack_size" in data:
            pack_updates["pack_size"] = _norm_pack_size(data.get("pack_size"))
        if "pack_unit" in data:
            pack_updates["pack_unit"] = (data.get("pack_unit") or "กล่อง").strip() or "กล่อง"
        if "opening_fiscal_year" in data:
            pack_updates["opening_fiscal_year"] = str(data.get("opening_fiscal_year") or "").strip()
        if "default_dispense_mode" in data:
            dm = str(data.get("default_dispense_mode") or "").strip().lower()
            pack_updates["default_dispense_mode"] = dm if dm in ("pack", "unit") else ""
        if pack_updates:
            # the keys above are fixed column names, never user input
            cur.execute(f"UPDATE drugs SET {', '.join(k + ' = ?' for k in pack_updates)} WHERE id = ?",
                         (*pack_updates.values(), drug_id))

        # Keep primary lot synchronized ONLY when a single lot exists (avoid overwriting a multi-lot drug's separate batch cost/lot/expiry)
        if any(k in data for k in ("lot_number", "expiry_date", "cost", "location")):
            cur.execute("""
                SELECT * FROM drug_lots
                WHERE drug_id = ? AND is_active = 1
                ORDER BY CASE WHEN stock_qty > 0 THEN 0 ELSE 1 END,
                         CASE WHEN expiry_date IS NULL OR expiry_date = '' THEN 1 ELSE 0 END,
                         expiry_date ASC, id ASC
            """, (drug_id,))
            lots = cur.fetchall()
            if len(lots) == 1:
                primary = dict(lots[0])
                p_id = primary["id"]
                new_ln = primary["lot_number"]
                new_qr = primary.get("qr_payload") or ""
                if data.get("lot_number") is not None and str(data["lot_number"]).strip():
                    cand_ln = str(data["lot_number"]).strip()
                    cur.execute("SELECT id FROM drug_lots WHERE drug_id = ? AND lot_number = ? AND id != ?", (drug_id, cand_ln, p_id))
                    if not cur.fetchone():
                        new_ln = cand_ln
                        new_qr = f"{drug_code}#{cand_ln}" if drug_code else new_qr
                new_exp = primary["expiry_date"] if data.get("expiry_date") is None else str(data.get("expiry_date") or "").strip()
                new_cost = primary["cost_per_unit"] if data.get("cost") is None else float(data.get("cost") or 0.0)
                new_loc = primary["location"] if data.get("location") is None else str(data.get("location") or "").strip()
                cur.execute("""
                    UPDATE drug_lots
                    SET lot_number = ?, expiry_date = ?, cost_per_unit = ?, location = ?, qr_payload = ?, updated_at = ?
                    WHERE id = ?
                """, (new_ln, new_exp, new_cost, new_loc, new_qr, now, p_id))
                if data.get("stock_qty") is None:
                    sync_drug_master_fefo(drug_id, conn=conn)
    conn.close()
    return get_drug_by_id(drug_id)

def delete_drug(drug_id):
    """Delete drug and its lots while strictly preserving all audit history in dispensing_logs and stock_in_logs."""
    conn = get_db()
    with _db_write_lock:
        with conn:
            conn.execute("UPDATE stock_in_logs SET drug_id = NULL WHERE drug_id = ?", (drug_id,))
            conn.execute("UPDATE dispensing_logs SET drug_id = NULL WHERE drug_id = ?", (drug_id,))
            conn.execute("DELETE FROM drug_lots WHERE drug_id = ?", (drug_id,))
            conn.execute("DELETE FROM drugs WHERE id = ?", (drug_id,))
    conn.close()
    return True

# ─────────────────────────────────────────────────────────────
# Stock Dispensing & Deduction Flow (Atomic Transaction)
# ─────────────────────────────────────────────────────────────

def _adjust_drug_lots_delta_in_tx(cursor, drug_id, delta_qty, now_str):
    """Apply a positive or negative stock delta across active lots so sum(drug_lots) stays aligned with drugs.stock_qty."""
    if not drug_id or abs(float(delta_qty or 0)) <= 1e-9:
        return
    cursor.execute("SELECT COUNT(*) FROM drug_lots WHERE drug_id = ? AND is_active = 1", (drug_id,))
    if (cursor.fetchone()[0] or 0) == 0:
        return
    if delta_qty > 0:
        cursor.execute("""
            SELECT id FROM drug_lots
            WHERE drug_id = ? AND is_active = 1
            ORDER BY CASE WHEN expiry_date IS NULL OR expiry_date = '' THEN 1 ELSE 0 END, expiry_date ASC, id ASC
            LIMIT 1
        """, (drug_id,))
        r = cursor.fetchone()
        if r:
            cursor.execute("UPDATE drug_lots SET stock_qty = stock_qty + ?, updated_at = ? WHERE id = ?", (_clean_num(delta_qty), now_str, r[0]))
    else:
        rem = abs(float(delta_qty))
        cursor.execute("""
            SELECT id, stock_qty FROM drug_lots
            WHERE drug_id = ? AND is_active = 1 AND stock_qty > 0
            ORDER BY CASE WHEN expiry_date IS NULL OR expiry_date = '' THEN 1 ELSE 0 END, expiry_date ASC, id ASC
        """, (drug_id,))
        for r in cursor.fetchall():
            if rem <= 1e-9:
                break
            take = min(float(r[1]), rem)
            cursor.execute("UPDATE drug_lots SET stock_qty = MAX(0, stock_qty - ?), updated_at = ? WHERE id = ?", (_clean_num(take), now_str, r[0]))
            rem = round(rem - take, 6)


def _deduct_drug_lots_in_tx(cursor, drug_id, qty, now, lot_id=None):
    """Deduct qty from a specific lot or FEFO active lots inside an active transaction."""
    target_lot_id = None
    target_lot_number = ""
    allocations = []

    if lot_id:
        cursor.execute("SELECT * FROM drug_lots WHERE id = ? AND drug_id = ? AND is_active = 1", (int(lot_id), drug_id))
        lot_row = cursor.fetchone()
        if not lot_row:
            return None, None, None, f"ไม่พบข้อมูลล็อตยา #{lot_id} สำหรับยานี้"
        lot_dict = dict(lot_row)
        if float(lot_dict.get("stock_qty") or 0) + 1e-9 < qty:
            return None, None, None, ("LOT_INSUFFICIENT", lot_dict)
        q_clean = _clean_num(qty)
        cursor.execute("UPDATE drug_lots SET stock_qty = MAX(0, stock_qty - ?), updated_at = ? WHERE id = ?", (q_clean, now, lot_dict["id"]))
        target_lot_id = lot_dict["id"]
        target_lot_number = lot_dict["lot_number"]
        allocations.append({"lot_id": target_lot_id, "lot_number": target_lot_number, "qty": q_clean})
        return target_lot_id, target_lot_number, allocations, None

    cursor.execute("""
        SELECT * FROM drug_lots
        WHERE drug_id = ? AND is_active = 1 AND stock_qty > 0
        ORDER BY CASE WHEN expiry_date IS NULL OR expiry_date = '' THEN 1 ELSE 0 END, expiry_date ASC, id ASC
    """, (drug_id,))
    active_lots = [dict(r) for r in cursor.fetchall()]
    rem = float(qty)
    lot_names = []
    for al in active_lots:
        avail = float(al.get("stock_qty") or 0)
        if avail <= 0:
            continue
        take = min(avail, rem)
        take_clean = _clean_num(take)
        cursor.execute("UPDATE drug_lots SET stock_qty = stock_qty - ?, updated_at = ? WHERE id = ?", (take_clean, now, al["id"]))
        rem = round(rem - float(take_clean), 6)
        if target_lot_id is None:
            target_lot_id = al["id"]
        if al["lot_number"] and al["lot_number"] not in lot_names:
            lot_names.append(al["lot_number"])
        allocations.append({"lot_id": al["id"], "lot_number": al["lot_number"], "qty": take_clean})
        if rem <= 1e-9:
            break
    if active_lots and rem > 1e-9:
        return None, None, None, f"ยอดรวมในล็อตยาที่เปิดใช้งานไม่เพียงพอสำหรับการตัด {_clean_num(qty)} หน่วย"
    target_lot_number = ", ".join(lot_names)
    return target_lot_id, target_lot_number, allocations, None


def deduct_stock(drug_id_or_code, quantity, channel="WEB_MANUAL", dispensed_by="เจ้าหน้าที่", patient_name="", drive_file_id=None, drive_file_link=None, notes="", lot_id=None, created_at=None):
    """
    Atomically deduct stock from a drug and insert a dispensing log.
    Supports specific lot deduction or automatic FEFO deduction across active batches.
    Thread-safe and race-condition protected.
    Supports backdated dispensing (created_at).
    Returns: (success: bool, result_dict or error_message)
    """
    try:
        qty_num = float(quantity)
        if not math.isfinite(qty_num) or qty_num <= 0:
            return False, "จำนวนที่ตัดต้องมากกว่า 0"
        qty = int(qty_num) if qty_num.is_integer() else qty_num
    except (ValueError, TypeError):
        return False, "จำนวนที่ตัดต้องเป็นตัวเลขมากกว่า 0"

    qty_int = qty  # used in the result payload / price calculation below

    with _db_write_lock:
        conn = get_db()
        cursor = conn.cursor()
        now = get_now_str()
        log_created_at = _normalize_timestamp(created_at, now) if (created_at and str(created_at).strip()) else now

        try:
            with conn:
                # 1. Fetch drug details and validate stock BEFORE mutating any lot rows
                if isinstance(drug_id_or_code, int) or (isinstance(drug_id_or_code, str) and str(drug_id_or_code).isdigit()):
                    cursor.execute("SELECT * FROM drugs WHERE id = ?", (int(drug_id_or_code),))
                else:
                    cursor.execute("SELECT * FROM drugs WHERE UPPER(code) = UPPER(?) OR LOWER(name) = LOWER(?)", (str(drug_id_or_code).strip(), str(drug_id_or_code).strip()))

                row = cursor.fetchone()
                if not row:
                    conn.rollback()
                    return False, f"ไม่พบข้อมูลยา: {drug_id_or_code}"

                drug = dict(row)
                drug_id = drug["id"]
                cur_master_stock = _clean_num(drug.get("stock_qty") or 0)
                if float(cur_master_stock) < float(qty):
                    conn.rollback()
                    return False, f"สต็อกไม่เพียงพอ! มียา '{drug['name']}' เหลืออยู่เพียง {cur_master_stock} {drug['unit']} (ต้องการตัด {qty} {drug['unit']})"

                # 2. Check & deduct lot stock (rolled back cleanly if anything below fails)
                target_lot_id, target_lot_number, allocations, lot_err = _deduct_drug_lots_in_tx(
                    cursor, drug_id, qty, now, lot_id=lot_id
                )
                if lot_err:
                    conn.rollback()
                    if isinstance(lot_err, tuple) and lot_err[0] == "LOT_INSUFFICIENT":
                        ld = lot_err[1]
                        return False, f"ล็อต '{ld['lot_number']}' มียาคงเหลือเพียง {ld['stock_qty']} {drug['unit']} (ไม่พอตัด {qty} {drug['unit']})"
                    return False, lot_err

                # 3. Atomic decrement from master drugs table
                cursor.execute("""
                    UPDATE drugs 
                    SET stock_qty = stock_qty - ?, updated_at = ? 
                    WHERE id = ? AND stock_qty >= ?
                    RETURNING stock_qty, (stock_qty + ?) AS balance_before
                """, (qty, now, drug_id, qty, qty))

                update_row = cursor.fetchone()
                if not update_row:
                    conn.rollback()
                    cursor.execute("SELECT stock_qty FROM drugs WHERE id = ?", (drug_id,))
                    cur_row = cursor.fetchone()
                    cur_stock = cur_row[0] if cur_row else 0
                    return False, f"สต็อกไม่เพียงพอ! มียา '{drug['name']}' เหลืออยู่เพียง {cur_stock} {drug['unit']} (ต้องการตัด {qty} {drug['unit']})"

                current_stock = _clean_num(update_row[1])

                # Sync master FEFO expiry, lot_number and read final post-sync stock
                sync_drug_master_fefo(drug_id, conn=conn)
                cursor.execute("SELECT stock_qty FROM drugs WHERE id = ?", (drug_id,))
                post_row = cursor.fetchone()
                new_stock = _clean_num(post_row[0] if post_row else update_row[0])

                alloc_json = json.dumps(allocations, ensure_ascii=False) if allocations else ""

                # 4. Insert dispensing log
                cursor.execute("""
                    INSERT INTO dispensing_logs (
                        drug_id, drug_code, drug_name, lot_id, lot_number, lot_allocations, quantity,
                        balance_before, balance_after, channel,
                        dispensed_by, patient_name, drive_file_id,
                        drive_file_link, notes, synced_to_sheet, created_at, unit_price, unit_cost
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?)
                """, (
                    drug["id"],
                    drug["code"],
                    drug["name"],
                    target_lot_id,
                    target_lot_number,
                    alloc_json,
                    qty,
                    current_stock,
                    new_stock,
                    channel,
                    dispensed_by,
                    patient_name,
                    drive_file_id,
                    drive_file_link,
                    notes,
                    log_created_at,
                    float(drug.get("price") or 0.0),
                    float(drug.get("cost") or 0.0)
                ))
                log_id = cursor.lastrowid

                # Chronological balance recalculation only needed when backdated before later events
                if _has_later_events_in_tx(cursor, drug["id"], log_created_at):
                    _recompute_drug_log_balances_in_tx(cursor, drug["id"])
                    cursor.execute("SELECT balance_before, balance_after FROM dispensing_logs WHERE id = ?", (log_id,))
                    bal_row = cursor.fetchone()
                    bal_before = _clean_num(bal_row[0]) if bal_row else current_stock
                    bal_after = _clean_num(bal_row[1]) if bal_row else new_stock
                else:
                    bal_before = current_stock
                    bal_after = new_stock

                drug_price = float(drug.get("price") or 0.0)
                drug_cost = float(drug.get("cost") or 0.0)
                dispensed_total_price = qty_int * drug_price

                result = {
                    "log_id": log_id,
                    "drug_id": drug["id"],
                    "drug_code": drug["code"],
                    "drug_name": drug["name"],
                    "lot_id": target_lot_id,
                    "lot_number": target_lot_number,
                    "lot_allocations": allocations,
                    "quantity": qty_int,
                    "unit": drug["unit"],
                    "price": drug_price,
                    "cost": drug_cost,
                    "total_price": dispensed_total_price,
                    "total_price_formatted": f"฿{dispensed_total_price:,.2f}",
                    "balance_before": bal_before,
                    "balance_after": bal_after,
                    "min_threshold": drug["min_threshold"],
                    "is_low_stock": new_stock <= drug["min_threshold"],
                    "channel": channel,
                    "dispensed_by": dispensed_by,
                    "patient_name": patient_name,
                    "notes": notes,
                    "location": drug.get("location", "-"),
                    "category": drug.get("category", "-"),
                    "image_url": drug.get("image_url", ""),
                    "created_at": log_created_at,
                    "drive_file_link": drive_file_link
                }
                return True, result
        except Exception as e:
            conn.rollback()
            return False, f"เกิดข้อผิดพลาดในการตัดสต็อก: {str(e)}"
        finally:
            conn.close()


def deduct_stock_batch(items, channel="WEB_RX_CART", dispensed_by="เจ้าหน้าที่", patient_name="", requester_dept="", notes="", created_at=None):
    """
    Atomically deduct stock for multiple drugs in a single prescription / requisition batch.
    items: list of dicts: [{"drug_id": int/str, "quantity": int, "lot_id": int (optional), "notes": str (optional)}]
    If ANY drug has insufficient stock or is invalid, the entire transaction rolls back cleanly.
    Supports backdated dispensing (created_at).
    Returns: (success: bool, result_dict or error_message)
    """
    if not items or not isinstance(items, list):
        return False, "ไม่มีรายการยาในใบสั่งยา (กรุณาเลือกยาอย่างน้อย 1 รายการ)"

    # Validate each item structure & positive quantities
    cleaned_items = []
    for idx, item in enumerate(items, start=1):
        drug_ref = item.get("drug_id") or item.get("code") or item.get("drug_code")
        if not drug_ref:
            return False, f"รายการที่ {idx}: ไม่ได้ระบุรหัสยา"
        try:
            qty_val = float(item.get("quantity", 0))
            if not math.isfinite(qty_val) or qty_val <= 0:
                return False, f"รายการที่ {idx}: จำนวนที่ตัดต้องมากกว่า 0"
            item_qty = int(qty_val) if qty_val.is_integer() else qty_val
        except (ValueError, TypeError):
            return False, f"รายการที่ {idx}: จำนวนที่ตัดต้องเป็นตัวเลขมากกว่า 0"

        cleaned_items.append({
            "drug_ref": drug_ref,
            "quantity": item_qty,
            "lot_id": item.get("lot_id"),
            "notes": str(item.get("notes") or "").strip()
        })

    with _db_write_lock:
        conn = get_db()
        cursor = conn.cursor()
        now = get_now_str()
        log_created_at = _normalize_timestamp(created_at, now) if (created_at and str(created_at).strip()) else now
        batch_id = f"RX-{datetime.now(BANGKOK_TZ).strftime('%Y%m%d%H%M%S')}-{secrets.token_hex(2).upper()}"

        try:
            with conn:
                # 1. Pre-validate all drugs by canonical drug_id so mixed id/code references aggregate together
                resolved_drugs = {}
                demand_by_id = {}
                for it in cleaned_items:
                    ref_key = str(it["drug_ref"])
                    if ref_key not in resolved_drugs:
                        if ref_key.isdigit():
                            cursor.execute("SELECT * FROM drugs WHERE id = ?", (int(ref_key),))
                        else:
                            cursor.execute("SELECT * FROM drugs WHERE UPPER(code) = UPPER(?) OR LOWER(name) = LOWER(?)", (ref_key.strip(), ref_key.strip()))
                        row = cursor.fetchone()
                        if not row:
                            conn.rollback()
                            return False, f"ไม่พบข้อมูลยาในระบบ: {it['drug_ref']}"
                        resolved_drugs[ref_key] = dict(row)
                    did = resolved_drugs[ref_key]["id"]
                    demand_by_id[did] = round(demand_by_id.get(did, 0.0) + float(it["quantity"]), 6)

                drugs_by_id = {d["id"]: d for d in resolved_drugs.values()}
                for did, total_needed in demand_by_id.items():
                    drug_dict = drugs_by_id[did]
                    cur_stock_val = float(drug_dict.get("stock_qty") or 0.0)
                    cur_stock = int(cur_stock_val) if cur_stock_val.is_integer() else cur_stock_val
                    if cur_stock + 1e-9 < total_needed:
                        conn.rollback()
                        return False, f"สต็อกไม่เพียงพอ! ยา '{drug_dict['name']}' ในคลังมี {cur_stock} {drug_dict['unit']} (ใบสั่งยานี้ต้องการรวม {_clean_num(total_needed)} {drug_dict['unit']})"

                # 2. Perform atomic deductions & insert dispensing logs
                dispensed_results = []
                total_batch_price = 0.0
                total_batch_qty = 0

                for it in cleaned_items:
                    drug_dict = resolved_drugs[str(it["drug_ref"])]
                    d_id = drug_dict["id"]
                    q = it["quantity"]
                    item_note = it["notes"] or notes
                    item_lot_id = it.get("lot_id")

                    use_lot_id = int(item_lot_id) if item_lot_id else None
                    target_lot_id, target_lot_number, allocations, lot_err = _deduct_drug_lots_in_tx(
                        cursor, d_id, q, now, lot_id=use_lot_id
                    )
                    if lot_err:
                        conn.rollback()
                        if isinstance(lot_err, tuple) and lot_err[0] == "LOT_INSUFFICIENT":
                            ld = lot_err[1]
                            return False, f"ล็อต '{ld['lot_number']}' มียาคงเหลือเพียง {ld['stock_qty']} {drug_dict['unit']} (ไม่พอตัด {q} {drug_dict['unit']})"
                        return False, str(lot_err)

                    cursor.execute("""
                        UPDATE drugs
                        SET stock_qty = stock_qty - ?, updated_at = ?
                        WHERE id = ? AND stock_qty >= ?
                        RETURNING stock_qty, (stock_qty + ?) AS balance_before
                    """, (q, now, d_id, q, q))

                    update_row = cursor.fetchone()
                    if not update_row:
                        conn.rollback()
                        return False, f"เกิดข้อผิดพลาดในการตัดสต็อกยา '{drug_dict['name']}' (สต็อกอาจถูกตัดจากจุดอื่นก่อนหน้า)"

                    current_stock = _clean_num(update_row[1])

                    # Sync master FEFO and read final stock_qty
                    sync_drug_master_fefo(d_id, conn=conn)
                    cursor.execute("SELECT stock_qty FROM drugs WHERE id = ?", (d_id,))
                    post_row = cursor.fetchone()
                    new_stock = _clean_num(post_row[0] if post_row else update_row[0])

                    alloc_json = json.dumps(allocations, ensure_ascii=False) if allocations else ""

                    cursor.execute("""
                        INSERT INTO dispensing_logs (
                            drug_id, drug_code, drug_name, lot_id, lot_number, lot_allocations, quantity,
                            balance_before, balance_after, channel,
                            dispensed_by, patient_name, drive_file_id,
                            drive_file_link, notes, synced_to_sheet, created_at, batch_id, requester_dept, unit_price, unit_cost
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?, 0, ?, ?, ?, ?, ?)
                    """, (
                        d_id,
                        drug_dict["code"],
                        drug_dict["name"],
                        target_lot_id,
                        target_lot_number,
                        alloc_json,
                        q,
                        current_stock,
                        new_stock,
                        channel,
                        dispensed_by,
                        patient_name,
                        item_note,
                        log_created_at,
                        batch_id,
                        requester_dept,
                        float(drug_dict.get("price") or 0.0),
                        float(drug_dict.get("cost") or 0.0)
                    ))
                    log_id = cursor.lastrowid

                    d_price = float(drug_dict.get("price") or 0.0)
                    d_cost = float(drug_dict.get("cost") or 0.0)
                    subtotal = q * d_price
                    total_batch_price += subtotal
                    total_batch_qty += q

                    dispensed_results.append({
                        "log_id": log_id,
                        "drug_id": d_id,
                        "drug_code": drug_dict["code"],
                        "drug_name": drug_dict["name"],
                        "generic_name": drug_dict.get("generic_name", ""),
                        "category": drug_dict.get("category", "ทั่วไป"),
                        "lot_id": target_lot_id,
                        "lot_number": target_lot_number,
                        "lot_allocations": allocations,
                        "quantity": q,
                        "unit": drug_dict["unit"],
                        "price": d_price,
                        "cost": d_cost,
                        "subtotal": subtotal,
                        "subtotal_formatted": f"฿{subtotal:,.2f}",
                        "balance_before": current_stock,
                        "balance_after": new_stock,
                        "is_low_stock": new_stock <= drug_dict.get("min_threshold", 10),
                        "notes": item_note,
                        "batch_id": batch_id,
                        "created_at": log_created_at
                    })

                recomputed_ids = set()
                for recompute_did in list(dict.fromkeys(r["drug_id"] for r in dispensed_results)):
                    if _has_later_events_in_tx(cursor, recompute_did, log_created_at):
                        _recompute_drug_log_balances_in_tx(cursor, recompute_did)
                        recomputed_ids.add(recompute_did)
                for res_item in dispensed_results:
                    if res_item["drug_id"] in recomputed_ids:
                        cursor.execute("SELECT balance_before, balance_after FROM dispensing_logs WHERE id = ?", (res_item["log_id"],))
                        b_row = cursor.fetchone()
                        if b_row:
                            res_item["balance_before"] = _clean_num(b_row[0])
                            res_item["balance_after"] = _clean_num(b_row[1])

                summary = {
                    "batch_id": batch_id,
                    "total_items": len(dispensed_results),
                    "total_qty": _clean_num(total_batch_qty),
                    "total_price": total_batch_price,
                    "total_price_formatted": f"฿{total_batch_price:,.2f}",
                    "patient_name": patient_name,
                    "requester_dept": requester_dept,
                    "dispensed_by": dispensed_by,
                    "notes": notes,
                    "items": dispensed_results,
                    "log_ids": [r["log_id"] for r in dispensed_results],
                    "created_at": log_created_at,
                    "requisition_url": f"/api/dispense/requisition/batch/{batch_id}"
                }
                return True, summary
        except Exception as e:
            conn.rollback()
            return False, f"เกิดข้อผิดพลาดในการตัดสต็อกแบบกลุ่ม: {str(e)}"
        finally:
            conn.close()


def get_dispensing_logs_by_batch(batch_id):
    """Retrieve all dispensing logs associated with a single prescription batch_id."""
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT 
            dispensing_logs.*,
            COALESCE(drugs.image_url, '') AS image_url,
            COALESCE(drugs.unit, 'หน่วย') AS unit,
            COALESCE(drugs.category, '-') AS category,
            COALESCE(drugs.generic_name, '') AS generic_name,
            COALESCE(dispensing_logs.unit_price, drugs.price, 0.0) AS price,
            COALESCE(dispensing_logs.unit_cost, drugs.cost, 0.0) AS cost,
            COALESCE(drugs.instructions, '') AS instructions
        FROM dispensing_logs
        LEFT JOIN drugs ON dispensing_logs.drug_id = drugs.id
        WHERE dispensing_logs.batch_id = ?
        ORDER BY dispensing_logs.id ASC
    """, (str(batch_id).strip(),))
    rows = [dict(r) for r in cursor.fetchall()]
    conn.close()
    return rows

# ─────────────────────────────────────────────────────────────
# Dispensing Logs & Analytics
# ─────────────────────────────────────────────────────────────

def get_dispensing_logs(limit=100, drug_id=None, date_filter=None, channel_filter=None, start_date=None, end_date=None):
    """Retrieve dispensing history with filters and drug image/details."""
    conn = get_db()
    cursor = conn.cursor()
    query = """
        SELECT 
            dispensing_logs.*,
            COALESCE(drugs.image_url, '') AS image_url,
            COALESCE(drugs.unit, 'หน่วย') AS unit,
            COALESCE(drugs.category, '-') AS category,
            COALESCE(drugs.generic_name, '') AS generic_name,
            COALESCE(dispensing_logs.unit_price, drugs.price, 0) AS price,
            COALESCE(dispensing_logs.unit_cost, drugs.cost, 0) AS cost
        FROM dispensing_logs
        LEFT JOIN drugs ON dispensing_logs.drug_id = drugs.id
        WHERE 1=1
    """
    params = []

    if drug_id:
        query += " AND dispensing_logs.drug_id = ?"
        params.append(drug_id)

    start_date = normalize_ymd(start_date)
    end_date = normalize_ymd(end_date)
    date_filter = normalize_ymd(date_filter) or date_filter

    if start_date and end_date:
        query += " AND dispensing_logs.created_at >= ? AND dispensing_logs.created_at <= ?"
        params.append(f"{start_date} 00:00:00")
        params.append(f"{end_date} 23:59:59")
    elif start_date:
        query += " AND dispensing_logs.created_at >= ?"
        params.append(f"{start_date} 00:00:00")
    elif end_date:
        query += " AND dispensing_logs.created_at <= ?"
        params.append(f"{end_date} 23:59:59")
    elif date_filter:
        query += " AND dispensing_logs.created_at LIKE ?"
        params.append(f"{date_filter}%")

    if channel_filter and channel_filter != "all":
        cf = str(channel_filter).strip().upper()
        if cf in ("QR", "QR_SCAN", "SCANNER", "BARCODE", "BARCODE_SCAN"):
            query += " AND (UPPER(dispensing_logs.channel) LIKE '%QR%' OR UPPER(dispensing_logs.channel) LIKE '%SCAN%' OR UPPER(dispensing_logs.channel) LIKE '%BARCODE%')"
        elif cf in ("LINE", "LINE_BOT", "LINE_TEXT", "LINE_OCR"):
            query += " AND UPPER(dispensing_logs.channel) LIKE 'LINE%'"
        elif cf == "WEB":
            query += " AND UPPER(dispensing_logs.channel) LIKE 'WEB%'"
        elif cf == "WEB_MANUAL":
            query += " AND UPPER(dispensing_logs.channel) = 'WEB_MANUAL'"
        elif cf == "WEB_RX_CART":
            query += " AND UPPER(dispensing_logs.channel) = 'WEB_RX_CART'"
        else:
            query += " AND UPPER(dispensing_logs.channel) = ?"
            params.append(cf)

    query += " ORDER BY dispensing_logs.created_at DESC, dispensing_logs.id DESC LIMIT ?"
    params.append(limit)

    cursor.execute(query, params)
    rows = [dict(row) for row in cursor.fetchall()]
    conn.close()
    return rows

def get_dispensing_log_by_id(log_id):
    """Retrieve a single dispensing log with full drug details by its ID."""
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT 
            dispensing_logs.*,
            COALESCE(drugs.image_url, '') AS image_url,
            COALESCE(drugs.unit, 'หน่วย') AS unit,
            COALESCE(drugs.category, '-') AS category,
            COALESCE(drugs.generic_name, '') AS generic_name,
            COALESCE(drugs.location, 'ตู้ยาคลินิก') AS location,
            drugs.pack_size AS pack_size,
            COALESCE(drugs.pack_unit, 'กล่อง') AS pack_unit,
            COALESCE(drugs.default_dispense_mode, '') AS default_dispense_mode,
            COALESCE(dispensing_logs.unit_price, drugs.price, 0) AS price,
            COALESCE(dispensing_logs.unit_cost, drugs.cost, 0) AS cost
        FROM dispensing_logs
        LEFT JOIN drugs ON dispensing_logs.drug_id = drugs.id
        WHERE dispensing_logs.id = ?
    """, (log_id,))
    row = cursor.fetchone()
    conn.close()
    return dict(row) if row else None

def _parse_lot_allocations(log_dict):
    """Return list of {'lot_id', 'lot_number', 'qty'} from lot_allocations JSON or legacy lot_id."""
    raw = log_dict.get("lot_allocations") or ""
    if raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list) and parsed:
                return [
                    {
                        "lot_id": a["lot_id"],
                        "lot_number": a.get("lot_number") or "",
                        "qty": _clean_num(a.get("qty") or 0),
                    }
                    for a in parsed if a.get("lot_id") is not None and float(a.get("qty") or 0) > 0
                ]
        except (ValueError, TypeError, KeyError):
            pass
    if log_dict.get("lot_id"):
        return [{
            "lot_id": log_dict["lot_id"],
            "lot_number": log_dict.get("lot_number") or "",
            "qty": _clean_num(log_dict.get("quantity") or 0),
        }]
    return []


def void_dispensing_log(log_id, reason="ยกเลิกรายการจ่ายยา", voided_by="เจ้าหน้าที่"):
    """
    Atomically cancel/void a dispensing log, restore drug stock across lots, and mark the log as voided.
    Returns: (success: bool, result_dict or error_message)
    """
    with _db_write_lock:
        conn = get_db()
        cursor = conn.cursor()
        now = get_now_str()

        try:
            with conn:
                cursor.execute("SELECT * FROM dispensing_logs WHERE id = ?", (log_id,))
                row = cursor.fetchone()
                if not row:
                    conn.rollback()
                    return False, f"ไม่พบรายการจ่ายยา ID #{log_id}"

                log = dict(row)
                if log.get("is_voided"):
                    conn.rollback()
                    return False, f"รายการจ่ายยา ID #{log_id} ถูกยกเลิกไปแล้วเมื่อ {log.get('voided_at')}"

                drug_id = log.get("drug_id")
                qty = log.get("quantity") or 0
                allocs = _parse_lot_allocations(log)

                # 1. Restore stock to original drug lots & master if drug still exists
                new_stock = None
                restored_qty = 0.0
                for alloc in allocs:
                    cursor.execute(
                        "UPDATE drug_lots SET stock_qty = stock_qty + ?, updated_at = ? WHERE id = ? AND is_active = 1",
                        (alloc["qty"], now, alloc["lot_id"])
                    )
                    if cursor.rowcount > 0:
                        restored_qty += float(alloc["qty"] or 0)
                if drug_id and float(qty) - restored_qty > 1e-9:
                    _adjust_drug_lots_delta_in_tx(cursor, drug_id, float(qty) - restored_qty, now)

                if drug_id:
                    cursor.execute("""
                        UPDATE drugs 
                        SET stock_qty = stock_qty + ?, updated_at = ?
                        WHERE id = ?
                        RETURNING stock_qty
                    """, (qty, now, drug_id))
                    drug_res = cursor.fetchone()
                    sync_drug_master_fefo(drug_id, conn=conn)
                    cursor.execute("SELECT stock_qty FROM drugs WHERE id = ?", (drug_id,))
                    post_res = cursor.fetchone()
                    if post_res:
                        new_stock = _clean_num(post_res[0])
                    elif drug_res:
                        new_stock = _clean_num(drug_res[0])

                # 2. Mark log as voided
                cursor.execute("""
                    UPDATE dispensing_logs 
                    SET is_voided = 1, void_reason = ?, voided_by = ?, voided_at = ?
                    WHERE id = ?
                """, (reason.strip(), voided_by.strip(), now, log_id))

                if drug_id:
                    _recompute_drug_log_balances_in_tx(cursor, drug_id)

                return True, {
                    "log_id": log_id,
                    "drug_id": drug_id,
                    "drug_name": log.get("drug_name"),
                    "quantity_restored": qty,
                    "new_stock": new_stock,
                    "voided_by": voided_by,
                    "void_reason": reason,
                    "voided_at": now
                }
        except Exception as e:
            conn.rollback()
            return False, f"เกิดข้อผิดพลาดในการยกเลิกรายการจ่าย: {str(e)}"
        finally:
            conn.close()


def update_dispensing_log(log_id, quantity=None, patient_name=None, dispensed_by=None,
                          notes=None, created_at=None, channel=None):
    """
    Update an existing dispensing log retrospectively.
    If quantity changed, adjusts drug stock and lot allocations accurately across FEFO lots:
    - If new_qty > old_qty: deducts additional stock from existing/FEFO lots.
    - If new_qty < old_qty: restores returned stock back into original lots cleanly.
    """
    with _db_write_lock:
        conn = get_db()
        cursor = conn.cursor()
        now_str = get_now_str()
        try:
            with conn:
                cursor.execute("SELECT * FROM dispensing_logs WHERE id = ?", (log_id,))
                row = cursor.fetchone()
                if not row:
                    conn.rollback()
                    return False, f"ไม่พบรายการจ่ายยารหัส #{log_id}"
                old_log = dict(row)
                if old_log.get("is_voided"):
                    conn.rollback()
                    return False, "ไม่สามารถแก้ไขรายการจ่ายยาที่ถูกยกเลิกไปแล้วได้"
                
                drug_id = old_log.get("drug_id")
                lot_id = old_log.get("lot_id")
                allocs = _parse_lot_allocations(old_log)

                new_qty = old_log["quantity"]
                if quantity is not None:
                    try:
                        q_val = float(quantity)
                        if q_val <= 0:
                            conn.rollback()
                            return False, "จำนวนที่ตัดจ่ายต้องมากกว่า 0"
                        new_qty = int(q_val) if q_val.is_integer() else q_val
                    except (ValueError, TypeError):
                        conn.rollback()
                        return False, "จำนวนที่ตัดจ่ายต้องเป็นตัวเลขมากกว่า 0"

                qty_diff = round(float(new_qty) - float(old_log["quantity"]), 6)

                if abs(qty_diff) > 1e-9 and drug_id:
                    cursor.execute("SELECT stock_qty, name, unit FROM drugs WHERE id = ?", (drug_id,))
                    d_row = cursor.fetchone()
                    if d_row:
                        cur_stock = float(d_row[0] or 0.0)
                        if qty_diff > 0 and cur_stock + 1e-9 < qty_diff:
                            conn.rollback()
                            unit_label = d_row[2] or "หน่วย"
                            return False, f"สต็อกคงเหลือไม่เพียงพอสำหรับการปรับเพิ่ม! ยา '{d_row[1]}' เหลือในคลัง {_clean_num(cur_stock)} {unit_label} (ต้องการตัดเพิ่ม {_clean_num(qty_diff)} {unit_label})"

                        if qty_diff > 0:
                            rem = qty_diff
                            preferred_lot_id = allocs[-1]["lot_id"] if allocs else lot_id
                            if preferred_lot_id:
                                cursor.execute("SELECT id, lot_number, stock_qty FROM drug_lots WHERE id = ? AND is_active = 1 AND stock_qty > 0", (preferred_lot_id,))
                                pl_row = cursor.fetchone()
                                if pl_row:
                                    take = min(float(pl_row["stock_qty"]), rem)
                                    take_clean = _clean_num(take)
                                    cursor.execute("UPDATE drug_lots SET stock_qty = stock_qty - ?, updated_at = ? WHERE id = ?", (take_clean, now_str, pl_row["id"]))
                                    rem = round(rem - float(take_clean), 6)
                                    hit = next((a for a in allocs if a["lot_id"] == pl_row["id"]), None)
                                    if hit:
                                        hit["qty"] = _clean_num(float(hit["qty"]) + float(take_clean))
                                    else:
                                        allocs.append({"lot_id": pl_row["id"], "lot_number": pl_row["lot_number"], "qty": take_clean})
                            if rem > 1e-9:
                                _, _, extra_allocs, lot_err = _deduct_drug_lots_in_tx(cursor, drug_id, rem, now_str, lot_id=None)
                                if lot_err:
                                    conn.rollback()
                                    return False, str(lot_err[1] if isinstance(lot_err, tuple) else lot_err)
                                for ea in (extra_allocs or []):
                                    hit = next((a for a in allocs if a["lot_id"] == ea["lot_id"]), None)
                                    if hit:
                                        hit["qty"] = _clean_num(float(hit["qty"]) + float(ea["qty"]))
                                    else:
                                        allocs.append(ea)
                        else:
                            restore_rem = abs(qty_diff)
                            for a in reversed(allocs):
                                if restore_rem <= 1e-9:
                                    break
                                take_back = min(float(a["qty"]), restore_rem)
                                take_back_clean = _clean_num(take_back)
                                cursor.execute("UPDATE drug_lots SET stock_qty = stock_qty + ?, updated_at = ? WHERE id = ? AND is_active = 1", (take_back_clean, now_str, a["lot_id"]))
                                if cursor.rowcount > 0:
                                    a["qty"] = _clean_num(float(a["qty"]) - float(take_back_clean))
                                    restore_rem = round(restore_rem - float(take_back_clean), 6)
                            allocs = [a for a in allocs if float(a.get("qty") or 0) > 1e-9]
                            if restore_rem > 1e-9:
                                _adjust_drug_lots_delta_in_tx(cursor, drug_id, restore_rem, now_str)

                        cursor.execute("""
                            UPDATE drugs 
                            SET stock_qty = stock_qty - ?, updated_at = ?
                            WHERE id = ?
                        """, (_clean_num(qty_diff), now_str, drug_id))

                        sync_drug_master_fefo(drug_id, conn=conn)

                new_lot_id = allocs[0]["lot_id"] if allocs else lot_id
                new_lot_names = list(dict.fromkeys(a["lot_number"] for a in allocs if a.get("lot_number")))
                new_lot_number = ", ".join(new_lot_names) if new_lot_names else (old_log.get("lot_number") or "")
                new_alloc_json = json.dumps(allocs, ensure_ascii=False) if allocs else ""

                new_patient = old_log["patient_name"] if patient_name is None else str(patient_name).strip()
                new_dispensed_by = old_log["dispensed_by"] if dispensed_by is None else str(dispensed_by).strip()
                new_notes = old_log["notes"] if notes is None else str(notes).strip()
                new_channel = old_log["channel"] if channel is None else str(channel).strip()
                new_created_at = old_log["created_at"] if created_at is None else str(created_at).strip()

                if new_created_at:
                    new_created_at = _normalize_timestamp(new_created_at, now_str)

                new_balance_after = _clean_num(old_log["balance_before"] - new_qty)

                cursor.execute("""
                    UPDATE dispensing_logs
                    SET quantity = ?,
                        lot_id = ?,
                        lot_number = ?,
                        lot_allocations = ?,
                        patient_name = ?,
                        dispensed_by = ?,
                        notes = ?,
                        channel = ?,
                        created_at = ?,
                        balance_after = ?
                    WHERE id = ?
                """, (
                    new_qty,
                    new_lot_id,
                    new_lot_number,
                    new_alloc_json,
                    new_patient,
                    new_dispensed_by,
                    new_notes,
                    new_channel,
                    new_created_at,
                    new_balance_after,
                    log_id
                ))

                if drug_id:
                    _recompute_drug_log_balances_in_tx(cursor, drug_id)

                cursor.execute("SELECT * FROM dispensing_logs WHERE id = ?", (log_id,))
                updated_row = cursor.fetchone()
                return True, dict(updated_row) if updated_row else {}
        except Exception as e:
            conn.rollback()
            return False, f"เกิดข้อผิดพลาดในการแก้ไขรายการจ่าย: {str(e)}"
        finally:
            conn.close()

def mark_dispensing_log_synced(log_id):
    """Mark a dispensing log as successfully synced to Google Sheets."""
    try:
        conn = get_db()
        with conn:
            conn.execute("UPDATE dispensing_logs SET synced_to_sheet = 1 WHERE id = ?", (log_id,))
        conn.close()
        return True
    except Exception:
        return False

def get_dashboard_stats():
    """Summary metrics for the clinical dashboard including monetary valuations."""
    conn = get_db()
    cursor = conn.cursor()

    cursor.execute("""
        SELECT 
            COUNT(*) as total_drugs,
            COALESCE(SUM(stock_qty), 0) as total_units,
            COALESCE(SUM(stock_qty * COALESCE(price, 0)), 0.0) as total_inventory_value,
            COALESCE(SUM(stock_qty * COALESCE(cost, 0)), 0.0) as total_inventory_cost
        FROM drugs
    """)
    val_row = cursor.fetchone()
    total_drugs = val_row["total_drugs"] or 0
    total_units = val_row["total_units"] or 0
    total_inventory_value = round(val_row["total_inventory_value"] or 0.0, 2)
    total_inventory_cost = round(val_row["total_inventory_cost"] or 0.0, 2)

    cursor.execute("SELECT COUNT(*) FROM drugs WHERE stock_qty <= min_threshold")
    low_stock_count = cursor.fetchone()[0]

    # Today's dispensing count, units & total value
    today_str = datetime.now(BANGKOK_TZ).strftime("%Y-%m-%d")
    cursor.execute("""
        SELECT 
            COUNT(*), 
            COALESCE(SUM(dispensing_logs.quantity), 0),
            COALESCE(SUM(dispensing_logs.quantity * COALESCE(dispensing_logs.unit_price, drugs.price, 0)), 0.0)
        FROM dispensing_logs
        LEFT JOIN drugs ON dispensing_logs.drug_id = drugs.id
        WHERE dispensing_logs.created_at LIKE ? AND (dispensing_logs.is_voided IS NULL OR dispensing_logs.is_voided = 0)
    """, (f"{today_str}%",))
    disp_count_row = cursor.fetchone()
    today_dispense_count = disp_count_row[0] or 0
    today_units_dispensed = disp_count_row[1] or 0
    today_dispensed_value = round(disp_count_row[2] or 0.0, 2)

    conn.close()

    # Expiring soon (within 60 days or already expired)
    expiring_drugs = get_expiring_drugs(days=60)
    expiring_soon_count = len(expiring_drugs)

    return {
        "total_drugs": total_drugs,
        "total_units": total_units,
        "total_inventory_value": total_inventory_value,
        "total_inventory_value_formatted": f"฿{total_inventory_value:,.2f}",
        "total_inventory_cost": total_inventory_cost,
        "total_inventory_cost_formatted": f"฿{total_inventory_cost:,.2f}",
        "low_stock_count": low_stock_count,
        "today_dispense_count": today_dispense_count,
        "today_units_dispensed": today_units_dispensed,
        "today_dispensed_value": today_dispensed_value,
        "today_dispensed_value_formatted": f"฿{today_dispensed_value:,.2f}",
        "expiring_soon_count": expiring_soon_count,
        "expiring_items": expiring_drugs[:5]
    }

# ─────────────────────────────────────────────────────────────
# Stock In / Receiving & Lot Management Flow
# ─────────────────────────────────────────────────────────────

def stock_in(drug_id_or_code, quantity, lot_number="", cost_per_unit=None, expiry_date=None, supplier="องค์การเภสัชกรรม (GPO)", received_by="เภสัชกร/เจ้าหน้าที่", notes="", created_at=None):
    """
    Atomically add received stock into inventory and record a Stock In log.
    Thread-safe and race-condition protected.
    Updates lot_number, expiry_date, cost, and stock_qty on the drug record.
    Returns: (success: bool, result_dict or error_message)
    """
    try:
        qty_num = float(quantity)
        if not math.isfinite(qty_num) or qty_num <= 0:
            return False, "จำนวนที่รับเข้าต้องมากกว่า 0"
        qty = int(qty_num) if qty_num.is_integer() else qty_num
    except (ValueError, TypeError):
        return False, "จำนวนที่รับเข้าต้องเป็นตัวเลขมากกว่า 0"

    qty_int = qty  # used in the result payload below

    with _db_write_lock:
        conn = get_db()
        cursor = conn.cursor()
        now = get_now_str()
        log_created_at = _normalize_timestamp(created_at, now) if (created_at and str(created_at).strip()) else now

        try:
            with conn:
                # 1. Fetch drug
                if isinstance(drug_id_or_code, int) or (isinstance(drug_id_or_code, str) and str(drug_id_or_code).isdigit()):
                    cursor.execute("SELECT * FROM drugs WHERE id = ?", (int(drug_id_or_code),))
                else:
                    cursor.execute("SELECT * FROM drugs WHERE UPPER(code) = UPPER(?) OR LOWER(name) = LOWER(?)", (str(drug_id_or_code).strip(), str(drug_id_or_code).strip()))

                row = cursor.fetchone()
                if not row:
                    conn.rollback()
                    return False, f"ไม่พบข้อมูลยา: {drug_id_or_code}"

                drug = dict(row)
                drug_id = drug["id"]

                # Determine cost: Keep actual batch invoice unit_cost in log,
                # but update drugs.cost with Moving Weighted Average Cost (WAC)
                try:
                    unit_cost = float(cost_per_unit) if cost_per_unit is not None and str(cost_per_unit).strip() != "" else float(drug.get("cost") or 0.0)
                except (ValueError, TypeError):
                    unit_cost = float(drug.get("cost") or 0.0)
                total_cost = unit_cost * qty

                current_stock_val = float(drug.get("stock_qty") or 0.0)
                current_stock = int(current_stock_val) if current_stock_val.is_integer() else current_stock_val
                current_cost = float(drug.get("cost") or 0.0)
                if current_stock > 0 and current_cost > 0:
                    weighted_unit_cost = ((current_stock * current_cost) + (qty * unit_cost)) / (current_stock + qty)
                else:
                    weighted_unit_cost = unit_cost

                # Determine expiry date (FEFO: keep earliest active expiry date for alert tracking)
                incoming_exp = expiry_date.strip() if expiry_date and str(expiry_date).strip() else (drug.get("expiry_date") or "")
                existing_exp = (drug.get("expiry_date") or "").strip()
                if existing_exp and incoming_exp and current_stock > 0:
                    p_existing = parse_expiry_date(existing_exp)
                    p_incoming = parse_expiry_date(incoming_exp)
                    if p_existing and p_incoming:
                        effective_expiry = existing_exp if p_existing <= p_incoming else incoming_exp
                    else:
                        effective_expiry = incoming_exp or existing_exp
                else:
                    effective_expiry = incoming_exp or existing_exp

                lot_no = lot_number.strip() if lot_number and str(lot_number).strip() else f"LOT-{datetime.now(BANGKOK_TZ).strftime('%y%m%d')}"

                # 2. Upsert into drug_lots (weight cost_per_unit if existing lot still has stock)
                cursor.execute("SELECT id, stock_qty, initial_qty, cost_per_unit FROM drug_lots WHERE drug_id = ? AND lot_number = ?", (drug_id, lot_no))
                existing_lot = cursor.fetchone()
                if existing_lot:
                    lot_id = existing_lot["id"]
                    ex_qty = float(existing_lot["stock_qty"] or 0.0)
                    ex_cost = float(existing_lot["cost_per_unit"] or 0.0)
                    if ex_qty > 0 and ex_cost > 0:
                        lot_weighted_cost = ((ex_qty * ex_cost) + (qty * unit_cost)) / (ex_qty + qty)
                    else:
                        lot_weighted_cost = unit_cost
                    cursor.execute("""
                        UPDATE drug_lots 
                        SET stock_qty = stock_qty + ?, 
                            initial_qty = initial_qty + ?, 
                            cost_per_unit = ?, 
                            expiry_date = COALESCE(NULLIF(?, ''), expiry_date),
                            updated_at = ?, 
                            is_active = 1 
                        WHERE id = ?
                    """, (qty, qty, lot_weighted_cost, incoming_exp, now, lot_id))
                else:
                    lot_qr = f"{drug['code']}#{lot_no}"
                    cursor.execute("""
                        INSERT INTO drug_lots (
                            drug_id, lot_number, stock_qty, initial_qty, cost_per_unit,
                            expiry_date, location, qr_payload, notes, created_at, updated_at, is_active
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
                    """, (drug_id, lot_no, qty, qty, unit_cost, incoming_exp, drug.get("location", ""), lot_qr, notes or "", now, now))
                    lot_id = cursor.lastrowid

                # 3. Update drugs master total stock and weighted cost
                cursor.execute("""
                    UPDATE drugs SET 
                        stock_qty = stock_qty + ?,
                        cost = ?,
                        updated_at = ?
                    WHERE id = ?
                    RETURNING stock_qty, (stock_qty - ?) AS balance_before
                """, (qty, weighted_unit_cost, now, drug_id, qty))

                row_update = cursor.fetchone()
                current_stock = _clean_num(row_update[1])

                # Sync master FEFO lot, expiry and read final post-sync stock_qty
                sync_drug_master_fefo(drug_id, conn=conn)
                cursor.execute("SELECT stock_qty FROM drugs WHERE id = ?", (drug_id,))
                post_row = cursor.fetchone()
                new_stock = _clean_num(post_row[0] if post_row else row_update[0])

                # 4. Insert stock_in_logs including lot_id
                cursor.execute("""
                    INSERT INTO stock_in_logs (
                        drug_id, drug_code, drug_name, lot_number, lot_id, quantity,
                        balance_before, balance_after, cost_per_unit, total_cost,
                        supplier, expiry_date, received_by, notes, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    drug["id"],
                    drug["code"],
                    drug["name"],
                    lot_no,
                    lot_id,
                    qty,
                    current_stock,
                    new_stock,
                    unit_cost,
                    total_cost,
                    supplier or "องค์การเภสัชกรรม (GPO)",
                    incoming_exp,
                    received_by or "เภสัชกร/เจ้าหน้าที่",
                    notes or "",
                    log_created_at
                ))
                log_id = cursor.lastrowid

                if _has_later_events_in_tx(cursor, drug["id"], log_created_at):
                    _recompute_drug_log_balances_in_tx(cursor, drug["id"])
                    cursor.execute("SELECT balance_before, balance_after FROM stock_in_logs WHERE id = ?", (log_id,))
                    bal_row = cursor.fetchone()
                    bal_before = _clean_num(bal_row[0]) if bal_row else current_stock
                    bal_after = _clean_num(bal_row[1]) if bal_row else new_stock
                else:
                    bal_before = current_stock
                    bal_after = new_stock

                result = {
                    "log_id": log_id,
                    "drug_id": drug["id"],
                    "drug_code": drug["code"],
                    "drug_name": drug["name"],
                    "lot_id": lot_id,
                    "lot_number": lot_no,
                    "quantity": qty_int,
                    "unit": drug.get("unit", "หน่วย"),
                    "balance_before": bal_before,
                    "balance_after": bal_after,
                    "cost_per_unit": unit_cost,
                    "total_cost": total_cost,
                    "supplier": supplier,
                    "expiry_date": incoming_exp,
                    "effective_expiry": effective_expiry,
                    "received_by": received_by,
                    "image_url": drug.get("image_url", ""),
                    "notes": notes,
                    "created_at": log_created_at
                }
                return True, result
        except Exception as e:
            return False, f"เกิดข้อผิดพลาดในการรับยาเข้าคลัง: {str(e)}"
        finally:
            conn.close()

def get_stock_in_logs(limit=100, drug_id=None, date_filter=None, start_date=None, end_date=None):
    """Retrieve stock-in receiving logs with drug image/details."""
    conn = get_db()
    cursor = conn.cursor()
    query = """
        SELECT 
            stock_in_logs.*,
            COALESCE(drugs.image_url, '') AS image_url,
            COALESCE(drugs.unit, 'หน่วย') AS unit,
            COALESCE(drugs.category, '-') AS category,
            COALESCE(drugs.generic_name, '') AS generic_name,
            COALESCE(drugs.stock_qty, 0) AS current_drug_stock
        FROM stock_in_logs
        LEFT JOIN drugs ON stock_in_logs.drug_id = drugs.id
        WHERE 1=1
    """
    params = []

    if drug_id:
        query += " AND stock_in_logs.drug_id = ?"
        params.append(drug_id)

    start_date = normalize_ymd(start_date)
    end_date = normalize_ymd(end_date)
    date_filter = normalize_ymd(date_filter) or date_filter

    if start_date and end_date:
        query += " AND stock_in_logs.created_at >= ? AND stock_in_logs.created_at <= ?"
        params.append(f"{start_date} 00:00:00")
        params.append(f"{end_date} 23:59:59")
    elif start_date:
        query += " AND stock_in_logs.created_at >= ?"
        params.append(f"{start_date} 00:00:00")
    elif end_date:
        query += " AND stock_in_logs.created_at <= ?"
        params.append(f"{end_date} 23:59:59")
    elif date_filter:
        query += " AND stock_in_logs.created_at LIKE ?"
        params.append(f"{date_filter}%")

    query += " ORDER BY stock_in_logs.created_at DESC, stock_in_logs.id DESC LIMIT ?"
    params.append(limit)

    cursor.execute(query, params)
    rows = [dict(row) for row in cursor.fetchall()]
    conn.close()
    return rows

def get_stock_in_log(log_id):
    """Retrieve single stock-in log by id with joined drug details."""
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT 
            stock_in_logs.*,
            COALESCE(drugs.image_url, '') AS image_url,
            COALESCE(drugs.unit, 'หน่วย') AS unit,
            COALESCE(drugs.category, '-') AS category,
            COALESCE(drugs.generic_name, '') AS generic_name,
            COALESCE(drugs.stock_qty, 0) AS current_drug_stock
        FROM stock_in_logs
        LEFT JOIN drugs ON stock_in_logs.drug_id = drugs.id
        WHERE stock_in_logs.id = ?
    """, (log_id,))
    row = cursor.fetchone()
    conn.close()
    return dict(row) if row else None

def _recalc_drug_weighted_cost_in_tx(cursor, drug_id, fallback_cost=None, now_str=None):
    """Recalculate drugs.cost as weighted average across active lots with stock > 0."""
    cursor.execute("""
        SELECT stock_qty, cost_per_unit
        FROM drug_lots
        WHERE drug_id = ? AND is_active = 1 AND stock_qty > 0 AND COALESCE(cost_per_unit, 0) > 0
    """, (drug_id,))
    rows = cursor.fetchall()
    tot_q = sum(float(r[0] or 0) for r in rows)
    tot_v = sum(float(r[0] or 0) * float(r[1] or 0) for r in rows)
    if tot_q > 0:
        new_wac = tot_v / tot_q
    elif fallback_cost is not None and float(fallback_cost or 0) > 0:
        new_wac = float(fallback_cost)
    else:
        return
    cursor.execute("UPDATE drugs SET cost = ?, updated_at = ? WHERE id = ?", (new_wac, now_str or get_now_str(), drug_id))


def _has_later_events_in_tx(cursor, drug_id, ts_str):
    """Return True if drug_id has any active log or adjustment strictly after ts_str."""
    if not drug_id or not ts_str:
        return False
    for tbl, cond in (
        ("stock_in_logs", "AND (is_voided IS NULL OR is_voided = 0)"),
        ("dispensing_logs", "AND (is_voided IS NULL OR is_voided = 0)"),
        ("stock_adjustments", ""),
    ):
        cursor.execute(
            f"SELECT 1 FROM {tbl} WHERE drug_id = ? AND created_at > ? {cond} LIMIT 1",
            (drug_id, ts_str),
        )
        if cursor.fetchone():
            return True
    return False


def _recompute_drug_log_balances_in_tx(cursor, drug_id):
    """
    Recompute balance_before and balance_after for all non-voided stock_in_logs
    and dispensing_logs of `drug_id` in true chronological order:
    (created_at ASC, RECEIVE -> ADJUST -> DISPENSE, id ASC).
    """
    if not drug_id:
        return
    cursor.execute("SELECT stock_qty FROM drugs WHERE id = ?", (drug_id,))
    d_row = cursor.fetchone()
    if not d_row:
        return
    current_stock = float(d_row[0] or 0.0)

    cursor.execute(
        "SELECT id, quantity, created_at FROM stock_in_logs WHERE drug_id = ? AND (is_voided IS NULL OR is_voided = 0)",
        (drug_id,),
    )
    in_rows = cursor.fetchall()

    cursor.execute(
        "SELECT id, quantity_delta, created_at FROM stock_adjustments WHERE drug_id = ?",
        (drug_id,),
    )
    adj_rows = cursor.fetchall()

    cursor.execute(
        "SELECT id, quantity, created_at FROM dispensing_logs WHERE drug_id = ? AND (is_voided IS NULL OR is_voided = 0)",
        (drug_id,),
    )
    out_rows = cursor.fetchall()

    sum_in = sum(float(r[1] or 0) for r in in_rows)
    sum_adj = sum(float(r[1] or 0) for r in adj_rows)
    sum_out = sum(float(r[1] or 0) for r in out_rows)

    running = current_stock - (sum_in - sum_out + sum_adj)
    if -1e-6 < running < 0:
        running = 0.0

    events = []
    for r in in_rows:
        events.append((r[2] or "", 0, int(r[0]), "RECEIVE", float(r[1] or 0)))
    for r in adj_rows:
        events.append((r[2] or "", 1, int(r[0]), "ADJUST", float(r[1] or 0)))
    for r in out_rows:
        events.append((r[2] or "", 2, int(r[0]), "DISPENSE", -float(r[1] or 0)))

    events.sort(key=lambda x: (x[0], x[1], x[2]))

    for _, _, row_id, kind, delta in events:
        before = _clean_num(running)
        running = running + delta
        after = _clean_num(running)
        if kind == "RECEIVE":
            cursor.execute(
                "UPDATE stock_in_logs SET balance_before = ?, balance_after = ? WHERE id = ?",
                (before, after, row_id),
            )
        elif kind == "DISPENSE":
            cursor.execute(
                "UPDATE dispensing_logs SET balance_before = ?, balance_after = ? WHERE id = ?",
                (before, after, row_id),
            )


def recompute_all_log_balances():
    """Backfill chronological balance_before / balance_after for every drug in the database."""
    with _db_write_lock:
        conn = get_db()
        cursor = conn.cursor()
        try:
            with conn:
                cursor.execute("SELECT id FROM drugs")
                drug_ids = [r[0] for r in cursor.fetchall()]
                for did in drug_ids:
                    _recompute_drug_log_balances_in_tx(cursor, did)
            return True, len(drug_ids)
        except Exception as e:
            conn.rollback()
            return False, str(e)
        finally:
            conn.close()


def update_stock_in_log(log_id, quantity=None, lot_number=None, expiry_date=None,
                        cost_per_unit=None, supplier=None, received_by=None,
                        notes=None, created_at=None):
    """
    Update a stock-in log retrospectively.
    Synchronizes drugs, drug_lots, WAC cost, and FEFO master metadata atomically.
    """
    with _db_write_lock:
        conn = get_db()
        cursor = conn.cursor()
        now_str = get_now_str()
        try:
            with conn:
                cursor.execute("SELECT * FROM stock_in_logs WHERE id = ?", (log_id,))
                row = cursor.fetchone()
                if not row:
                    conn.rollback()
                    return False, f"ไม่พบรายการรับยาเข้ารหัส #{log_id}"
                old_log = dict(row)
                if old_log.get("is_voided"):
                    conn.rollback()
                    return False, "ไม่สามารถแก้ไขรายการรับเข้าที่ถูกยกเลิกไปแล้วได้"
                drug_id = old_log.get("drug_id")

                new_qty = old_log["quantity"]
                if quantity is not None:
                    try:
                        q_val = float(quantity)
                        if q_val <= 0:
                            conn.rollback()
                            return False, "จำนวนรับเข้าต้องมากกว่า 0"
                        new_qty = int(q_val) if q_val.is_integer() else q_val
                    except (ValueError, TypeError):
                        conn.rollback()
                        return False, "จำนวนรับเข้าต้องเป็นตัวเลขมากกว่า 0"

                if cost_per_unit in (None, ""):
                    new_cost = old_log["cost_per_unit"]
                else:
                    try:
                        new_cost = float(cost_per_unit)
                        if not math.isfinite(new_cost) or new_cost < 0:
                            conn.rollback()
                            return False, "ราคาทุนต้องเป็นตัวเลขที่ไม่ติดลบ"
                    except (ValueError, TypeError):
                        conn.rollback()
                        return False, "ราคาทุนต้องเป็นตัวเลข"

                new_total_cost = round(float(new_qty) * float(new_cost or 0.0), 2)
                new_lot = old_log["lot_number"] if lot_number is None else (str(lot_number).strip() or old_log["lot_number"])
                new_exp = old_log["expiry_date"] if expiry_date is None else str(expiry_date).strip()
                new_sup = old_log["supplier"] if supplier is None else str(supplier).strip()
                new_rec = old_log["received_by"] if received_by is None else str(received_by).strip()
                new_notes = old_log["notes"] if notes is None else str(notes).strip()
                new_created_at = old_log["created_at"] if created_at is None else str(created_at).strip()
                if new_created_at:
                    new_created_at = _normalize_timestamp(new_created_at, now_str)

                diff = round(float(new_qty) - float(old_log["quantity"]), 6)
                old_lot_id = old_log.get("lot_id")
                target_lot_id = old_lot_id

                if drug_id:
                    cursor.execute("SELECT stock_qty, name, code, location FROM drugs WHERE id = ?", (drug_id,))
                    d_row = cursor.fetchone()
                    if d_row:
                        cur_stock = float(d_row[0] or 0.0)
                        drug_name = d_row[1]
                        drug_code = d_row[2] or old_log.get("drug_code") or ""
                        drug_loc = d_row[3] or ""

                        if diff < 0 and cur_stock + diff < -1e-9:
                            conn.rollback()
                            return False, f"ไม่สามารถลดยอดรับเข้าได้: ยา '{drug_name}' ในคลังคงเหลือ {_clean_num(cur_stock)} หน่วย ไม่เพียงพอสำหรับการปรับลดยอด {_clean_num(abs(diff))} หน่วย"

                        if old_lot_id:
                            cursor.execute("SELECT * FROM drug_lots WHERE id = ?", (old_lot_id,))
                            lot_row = cursor.fetchone()
                            if lot_row:
                                lot_dict = dict(lot_row)
                                lot_changed = bool(new_lot and new_lot != (lot_dict.get("lot_number") or ""))
                                if lot_changed:
                                    # Check if any other active stock-in log shares old_lot_id
                                    cursor.execute(
                                        "SELECT COUNT(*) FROM stock_in_logs WHERE lot_id = ? AND id != ? AND (is_voided IS NULL OR is_voided = 0)",
                                        (old_lot_id, log_id)
                                    )
                                    shared_cnt = cursor.fetchone()[0]
                                    cursor.execute(
                                        "SELECT id FROM drug_lots WHERE drug_id = ? AND lot_number = ? AND id != ?",
                                        (drug_id, new_lot, old_lot_id)
                                    )
                                    colliding_lot = cursor.fetchone()

                                    if shared_cnt == 0 and not colliding_lot:
                                        if float(lot_dict.get("stock_qty") or 0) + diff < -1e-9:
                                            conn.rollback()
                                            return False, f"ไม่สามารถลดยอดรับเข้าได้: ล็อต '{lot_dict['lot_number']}' คงเหลือเพียง {_clean_num(lot_dict['stock_qty'])} หน่วย"
                                        new_lot_stock = max(0, _clean_num(float(lot_dict.get("stock_qty") or 0) + diff))
                                        new_init_stock = max(0, _clean_num(float(lot_dict.get("initial_qty") or 0) + diff))
                                        cursor.execute("""
                                            UPDATE drug_lots
                                            SET lot_number = ?, stock_qty = ?, initial_qty = ?,
                                                expiry_date = ?, cost_per_unit = ?, qr_payload = ?, updated_at = ?
                                            WHERE id = ?
                                        """, (new_lot, new_lot_stock, new_init_stock, new_exp, float(new_cost or 0.0), f"{drug_code}#{new_lot}", now_str, old_lot_id))
                                    else:
                                        # Split old_log's portion out of old_lot_id into the target/new lot
                                        old_qty_num = float(old_log["quantity"])
                                        if float(lot_dict.get("stock_qty") or 0) + 1e-9 < old_qty_num:
                                            conn.rollback()
                                            return False, f"ไม่สามารถเปลี่ยนเลขล็อตได้: ล็อต '{lot_dict['lot_number']}' คงเหลือเพียง {_clean_num(lot_dict['stock_qty'])} หน่วย (น้อยกว่ายอดใบรับเดิม {_clean_num(old_qty_num)})"
                                        cursor.execute("""
                                            UPDATE drug_lots
                                            SET stock_qty = MAX(0, stock_qty - ?), initial_qty = MAX(0, initial_qty - ?), updated_at = ?
                                            WHERE id = ?
                                        """, (_clean_num(old_qty_num), _clean_num(old_qty_num), now_str, old_lot_id))
                                        if colliding_lot:
                                            target_lot_id = colliding_lot[0]
                                            cursor.execute("""
                                                UPDATE drug_lots
                                                SET stock_qty = stock_qty + ?, initial_qty = initial_qty + ?,
                                                    cost_per_unit = ?, expiry_date = COALESCE(NULLIF(?, ''), expiry_date), updated_at = ?, is_active = 1
                                                WHERE id = ?
                                            """, (new_qty, new_qty, float(new_cost or 0.0), new_exp, now_str, target_lot_id))
                                        else:
                                            cursor.execute("""
                                                INSERT INTO drug_lots (
                                                    drug_id, lot_number, stock_qty, initial_qty, cost_per_unit,
                                                    expiry_date, location, qr_payload, notes, created_at, updated_at, is_active
                                                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
                                            """, (drug_id, new_lot, new_qty, new_qty, float(new_cost or 0.0), new_exp, drug_loc, f"{drug_code}#{new_lot}", new_notes, now_str, now_str))
                                            target_lot_id = cursor.lastrowid
                                else:
                                    if diff < 0 and float(lot_dict.get("stock_qty") or 0) + diff < -1e-9:
                                        conn.rollback()
                                        return False, f"ไม่สามารถลดยอดรับเข้าได้: ล็อต '{lot_dict['lot_number']}' คงเหลือเพียง {_clean_num(lot_dict['stock_qty'])} หน่วย"
                                    new_lot_stock = max(0, _clean_num(float(lot_dict.get("stock_qty") or 0) + diff))
                                    new_init_stock = max(0, _clean_num(float(lot_dict.get("initial_qty") or 0) + diff))
                                    cursor.execute("""
                                        UPDATE drug_lots
                                        SET stock_qty = ?, initial_qty = ?,
                                            expiry_date = COALESCE(NULLIF(?, ''), expiry_date),
                                            cost_per_unit = ?, updated_at = ?
                                        WHERE id = ?
                                    """, (new_lot_stock, new_init_stock, new_exp, float(new_cost or 0.0), now_str, old_lot_id))
                            elif abs(diff) > 1e-9:
                                _adjust_drug_lots_delta_in_tx(cursor, drug_id, diff, now_str)
                        elif abs(diff) > 1e-9:
                            _adjust_drug_lots_delta_in_tx(cursor, drug_id, diff, now_str)

                        if abs(diff) > 1e-9:
                            cursor.execute("""
                                UPDATE drugs 
                                SET stock_qty = stock_qty + ?, updated_at = ?
                                WHERE id = ?
                            """, (_clean_num(diff), now_str, drug_id))

                        _recalc_drug_weighted_cost_in_tx(cursor, drug_id, fallback_cost=new_cost, now_str=now_str)
                        sync_drug_master_fefo(drug_id, conn=conn)

                new_balance_after = _clean_num(old_log["balance_before"] + new_qty)

                cursor.execute("""
                    UPDATE stock_in_logs
                    SET quantity = ?,
                        balance_after = ?,
                        cost_per_unit = ?,
                        total_cost = ?,
                        lot_number = ?,
                        lot_id = ?,
                        expiry_date = ?,
                        supplier = ?,
                        received_by = ?,
                        notes = ?,
                        created_at = ?
                    WHERE id = ?
                """, (
                    new_qty,
                    new_balance_after,
                    float(new_cost or 0.0),
                    new_total_cost,
                    new_lot,
                    target_lot_id,
                    new_exp,
                    new_sup,
                    new_rec,
                    new_notes,
                    new_created_at,
                    log_id
                ))

                if drug_id:
                    _recompute_drug_log_balances_in_tx(cursor, drug_id)

                cursor.execute("""
                    SELECT 
                        stock_in_logs.*,
                        COALESCE(drugs.unit, 'หน่วย') AS unit,
                        COALESCE(drugs.stock_qty, 0) AS current_drug_stock
                    FROM stock_in_logs
                    LEFT JOIN drugs ON stock_in_logs.drug_id = drugs.id
                    WHERE stock_in_logs.id = ?
                """, (log_id,))
                updated_row = dict(cursor.fetchone())
                return True, updated_row
        except Exception as e:
            conn.rollback()
            logger.error(f"Error updating stock in log {log_id}: {e}", exc_info=True)
            return False, f"เกิดข้อผิดพลาดในการแก้ไขข้อมูล: {str(e)}"
        finally:
            conn.close()

def void_stock_in_log(log_id, reason="ยกเลิกรายการรับเข้าโดยเจ้าหน้าที่", voided_by="เจ้าหน้าที่"):
    """
    Cancel/void a stock-in receiving log, deduct drug stock, and mark the log as voided (soft cancellation).
    Returns: (success: bool, result_dict or error_message)
    """
    with _db_write_lock:
        conn = get_db()
        cursor = conn.cursor()
        now_str = get_now_str()
        try:
            with conn:
                cursor.execute("SELECT * FROM stock_in_logs WHERE id = ?", (log_id,))
                row = cursor.fetchone()
                if not row:
                    conn.rollback()
                    return False, f"ไม่พบรายการรับยาเข้ารหัส #{log_id}"
                old_log = dict(row)
                if old_log.get("is_voided"):
                    conn.rollback()
                    return False, f"รายการรับยาเข้ารหัส #{log_id} ถูกยกเลิกไปแล้วเมื่อ {old_log.get('voided_at')}"

                drug_id = old_log.get("drug_id")
                qty = old_log.get("quantity") or 0

                new_stock = None
                if drug_id and qty > 0:
                    cursor.execute("SELECT stock_qty, name FROM drugs WHERE id = ?", (drug_id,))
                    d_row = cursor.fetchone()
                    if d_row:
                        cur_stock_val = float(d_row[0] or 0.0)
                        cur_stock = int(cur_stock_val) if cur_stock_val.is_integer() else cur_stock_val
                        if cur_stock < qty:
                            conn.rollback()
                            return False, f"ไม่สามารถยกเลิกรายการรับเข้าได้: ยา '{d_row[1]}' ในคลังคงเหลือเพียง {cur_stock} หน่วย (น้อยกว่ายอดรับเข้า {qty} หน่วย เนื่องจากอาจถูกตัดจ่ายไปแล้ว ระบบบล็อกไว้เพื่อป้องกันสต็อกติดลบ)"
                        
                        lot_updated = False
                        if old_log.get("lot_id"):
                            cursor.execute("SELECT lot_number, stock_qty FROM drug_lots WHERE id = ? AND is_active = 1", (old_log["lot_id"],))
                            l_row = cursor.fetchone()
                            if l_row:
                                if float(l_row["stock_qty"] or 0) + 1e-9 < float(qty):
                                    conn.rollback()
                                    return False, f"ไม่สามารถยกเลิกรายการรับเข้าได้: ล็อต '{l_row['lot_number']}' คงเหลือเพียง {_clean_num(l_row['stock_qty'])} หน่วย (น้อยกว่ายอดรับเข้า {qty} หน่วย)"
                                cursor.execute("UPDATE drug_lots SET stock_qty = stock_qty - ?, initial_qty = MAX(0, initial_qty - ?), updated_at = ? WHERE id = ?", (qty, qty, now_str, old_log["lot_id"]))
                                lot_updated = True
                        if not lot_updated:
                            _adjust_drug_lots_delta_in_tx(cursor, drug_id, -float(qty), now_str)

                        cursor.execute("""
                            UPDATE drugs 
                            SET stock_qty = stock_qty - ?, updated_at = ?
                            WHERE id = ?
                            RETURNING stock_qty
                        """, (qty, now_str, drug_id))
                        res_d = cursor.fetchone()
                        _recalc_drug_weighted_cost_in_tx(cursor, drug_id, now_str=now_str)
                        sync_drug_master_fefo(drug_id, conn=conn)
                        cursor.execute("SELECT stock_qty FROM drugs WHERE id = ?", (drug_id,))
                        post_d = cursor.fetchone()
                        if post_d:
                            new_stock = _clean_num(post_d[0])
                        elif res_d:
                            new_stock = _clean_num(res_d[0])

                cursor.execute("""
                    UPDATE stock_in_logs 
                    SET is_voided = 1, void_reason = ?, voided_by = ?, voided_at = ?
                    WHERE id = ?
                """, (reason.strip(), voided_by.strip(), now_str, log_id))

                if drug_id:
                    _recompute_drug_log_balances_in_tx(cursor, drug_id)

                old_log["is_voided"] = 1
                old_log["void_reason"] = reason.strip()
                old_log["voided_by"] = voided_by.strip()
                old_log["voided_at"] = now_str
                old_log["new_stock"] = new_stock
                return True, old_log
        except Exception as e:
            conn.rollback()
            logger.error(f"Error voiding stock in log {log_id}: {e}", exc_info=True)
            return False, f"เกิดข้อผิดพลาดในการยกเลิกรายการรับเข้า: {str(e)}"
        finally:
            conn.close()

def delete_stock_in_log(log_id, reason="ยกเลิกรายการรับเข้าโดยเจ้าหน้าที่", voided_by="เจ้าหน้าที่"):
    """Backward compatibility alias: calls void_stock_in_log instead of hard deletion."""
    return void_stock_in_log(log_id, reason=reason, voided_by=voided_by)

def get_analytics_summary():
    """Aggregate comprehensive analytics for clinical dashboard and visual charts."""
    conn = get_db()
    cursor = conn.cursor()

    # 1. Total Valuation & Inventory Totals
    cursor.execute("""
        SELECT 
            COUNT(*) as total_items,
            COALESCE(SUM(stock_qty), 0) as total_units,
            COALESCE(SUM(stock_qty * price), 0.0) as retail_valuation,
            COALESCE(SUM(stock_qty * cost), 0.0) as cost_valuation
        FROM drugs
    """)
    val_row = cursor.fetchone()
    total_items = val_row["total_items"] or 0
    total_units = val_row["total_units"] or 0
    retail_valuation = round(val_row["retail_valuation"] or 0.0, 2)
    cost_valuation = round(val_row["cost_valuation"] or 0.0, 2)
    potential_margin = round(retail_valuation - cost_valuation, 2)

    # 2. Category Distribution
    cursor.execute("""
        SELECT category, COUNT(*) as count, COALESCE(SUM(stock_qty), 0) as units, COALESCE(SUM(stock_qty * price), 0) as value
        FROM drugs
        GROUP BY category
        ORDER BY units DESC
    """)
    categories = [dict(r) for r in cursor.fetchall()]

    # 3. Top Dispensed Drugs
    cursor.execute("""
        SELECT drug_name, SUM(quantity) as total_qty, COUNT(*) as dispense_count
        FROM dispensing_logs
        WHERE (dispensing_logs.is_voided IS NULL OR dispensing_logs.is_voided = 0)
        GROUP BY drug_name
        ORDER BY total_qty DESC
        LIMIT 6
    """)
    top_dispensed = [dict(r) for r in cursor.fetchall()]

    # 4. 7-Day Trend: Dispensed vs Received
    today = datetime.now(BANGKOK_TZ).date()
    days_labels = []
    dispensed_series = []
    received_series = []

    for i in range(6, -1, -1):
        day_date = today - timedelta(days=i)
        day_str = day_date.strftime("%Y-%m-%d")
        day_display = day_date.strftime("%d/%m")
        days_labels.append(day_display)

        # Dispensed on day
        cursor.execute("SELECT COALESCE(SUM(quantity), 0) FROM dispensing_logs WHERE created_at LIKE ? AND (dispensing_logs.is_voided IS NULL OR dispensing_logs.is_voided = 0)", (f"{day_str}%",))
        disp_qty = cursor.fetchone()[0] or 0
        dispensed_series.append(disp_qty)

        # Received on day
        cursor.execute("SELECT COALESCE(SUM(quantity), 0) FROM stock_in_logs WHERE created_at LIKE ? AND (stock_in_logs.is_voided IS NULL OR stock_in_logs.is_voided = 0)", (f"{day_str}%",))
        rec_qty = cursor.fetchone()[0] or 0
        received_series.append(rec_qty)

    # 5. Expiry Risk Breakdown (active in-stock drugs & active FEFO lots only)
    expiry_items = _get_in_stock_expiry_records(conn=conn, max_days=None)
    conn.close()

    expired_count = 0
    critical_count = 0  # 1-30 days
    warning_count = 0   # 31-60 days
    safe_count = 0      # >60 days

    for r in expiry_items:
        days_left = r["days_left"]
        if days_left < 0:
            expired_count += 1
        elif days_left <= 30:
            critical_count += 1
        elif days_left <= 60:
            warning_count += 1
        else:
            safe_count += 1

    return {
        "valuation": {
            "retail_value": retail_valuation,
            "cost_value": cost_valuation,
            "potential_margin": potential_margin,
            "total_items": total_items,
            "total_units": total_units
        },
        "top_dispensed": top_dispensed,
        "weekly_trend": {
            "labels": days_labels,
            "dispensed": dispensed_series,
            "received": received_series
        },
        "categories": categories,
        "expiry_distribution": {
            "expired": expired_count,
            "critical_30d": critical_count,
            "warning_60d": warning_count,
            "safe": safe_count
        }
    }

# ─────────────────────────────────────────────────────────────
# App Settings Management (Key-Value Configuration Layer)
# ─────────────────────────────────────────────────────────────

def get_app_setting(key: str, default=None):
    """Retrieve an application setting by key from SQLite settings table."""
    try:
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("SELECT value FROM settings WHERE key = ?", (str(key).strip(),))
        row = cursor.fetchone()
        conn.close()
        if row and row["value"] is not None:
            return row["value"]
        return default
    except Exception:
        return default

def set_app_setting(key: str, value: str):
    """Upsert an application setting into SQLite settings table."""
    try:
        conn = get_db()
        with conn:
            conn.execute("""
                INSERT INTO settings (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at
            """, (str(key).strip(), str(value) if value is not None else "", get_now_str()))
        conn.close()
        return True
    except Exception:
        return False

# ─────────────────────────────────────────────────────────────
# Users & Audit Log Management (Google OAuth Access Control)
# ─────────────────────────────────────────────────────────────

def add_or_update_user(email: str, name: str = "", picture_url: str = "", google_sub: str = ""):
    """Insert or update authenticated user profile from Google OAuth."""
    if not email:
        return None
    now = get_now_str()
    conn = get_db()
    with conn:
        conn.execute("""
            INSERT INTO users (email, name, picture_url, google_sub, last_login, is_active, created_at)
            VALUES (?, ?, ?, ?, ?, 1, ?)
            ON CONFLICT(email) DO UPDATE SET
                name = CASE WHEN excluded.name != '' THEN excluded.name ELSE users.name END,
                picture_url = CASE WHEN excluded.picture_url != '' THEN excluded.picture_url ELSE users.picture_url END,
                google_sub = CASE WHEN excluded.google_sub != '' THEN excluded.google_sub ELSE users.google_sub END,
                last_login = excluded.last_login
        """, (email.strip(), name.strip(), picture_url.strip(), google_sub.strip(), now, now))
    conn.close()
    return get_user_by_email(email, active_only=False)

def get_user_by_email(email: str, active_only: bool = True):
    """Retrieve user record by email."""
    if not email:
        return None
    conn = get_db()
    cursor = conn.cursor()
    sql = "SELECT * FROM users WHERE email = ?"
    if active_only:
        sql += " AND is_active = 1"
    cursor.execute(sql, (email.strip(),))
    row = cursor.fetchone()
    conn.close()
    return dict(row) if row else None

def get_all_users():
    """Retrieve all logged-in users sorted by last login."""
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT id, email, name, picture_url, last_login, is_active, created_at FROM users ORDER BY last_login DESC, id DESC")
    rows = cursor.fetchall()
    conn.close()
    return [dict(r) for r in rows]

def log_audit_action(user_email: str, user_name: str = "", action: str = "", target_type: str = "", target_id = "", target_name: str = "", detail: str = "", ip_address: str = ""):
    """Record an audit trail log for system accountability."""
    try:
        conn = get_db()
        with conn:
            conn.execute("""
                INSERT INTO audit_logs (
                    user_email, user_name, action, target_type, target_id, target_name, detail, ip_address, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                str(user_email or "anonymous").strip(),
                str(user_name or "").strip(),
                str(action or "UNKNOWN").strip().upper(),
                str(target_type or "").strip(),
                str(target_id or "").strip(),
                str(target_name or "").strip(),
                str(detail or "").strip(),
                str(ip_address or "").strip(),
                get_now_str()
            ))
        conn.close()
        return True
    except Exception as e:
        print(f"Error logging audit action: {e}")
        return False

def get_audit_logs(limit: int = 200, user_email: str = None, action: str = None, date_filter: str = None):
    """Query audit logs with optional filters."""
    conn = get_db()
    cursor = conn.cursor()
    query = "SELECT * FROM audit_logs WHERE 1=1"
    params = []
    if user_email:
        query += " AND user_email LIKE ?"
        params.append(f"%{user_email.strip()}%")
    if action:
        query += " AND action = ?"
        params.append(action.strip().upper())
    if date_filter:
        query += " AND created_at LIKE ?"
        params.append(f"{date_filter.strip()}%")
    query += " ORDER BY id DESC LIMIT ?"
    params.append(limit)
    cursor.execute(query, params)
    rows = cursor.fetchall()
    conn.close()
    return [dict(r) for r in rows]

def _clean_num(x):
    """Round away float noise (0.1 + 0.2 -> 0.3) and return an int when the value is whole."""
    try:
        v = round(float(x), 6)
    except (TypeError, ValueError):
        return x
    return int(v) if v.is_integer() else v


def normalize_ymd(date_str):
    """Return a Gregorian 'YYYY-MM-DD' string for a valid date, or None.

    Accepts Buddhist-era years too (2569-11-19 -> 2026-11-19).
    """
    if not date_str:
        return None
    try:
        parts = str(date_str).strip().split("-")
        if len(parts) != 3:
            return None
        y, m, d = int(parts[0]), int(parts[1]), int(parts[2])
        if y > 2400:
            y -= 543
        return datetime(y, m, d).strftime("%Y-%m-%d")
    except (ValueError, TypeError, OverflowError):
        return None


def _normalize_timestamp(ts_str, fallback_now=None):
    """Normalize a date or datetime string (including BE years) into 'YYYY-MM-DD HH:MM:SS'."""
    now = fallback_now or get_now_str()
    s = str(ts_str or "").strip().replace("T", " ")
    if not s:
        return now
    date_part = s[:10]
    norm_d = normalize_ymd(date_part) or now[:10]
    time_part = s[11:].strip() if len(s) > 10 else ""
    if not time_part:
        time_part = now[11:]
    elif len(time_part) == 5:
        time_part = f"{time_part}:00"
    elif len(time_part) > 8:
        time_part = time_part[:8]
    return f"{norm_d} {time_part}"


def get_stock_card_data(drug_id: int, start_date: str = None, end_date: str = None, unit_mode: str = "auto"):
    """
    Retrieve unified chronological Stock Card ledger data for a specific drug.
    Combines stock-in (receive), dispensing logs and manual stock adjustments, calculates opening balance
    (ยอดยกมา), running balance, and details formatted for the official hospital ledger card.
    unit_mode: 'auto' / 'pack' shows pack quantities when pack_size > 1; 'unit' always shows base units.
    """
    conn = get_db()
    cursor = conn.cursor()

    # 1. Fetch Drug Info
    cursor.execute("SELECT * FROM drugs WHERE id = ?", (drug_id,))
    drug_row = cursor.fetchone()
    if not drug_row:
        conn.close()
        return None
    drug = dict(drug_row)

    start_date = normalize_ymd(start_date)
    end_date = normalize_ymd(end_date)
    if start_date and end_date and start_date > end_date:
        start_date, end_date = end_date, start_date
    start_ts = f"{start_date} 00:00:00" if start_date else None
    end_ts = f"{end_date} 23:59:59" if end_date else None

    not_voided = "(is_voided IS NULL OR is_voided = 0)"

    def _fetch(table, extra=""):
        q = f"SELECT * FROM {table} WHERE drug_id = ? {extra}"
        params = [drug_id]
        if start_ts:
            q += " AND created_at >= ?"
            params.append(start_ts)
        if end_ts:
            q += " AND created_at <= ?"
            params.append(end_ts)
        cursor.execute(q, params)
        return [dict(r) for r in cursor.fetchall()]

    stock_in_rows = _fetch("stock_in_logs", f"AND {not_voided}")
    dispensing_rows = _fetch("dispensing_logs", f"AND {not_voided}")
    adjust_rows = _fetch("stock_adjustments")

    total_in_period = sum(r.get("quantity") or 0 for r in stock_in_rows)
    total_out_period = sum(r.get("quantity") or 0 for r in dispensing_rows)
    adj_period = sum(r.get("quantity_delta") or 0 for r in adjust_rows)

    # Movements AFTER the period (needed to walk back from today's stock to the opening balance)
    total_in_after = total_out_after = adj_after = 0
    if end_ts:
        def _after(table, col, extra=""):
            cursor.execute(f"SELECT COALESCE(SUM({col}), 0) FROM {table} WHERE drug_id = ? AND created_at > ? {extra}", (drug_id, end_ts))
            return cursor.fetchone()[0] or 0
        total_in_after = _after("stock_in_logs", "quantity", f"AND {not_voided}")
        total_out_after = _after("dispensing_logs", "quantity", f"AND {not_voided}")
        adj_after = _after("stock_adjustments", "quantity_delta")

    current_stock = drug.get("stock_qty", 0) or 0

    # Opening balance = today's stock minus everything that happened in and after the period
    opening_balance = current_stock - (total_in_period - total_out_period + adj_period) - (total_in_after - total_out_after + adj_after)
    opening_clamped = False
    if opening_balance < 0:
        opening_balance = 0
        opening_clamped = True
    opening_balance = _clean_num(opening_balance)

    unit_cost = (drug.get("cost") if (drug.get("cost") is not None and drug.get("cost") > 0) else (drug.get("price") or 0.0)) or 0.0

    # 3. Build unified transaction items
    items = []
    for r in stock_in_rows:
        r_cpu = r.get("cost_per_unit")
        if r_cpu is None:
            r_cpu = drug.get("cost") or 0.0
        r_tot = r.get("total_cost")
        if r_tot is None:
            r_tot = float(r_cpu or 0.0) * r["quantity"]
        items.append({
            "id": f"in-{r['id']}",
            "raw_id": r["id"],
            "type": "RECEIVE",
            "created_at": r["created_at"],
            "qty_in": _clean_num(r["quantity"]),
            "qty_out": None,
            "supplier": r.get("supplier") or "องค์การเภสัชกรรม (GPO)",
            "recipient": "",
            "price": r_cpu,
            "total_price": r_tot,
            "lot_number": r.get("lot_number") or drug.get("lot_number") or "",
            "expiry_date": r.get("expiry_date") or drug.get("expiry_date") or "",
            "sign": ""
        })

    for r in dispensing_rows:
        row_cost = r.get("unit_cost")
        if row_cost is None or row_cost <= 0:
            row_cost = drug.get("cost") or drug.get("price") or 0.0
        items.append({
            "id": f"out-{r['id']}",
            "type": "DISPENSE",
            "created_at": r["created_at"],
            "qty_in": None,
            "qty_out": _clean_num(r["quantity"]),
            "supplier": "",
            "recipient": r.get("patient_name") or r.get("notes") or "ผู้ป่วยนอก / ห้องยา",
            "price": row_cost,
            "total_price": row_cost * r["quantity"],
            "lot_number": r.get("lot_number") or drug.get("lot_number") or "",
            "expiry_date": r.get("expiry_date") or drug.get("expiry_date") or "",
            "sign": ""
        })

    for r in adjust_rows:
        delta = r.get("quantity_delta") or 0
        items.append({
            "id": f"adj-{r['id']}",
            "type": "ADJUST",
            "created_at": r["created_at"],
            "qty_in": _clean_num(delta) if delta > 0 else None,
            "qty_out": _clean_num(-delta) if delta < 0 else None,
            "supplier": "",
            "recipient": r.get("reason") or "ปรับยอดล็อต",
            "price": drug.get("cost") or drug.get("price") or 0.0,
            "total_price": abs(delta) * (drug.get("cost") or drug.get("price") or 0.0),
            "lot_number": r.get("lot_number") or "",
            "expiry_date": "",
            "sign": ""
        })

    # Chronological order; inside the same second: receive -> adjust -> dispense (never shows a false negative balance)
    order = {"RECEIVE": 0, "ADJUST": 1, "DISPENSE": 2}
    items.sort(key=lambda x: (x["created_at"], order.get(x["type"], 3)))

    def format_balance_val(val):
        if val is None or val == "":
            return "-"
        try:
            fval = float(val)
            if fval.is_integer():
                return f"{int(fval):,}"
            return f"{fval:,.2f}"
        except (ValueError, TypeError):
            return str(val)

    opening_price = _clean_num(round(unit_cost, 4)) if unit_cost else 0
    opening_price_formatted = format_balance_val(opening_price)
    opening_value = round(opening_balance * unit_cost, 2)
    opening_value_formatted = format_balance_val(opening_value)

    running_balance = opening_balance
    running_value = float(opening_value)
    for item in items:
        q_in = float(item["qty_in"] or 0)
        q_out = float(item["qty_out"] or 0)
        running_balance = _clean_num(running_balance + q_in - q_out)
        item["balance"] = running_balance
        raw_item_p = item.get("price")
        if item["type"] == "RECEIVE":
            item_p = float(raw_item_p) if raw_item_p is not None else unit_cost
        else:
            item_p = raw_item_p if (raw_item_p is not None and raw_item_p > 0) else unit_cost
        item["price"] = item_p
        item["price_formatted"] = format_balance_val(item_p)

        if running_balance <= 0:
            running_value = 0.0
        elif item["type"] == "RECEIVE":
            raw_tp = item.get("total_price")
            running_value += float(raw_tp) if raw_tp is not None else (q_in * float(item_p or 0))
        elif item["type"] == "ADJUST":
            if q_in > 0:
                running_value += q_in * float(item_p or 0)
            else:
                avg_u = (running_value / (running_balance + q_out)) if (running_balance + q_out) > 0 else float(item_p or 0)
                running_value = max(0.0, running_value - q_out * avg_u)
        else:
            row_u = float(item.get("price") or 0)
            if row_u <= 0:
                row_u = (running_value / (running_balance + q_out)) if (running_balance + q_out) > 0 else float(unit_cost or 0)
            running_value = max(0.0, running_value - q_out * row_u)

        item["balance_value"] = round(running_value, 2)
        item["balance_value_formatted"] = format_balance_val(item["balance_value"])

    pack_size = drug.get("pack_size") or 0
    pack_unit = ""
    pack_note = ""
    base_unit = (drug.get("unit") or "หน่วย").strip() or "หน่วย"
    req_mode = str(unit_mode or "auto").lower()
    pref_mode = str(drug.get("default_dispense_mode") or "").strip().lower()
    if pack_size and pack_size > 1:
        if req_mode == "pack":
            use_pack = True
        elif req_mode == "unit" or (req_mode == "auto" and pref_mode == "unit"):
            use_pack = False
        else:
            def _is_whole_pack(val):
                if val is None or val == 0:
                    return True
                q = float(val) / float(pack_size)
                return abs(q - round(q)) < 1e-6

            all_whole = _is_whole_pack(opening_balance) and all(
                _is_whole_pack(it.get("qty_in"))
                and _is_whole_pack(it.get("qty_out"))
                and _is_whole_pack(it.get("balance"))
                for it in items
            )
            use_pack = all_whole
    else:
        use_pack = False
    if pack_size and pack_size > 1:
        pack_unit = (drug.get("pack_unit") or "กล่อง").strip() or "กล่อง"
        if base_unit == pack_unit:
            d_form = (drug.get("dosage_form") or "").lower()
            base_unit = "เม็ด" if ("tab" in d_form or "เม็ด" in d_form) else ("แคปซูล" if "cap" in d_form else "หน่วย")

    if use_pack:
        def _to_pack(x):
            return None if x is None else _clean_num(round(float(x) / pack_size, 4))

        for item in items:
            base_qty = float(item.get("qty_in") or item.get("qty_out") or 0)
            item["qty_in"] = _to_pack(item["qty_in"])
            item["qty_out"] = _to_pack(item["qty_out"])
            item["balance"] = _to_pack(item["balance"])

            # All prices in DB are per base unit; only convert if an old RECEIVE row stored pack-level price directly
            raw_p = float(item.get("price") if item.get("price") is not None else 0.0)
            raw_tot = float(item.get("total_price") or 0.0)
            if item["type"] == "RECEIVE" and base_qty > 0 and raw_p > 0 and raw_tot > 0:
                if abs(raw_tot - raw_p * base_qty) <= max(0.05, raw_tot * 0.01):
                    pack_price = _clean_num(round(raw_p * pack_size, 2))
                elif abs(raw_tot - raw_p * (base_qty / pack_size)) <= max(0.05, raw_tot * 0.01):
                    pack_price = _clean_num(round(raw_p, 2))
                else:
                    pack_price = _clean_num(round(raw_p * pack_size, 2))
            elif raw_p > 0:
                pack_price = _clean_num(round(raw_p * pack_size, 2))
            else:
                pack_price = 0

            item["price"] = pack_price
            item["price_formatted"] = format_balance_val(pack_price)
            if item["balance"] is not None:
                item["balance_value"] = _clean_num(item.get("balance_value", 0))
                item["balance_value_formatted"] = format_balance_val(item["balance_value"])

        opening_balance_base = opening_balance or 0
        opening_balance = _to_pack(opening_balance)
        running_balance = _to_pack(running_balance)
        total_in_period = _to_pack(total_in_period)
        total_out_period = _to_pack(total_out_period)

        pack_unit_cost = _clean_num(round(unit_cost * pack_size, 2)) if unit_cost > 0 else 0
        opening_price = pack_unit_cost
        opening_price_formatted = format_balance_val(opening_price)
        opening_value = _clean_num(round(opening_balance_base * unit_cost, 2))
        opening_value_formatted = format_balance_val(opening_value)
        pack_note = f"หน่วยนับในบัญชี: {pack_unit} (1 {pack_unit} = {_clean_num(pack_size)} {base_unit})"
    elif pack_size and pack_size > 1:
        pack_note = f"หน่วยนับในบัญชี: {base_unit} (หน่วยย่อย | 1 {pack_unit} = {_clean_num(pack_size)} {base_unit})"

    conn.close()
    return {
        "pack_size": pack_size or None,
        "pack_unit": pack_unit,
        "base_unit": base_unit,
        "unit_mode": "pack" if use_pack else "unit",
        "pack_note": pack_note,
        "drug": drug,
        "opening_fiscal_year": (drug.get("opening_fiscal_year") or "").strip(),
        "opening_balance": opening_balance,
        "opening_price": opening_price,
        "opening_price_formatted": opening_price_formatted,
        "opening_value": opening_value,
        "opening_value_formatted": opening_value_formatted,
        "opening_clamped": opening_clamped,
        "unit_cost": opening_price,
        "closing_balance": running_balance,
        "total_in": _clean_num(total_in_period),
        "total_out": _clean_num(total_out_period),
        "transactions": items,
        "start_date": start_date or "",
        "end_date": end_date or ""
    }


def get_daily_requisition_available_dates():
    """Dates that have (non-cancelled) dispensing or stock-in records, newest first."""
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT dt, SUM(cnt) as count FROM (
            SELECT substr(created_at, 1, 10) as dt, count(*) as cnt FROM dispensing_logs
              WHERE (is_voided IS NULL OR is_voided = 0) GROUP BY dt
            UNION ALL
            SELECT substr(created_at, 1, 10) as dt, count(*) as cnt FROM stock_in_logs
              WHERE (is_voided IS NULL OR is_voided = 0) GROUP BY dt
        )
        WHERE dt IS NOT NULL AND dt != ''
        GROUP BY dt
        ORDER BY dt DESC
    """)
    rows = cursor.fetchall()
    conn.close()
    return [{"date": r["dt"], "count": r["count"]} for r in rows if r["dt"]]


def get_daily_requisition_data(date_str: str = None):
    """
    Aggregated daily requisition data for 'ใบเบิกเวชภัณฑ์ยาและเวชภัณฑ์มิใช่ยา'.
    Uses only real, non-cancelled records of the chosen day. 'คงเหลือ' is the balance recorded at the end of
    that day (balance_after of the last movement), not today's stock.
    """
    date_str = normalize_ymd(date_str) or datetime.now(BANGKOK_TZ).strftime("%Y-%m-%d")

    thai_months = ["", "มกราคม", "กุมภาพันธ์", "มีนาคม", "เมษายน", "พฤษภาคม", "มิถุนายน",
                   "กรกฎาคม", "สิงหาคม", "กันยายน", "ตุลาคม", "พฤศจิกายน", "ธันวาคม"]
    thai_months_short = ["", "ม.ค.", "ก.พ.", "มี.ค.", "เม.ย.", "พ.ค.", "มิ.ย.",
                         "ก.ค.", "ส.ค.", "ก.ย.", "ต.ค.", "พ.ย.", "ธ.ค."]
    y, m, d = (int(p) for p in date_str.split("-"))
    day_str, month_name, month_short, year_be = str(d), thai_months[m], thai_months_short[m], str(y + 543)

    conn = get_db()
    cursor = conn.cursor()
    start_ts = f"{date_str} 00:00:00"
    end_ts = f"{date_str} 23:59:59"

    cursor.execute("""
        SELECT stock_in_logs.id, stock_in_logs.drug_id,
               COALESCE(drugs.name, stock_in_logs.drug_name, 'เวชภัณฑ์ไม่ระบุชื่อ') AS drug_name,
               COALESCE(drugs.generic_name, '') AS generic_name,
               COALESCE(drugs.unit, 'หน่วย') AS unit,
               stock_in_logs.quantity, stock_in_logs.balance_after, stock_in_logs.created_at
        FROM stock_in_logs
        LEFT JOIN drugs ON stock_in_logs.drug_id = drugs.id
        WHERE stock_in_logs.created_at >= ? AND stock_in_logs.created_at <= ?
          AND (stock_in_logs.is_voided IS NULL OR stock_in_logs.is_voided = 0)
        ORDER BY stock_in_logs.created_at ASC, stock_in_logs.id ASC
    """, (start_ts, end_ts))
    raw_stock_ins = [dict(r) for r in cursor.fetchall()]

    cursor.execute("""
        SELECT dispensing_logs.id, dispensing_logs.drug_id,
               COALESCE(drugs.name, dispensing_logs.drug_name, 'เวชภัณฑ์ไม่ระบุชื่อ') AS drug_name,
               COALESCE(drugs.generic_name, '') AS generic_name,
               COALESCE(drugs.unit, 'หน่วย') AS unit,
               dispensing_logs.quantity, dispensing_logs.balance_after, dispensing_logs.created_at
        FROM dispensing_logs
        LEFT JOIN drugs ON dispensing_logs.drug_id = drugs.id
        WHERE (dispensing_logs.is_voided IS NULL OR dispensing_logs.is_voided = 0)
          AND dispensing_logs.created_at >= ? AND dispensing_logs.created_at <= ?
        ORDER BY dispensing_logs.created_at ASC, dispensing_logs.id ASC
    """, (start_ts, end_ts))
    raw_disp = [dict(r) for r in cursor.fetchall()]

    items_map = {}

    def _bucket(row):
        name = (row.get("generic_name") or row.get("drug_name") or "").strip()
        key = row["drug_id"] if row["drug_id"] else name
        if key not in items_map:
            items_map[key] = {
                "drug_id": row["drug_id"],
                "name": row["generic_name"] or row["drug_name"],
                "unit": row["unit"] or "หน่วย",
                "qty_requested": "",
                "qty_dispensed": "",
                "remaining_stock": "",
                "notes": "",
                "_last": ("", -1, 0),
            }
        return items_map[key]

    def _touch(it, row, type_rank=0):
        # remember the balance recorded by the latest movement of the day
        marker = (row["created_at"], type_rank, row["id"])
        if row.get("balance_after") is not None and marker >= it["_last"]:
            it["remaining_stock"] = _clean_num(row["balance_after"])
            it["_last"] = marker

    for sin in raw_stock_ins:
        it = _bucket(sin)
        it["qty_requested"] = _clean_num((it["qty_requested"] or 0) + (sin.get("quantity") or 0))
        _touch(it, sin, 0)

    for log in raw_disp:
        it = _bucket(log)
        it["qty_dispensed"] = _clean_num((it["qty_dispensed"] or 0) + (log.get("quantity") or 0))
        _touch(it, log, 1)

    # Recompute exact chronological end-of-day remaining stock (handles backdated/edited entries cleanly)
    not_voided = "(is_voided IS NULL OR is_voided = 0)"
    for it in items_map.values():
        did = it.get("drug_id")
        if not did:
            continue
        cursor.execute("SELECT stock_qty FROM drugs WHERE id = ?", (did,))
        dr = cursor.fetchone()
        if not dr:
            continue
        cur_qty = float(dr[0] or 0.0)
        cursor.execute(f"SELECT COALESCE(SUM(quantity), 0) FROM stock_in_logs WHERE drug_id = ? AND created_at > ? AND {not_voided}", (did, end_ts))
        in_after = float(cursor.fetchone()[0] or 0.0)
        cursor.execute(f"SELECT COALESCE(SUM(quantity), 0) FROM dispensing_logs WHERE drug_id = ? AND created_at > ? AND {not_voided}", (did, end_ts))
        out_after = float(cursor.fetchone()[0] or 0.0)
        cursor.execute("SELECT COALESCE(SUM(quantity_delta), 0) FROM stock_adjustments WHERE drug_id = ? AND created_at > ?", (did, end_ts))
        adj_after = float(cursor.fetchone()[0] or 0.0)
        eod_bal = cur_qty - (in_after - out_after + adj_after)
        it["remaining_stock"] = _clean_num(max(0, eod_bal))
    conn.close()

    items = list(items_map.values())
    for it in items:
        it.pop("_last", None)

    tot_val = sum(float(it["qty_dispensed"] or 0) for it in items)
    total_dispensed = _clean_num(tot_val)

    return {
        "date": date_str,
        "day": day_str,
        "month_thai": month_name,
        "month_short": month_short,
        "year_be": year_be,
        "items": items,
        "total_items": len(items),
        "total_dispensed_qty": total_dispensed,
        "hospital_name": Config.ORG_NAME,
        "requester_name": Config.ORG_REQUESTER_NAME,
        "requester_title": Config.ORG_REQUESTER_TITLE,
        "dispenser_name": Config.ORG_DISPENSER_NAME,
        "dispenser_title": Config.ORG_DISPENSER_TITLE,
        "authorizer_name": Config.ORG_AUTHORIZER_NAME,
        "authorizer_title": Config.ORG_AUTHORIZER_TITLE,
        "receiver_name": Config.ORG_RECEIVER_NAME,
        "receiver_title": Config.ORG_RECEIVER_TITLE,
        "has_records": len(items) > 0
    }


# ─────────────────────────────────────────────────────────────
# Category Master Management (CRUD)
# ─────────────────────────────────────────────────────────────

def get_categories():
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT c.id, c.name, c.color, COUNT(d.id) as drug_count
        FROM categories c
        LEFT JOIN drugs d ON d.category = c.name
        GROUP BY c.id, c.name, c.color
        ORDER BY c.id ASC
    """)
    cats = [dict(r) for r in cursor.fetchall()]
    conn.close()
    return cats

def add_category(name, color="teal"):
    name = (name or "").strip()
    if not name:
        return False, "ชื่อหมวดหมู่ต้องไม่ว่างเปล่า"
    conn = get_db()
    cursor = conn.cursor()
    try:
        cursor.execute("INSERT INTO categories (name, color) VALUES (?, ?)", (name, color or "teal"))
        conn.commit()
        new_id = cursor.lastrowid
        conn.close()
        return True, {"id": new_id, "name": name, "color": color or "teal", "drug_count": 0}
    except sqlite3.IntegrityError:
        conn.close()
        return False, "มีหมวดหมู่นี้อยู่ในระบบแล้ว"
    except Exception as e:
        conn.close()
        return False, str(e)

def update_category(cat_id, new_name, color=None):
    new_name = (new_name or "").strip()
    if not new_name:
        return False, "ชื่อหมวดหมู่ต้องไม่ว่างเปล่า"
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT name, color FROM categories WHERE id = ?", (cat_id,))
    row = cursor.fetchone()
    if not row:
        conn.close()
        return False, "ไม่พบหมวดหมู่นี้"
    old_name = row["name"]
    target_color = color if color is not None else row["color"]
    try:
        cursor.execute("UPDATE categories SET name = ?, color = ? WHERE id = ?", (new_name, target_color, cat_id))
        if old_name != new_name:
            cursor.execute("UPDATE drugs SET category = ? WHERE category = ?", (new_name, old_name))
        conn.commit()
        conn.close()
        return True, {"id": cat_id, "name": new_name, "color": target_color}
    except sqlite3.IntegrityError:
        conn.close()
        return False, "ชื่อหมวดหมู่นี้ซ้ำกับที่มีอยู่แล้ว"
    except Exception as e:
        conn.close()
        return False, str(e)

def delete_category(cat_id, fallback_name="ทั่วไป"):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT name FROM categories WHERE id = ?", (cat_id,))
    row = cursor.fetchone()
    if not row:
        conn.close()
        return False, "ไม่พบหมวดหมู่นี้"
    old_name = row["name"]
    cursor.execute("DELETE FROM categories WHERE id = ?", (cat_id,))
    # Reassign affected drugs to fallback category
    cursor.execute("UPDATE drugs SET category = ? WHERE category = ?", (fallback_name, old_name))
    conn.commit()
    conn.close()
    return True, f"ลบหมวดหมู่ {old_name} สำเร็จ"

def perform_db_backup(backup_type='auto'):
    """
    Safely backup the SQLite database using the online backup API.
    Does not lock reads/writes and creates a standalone .db copy.
    """
    backup_dir = Path("backups")
    backup_dir.mkdir(parents=True, exist_ok=True)
    
    timestamp = datetime.now(BANGKOK_TZ).strftime("%Y%m%d_%H%M%S")
    backup_filename = f"pharmacy_{backup_type}_{timestamp}.db"
    backup_path = backup_dir / backup_filename
    
    try:
        source_conn = get_db()
        dest_conn = sqlite3.connect(str(backup_path))
        with dest_conn:
            source_conn.backup(dest_conn)
        dest_conn.close()
        source_conn.close()
        
        # Cleanup old backups (keep last 14)
        all_backups = sorted(list(backup_dir.glob("pharmacy_*.db")), key=lambda p: p.stat().st_mtime, reverse=True)
        if len(all_backups) > 14:
            for old_bk in all_backups[14:]:
                try:
                    old_bk.unlink()
                except Exception:
                    pass
                    
        return {
            "success": True,
            "filename": backup_filename,
            "path": str(backup_path),
            "size_bytes": backup_path.stat().st_size,
            "created_at": get_now_str()
        }
    except Exception as e:
        return {
            "success": False,
            "error": str(e)
        }

def list_db_backups():
    """
    List all available database backup files with size and creation dates.
    """
    backup_dir = Path("backups")
    if not backup_dir.exists():
        return []
    
    backups = []
    for f in sorted(backup_dir.glob("pharmacy_*.db"), key=lambda p: p.stat().st_mtime, reverse=True):
        stat = f.stat()
        dt_str = datetime.fromtimestamp(stat.st_mtime, BANGKOK_TZ).strftime("%Y-%m-%d %H:%M:%S")
        size_kb = round(stat.st_size / 1024, 1)
        backups.append({
            "filename": f.name,
            "size_kb": size_kb,
            "created_at": dt_str
        })
    return backups

def adjust_drug_stock_total(drug_id: int, target_stock: float, reason: str = "แก้ไขยอดคงเหลือจากหน้าแก้ไขข้อมูลยา",
                            adjusted_by: str = "ผู้ดูแลระบบคลังยา"):
    """
    Atomically adjust a drug's current stock_qty to `target_stock`, synchronizing `drug_lots`
    and recording a `stock_adjustments` ledger entry so Stock Card and lot totals stay exact.
    """
    try:
        target_val = float(target_stock)
    except (TypeError, ValueError):
        return False, "จำนวนสต็อกต้องเป็นตัวเลข"
    if target_val < 0:
        return False, "จำนวนสต็อกต้องไม่ติดลบ"
    target_val = _clean_num(target_val)

    with _db_write_lock:
        conn = get_db()
        cursor = conn.cursor()
        now_str = get_now_str()
        try:
            with conn:
                cursor.execute("SELECT * FROM drugs WHERE id = ?", (drug_id,))
                d_row = cursor.fetchone()
                if not d_row:
                    conn.rollback()
                    return False, "ไม่พบข้อมูลยา"
                drug = dict(d_row)
                cur_stock = float(drug.get("stock_qty") or 0.0)
                delta = round(target_val - cur_stock, 6)
                if abs(delta) <= 1e-9:
                    return True, {"drug_id": drug_id, "delta": 0, "stock_qty": target_val}

                cursor.execute("UPDATE drugs SET stock_qty = ?, updated_at = ? WHERE id = ?", (target_val, now_str, drug_id))
                adj_lot = drug.get("lot_number") or ""
                if delta > 0:
                    cursor.execute("""
                        SELECT id, lot_number FROM drug_lots
                        WHERE drug_id = ? AND is_active = 1
                        ORDER BY CASE WHEN expiry_date IS NULL OR expiry_date = '' THEN 1 ELSE 0 END,
                                 expiry_date ASC, id ASC
                        LIMIT 1
                    """, (drug_id,))
                    lot_row = cursor.fetchone()
                    if lot_row:
                        cursor.execute("""
                            UPDATE drug_lots
                            SET stock_qty = stock_qty + ?, initial_qty = initial_qty + ?, updated_at = ?
                            WHERE id = ?
                        """, (_clean_num(delta), _clean_num(delta), now_str, lot_row[0]))
                        adj_lot = lot_row[1] or adj_lot
                    else:
                        adj_lot = adj_lot.strip() or f"LOT-{datetime.now(BANGKOK_TZ).strftime('%y%m%d')}"
                        drug_code = drug.get("code") or ""
                        cursor.execute("""
                            INSERT INTO drug_lots (
                                drug_id, lot_number, stock_qty, initial_qty, cost_per_unit,
                                expiry_date, location, qr_payload, notes, created_at, updated_at, is_active
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
                        """, (
                            drug_id, adj_lot, _clean_num(delta), _clean_num(delta),
                            float(drug.get("cost") or 0.0), drug.get("expiry_date") or "",
                            drug.get("location") or "", f"{drug_code}#{adj_lot}" if drug_code else adj_lot,
                            reason, now_str, now_str
                        ))
                else:
                    rem = abs(delta)
                    cursor.execute("""
                        SELECT id, stock_qty, lot_number FROM drug_lots
                        WHERE drug_id = ? AND is_active = 1 AND stock_qty > 0
                        ORDER BY CASE WHEN expiry_date IS NULL OR expiry_date = '' THEN 1 ELSE 0 END,
                                 expiry_date ASC, id ASC
                    """, (drug_id,))
                    lots = cursor.fetchall()
                    if lots:
                        adj_lot = lots[0][2] or adj_lot
                    for l_id, l_qty, _ in lots:
                        if rem <= 1e-9:
                            break
                        take = min(float(l_qty), rem)
                        cursor.execute("""
                            UPDATE drug_lots
                            SET stock_qty = MAX(0, stock_qty - ?), updated_at = ?
                            WHERE id = ?
                        """, (_clean_num(take), now_str, l_id))
                        rem -= take

                cursor.execute("""
                    INSERT INTO stock_adjustments (
                        drug_id, lot_number, quantity_delta, reason, adjusted_by, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                """, (drug_id, adj_lot or "", _clean_num(delta), reason, adjusted_by, now_str))

                _recalc_drug_weighted_cost_in_tx(cursor, drug_id, fallback_cost=drug.get("cost"), now_str=now_str)
                sync_drug_master_fefo(drug_id, conn=conn)
                _recompute_drug_log_balances_in_tx(cursor, drug_id)

            return True, {"drug_id": drug_id, "delta": _clean_num(delta), "stock_qty": target_val}
        except Exception as e:
            conn.rollback()
            return False, f"ไม่สามารถปรับยอดคงเหลือได้: {e}"
        finally:
            conn.close()


def set_opening_balance(drug_id: int, new_opening_qty: float, fiscal_year: str = None,
                        start_date: str = None, end_date: str = None,
                        adjusted_by: str = "ผู้ดูแลระบบคลังยา"):
    """
    Set the opening balance (ยอดยกมา) for a drug as of `start_date` and optionally update
    its `opening_fiscal_year`. Adjusts current `stock_qty` and `drug_lots` atomically, and
    records a `stock_adjustments` entry just before `start_date` so Stock Card math remains exact.
    """
    try:
        target_opening = float(new_opening_qty)
    except (TypeError, ValueError):
        return False, "จำนวนยอดยกมาต้องเป็นตัวเลข"
    if not math.isfinite(target_opening) or target_opening < 0:
        return False, "ยอดยกมาต้องไม่ติดลบ"
    target_opening = _clean_num(target_opening)

    now_dt = datetime.now(BANGKOK_TZ)
    fy_start_year = now_dt.year if now_dt.month >= 10 else now_dt.year - 1
    start_date = normalize_ymd(start_date) or f"{fy_start_year}-10-01"
    end_date = normalize_ymd(end_date) or now_dt.strftime("%Y-%m-%d")
    if start_date > end_date:
        start_date, end_date = end_date, start_date
    start_ts = f"{start_date} 00:00:00"
    end_ts = f"{end_date} 23:59:59"
    adj_ts = (datetime.strptime(start_date, "%Y-%m-%d") - timedelta(seconds=1)).strftime("%Y-%m-%d %H:%M:%S")

    fy = str(fiscal_year).strip() if fiscal_year is not None else None

    with _db_write_lock:
        conn = get_db()
        cursor = conn.cursor()
        now_str = get_now_str()
        try:
            with conn:
                cursor.execute("SELECT * FROM drugs WHERE id = ?", (drug_id,))
                d_row = cursor.fetchone()
                if not d_row:
                    conn.rollback()
                    return False, "ไม่พบข้อมูลยา"
                drug = dict(d_row)

                not_voided = "(is_voided IS NULL OR is_voided = 0)"

                def _sum_range(table, col, extra="", ge_ts=None, le_ts=None, gt_ts=None):
                    q = f"SELECT COALESCE(SUM({col}), 0) FROM {table} WHERE drug_id = ? {extra}"
                    params = [drug_id]
                    if ge_ts:
                        q += " AND created_at >= ?"
                        params.append(ge_ts)
                    if le_ts:
                        q += " AND created_at <= ?"
                        params.append(le_ts)
                    if gt_ts:
                        q += " AND created_at > ?"
                        params.append(gt_ts)
                    cursor.execute(q, params)
                    return float(cursor.fetchone()[0] or 0.0)

                in_p = _sum_range("stock_in_logs", "quantity", f"AND {not_voided}", ge_ts=start_ts, le_ts=end_ts)
                out_p = _sum_range("dispensing_logs", "quantity", f"AND {not_voided}", ge_ts=start_ts, le_ts=end_ts)
                adj_p = _sum_range("stock_adjustments", "quantity_delta", ge_ts=start_ts, le_ts=end_ts)

                in_a = _sum_range("stock_in_logs", "quantity", f"AND {not_voided}", gt_ts=end_ts)
                out_a = _sum_range("dispensing_logs", "quantity", f"AND {not_voided}", gt_ts=end_ts)
                adj_a = _sum_range("stock_adjustments", "quantity_delta", gt_ts=end_ts)

                cur_stock = float(drug.get("stock_qty") or 0.0)
                raw_old_opening = cur_stock - (in_p - out_p + adj_p) - (in_a - out_a + adj_a)
                effective_old_opening = max(0.0, raw_old_opening)
                delta = round(target_opening - effective_old_opening, 6)

                if cur_stock + delta < -1e-9:
                    conn.rollback()
                    min_allowed = _clean_num(max(0.0, effective_old_opening - cur_stock))
                    return False, f"ไม่สามารถลดยอดยกมาเหลือ {_clean_num(target_opening)} ได้ เพราะมียอดจ่ายออกไปแล้ว (ตั้งต่ำสุดได้ {min_allowed})"

                if fy:
                    cursor.execute("UPDATE drugs SET opening_fiscal_year = ?, updated_at = ? WHERE id = ?", (fy, now_str, drug_id))

                new_stock = _clean_num(max(0.0, cur_stock + delta))
                if abs(delta) > 1e-9:
                    cursor.execute("UPDATE drugs SET stock_qty = ?, updated_at = ? WHERE id = ?", (new_stock, now_str, drug_id))

                    if delta > 0:
                        cursor.execute("""
                            SELECT id, stock_qty, initial_qty, lot_number FROM drug_lots
                            WHERE drug_id = ? AND is_active = 1
                            ORDER BY CASE WHEN expiry_date IS NULL OR expiry_date = '' THEN 1 ELSE 0 END,
                                     expiry_date ASC, id ASC
                            LIMIT 1
                        """, (drug_id,))
                        lot_row = cursor.fetchone()
                        if lot_row:
                            cursor.execute("""
                                UPDATE drug_lots
                                SET stock_qty = stock_qty + ?, initial_qty = initial_qty + ?, updated_at = ?
                                WHERE id = ?
                            """, (_clean_num(delta), _clean_num(delta), now_str, lot_row[0]))
                            adj_lot = lot_row[3] or ""
                        else:
                            adj_lot = (drug.get("lot_number") or "").strip() or "LOT-OPENING"
                            drug_code = drug.get("code") or ""
                            cursor.execute("""
                                INSERT INTO drug_lots (
                                    drug_id, lot_number, stock_qty, initial_qty, cost_per_unit,
                                    expiry_date, location, qr_payload, notes, created_at, updated_at, is_active
                                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
                            """, (
                                drug_id, adj_lot, _clean_num(delta), _clean_num(delta),
                                float(drug.get("cost") or 0.0), drug.get("expiry_date") or "",
                                drug.get("location") or "", f"{drug_code}#{adj_lot}" if drug_code else adj_lot,
                                "ยอดยกมา", now_str, now_str
                            ))
                    else:
                        rem = abs(delta)
                        cursor.execute("""
                            SELECT id, stock_qty, lot_number FROM drug_lots
                            WHERE drug_id = ? AND is_active = 1 AND stock_qty > 0
                            ORDER BY CASE WHEN expiry_date IS NULL OR expiry_date = '' THEN 1 ELSE 0 END,
                                     expiry_date ASC, id ASC
                        """, (drug_id,))
                        lots = cursor.fetchall()
                        adj_lot = lots[0][2] if lots else (drug.get("lot_number") or "")
                        for l_id, l_qty, _ in lots:
                            if rem <= 1e-9:
                                break
                            take = min(float(l_qty), rem)
                            cursor.execute("""
                                UPDATE drug_lots
                                SET stock_qty = MAX(0, stock_qty - ?), updated_at = ?
                                WHERE id = ?
                            """, (_clean_num(take), now_str, l_id))
                            rem -= take

                    fy_label = fy or (drug.get("opening_fiscal_year") or "-")
                    cursor.execute("""
                        INSERT INTO stock_adjustments (
                            drug_id, lot_number, quantity_delta, reason, adjusted_by, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?)
                    """, (
                        drug_id, adj_lot or "", _clean_num(delta),
                        f"แก้ไขยอดยกมา (ปีงบ {fy_label})", adjusted_by, adj_ts
                    ))

                    _recalc_drug_weighted_cost_in_tx(cursor, drug_id, fallback_cost=drug.get("cost"), now_str=now_str)
                    sync_drug_master_fefo(drug_id, conn=conn)
                    _recompute_drug_log_balances_in_tx(cursor, drug_id)

            return True, {
                "drug_id": drug_id,
                "drug_name": drug.get("name", ""),
                "unit": drug.get("unit", "หน่วย"),
                "old_opening": _clean_num(max(0.0, raw_old_opening)),
                "new_opening": target_opening,
                "delta": _clean_num(delta),
                "new_stock_qty": new_stock,
                "fiscal_year": fy or (drug.get("opening_fiscal_year") or ""),
                "start_date": start_date,
                "end_date": end_date,
            }
        except Exception as e:
            conn.rollback()
            return False, f"เกิดข้อผิดพลาดในการบันทึกยอดยกมา: {e}"
        finally:
            conn.close()


# Initialize on module import
init_db()

# Auto-backup check on startup (once a day)
try:
    today_prefix = datetime.now(BANGKOK_TZ).strftime("pharmacy_auto_%Y%m%d")
    backup_dir = Path("backups")
    has_today = any(f.name.startswith(today_prefix) for f in backup_dir.glob("pharmacy_auto_*.db")) if backup_dir.exists() else False
    if not has_today:
        perform_db_backup('auto')
except Exception:
    pass
