"""
🏥 Pharmacy Stock Management & Dispensing System
Flask Application Entry Point
"""

import sys
import os
import re
import json
import math
import sqlite3
import logging
import secrets
import urllib.parse
import urllib.request
from pathlib import Path
from datetime import datetime
from flask import Flask, request, jsonify, render_template, send_from_directory, redirect, send_file, make_response, session
from io import BytesIO
from markupsafe import escape as _md_escape
from config import Config, fiscal_year_be
import database
from google_sync import google_sync
from line_service import line_bot
from ocr_service import parse_drug_from_image

BASE_DIR = Path(__file__).parent

def _now_bkk():
    return datetime.now(database.BANGKOK_TZ)

def _json_dict():
    d = request.get_json(silent=True)
    return d if isinstance(d, dict) else {}

def _is_finite_num(val):
    try:
        return math.isfinite(float(val))
    except (TypeError, ValueError):
        return False

# Safe UTF-8 on Windows
if hasattr(sys.stdout, 'reconfigure'):
    try:
        sys.stdout.reconfigure(encoding='utf-8')
    except Exception:
        pass

app = Flask(
    __name__,
    template_folder=str(Path(__file__).parent / "templates"),
    static_folder=str(Path(__file__).parent / "static")
)
app.config.from_object(Config)
app.secret_key = Config.SECRET_KEY
app.config["TEMPLATES_AUTO_RELOAD"] = True
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["SESSION_COOKIE_SECURE"] = Config.COOKIE_SECURE   # set COOKIE_SECURE=1 when served over HTTPS
app.config["MAX_CONTENT_LENGTH"] = 16 * 1024 * 1024          # reject uploads larger than 16 MB
app.jinja_env.auto_reload = True

logger = logging.getLogger("pharmacy_app")
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

# ─────────────────────────────────────────────────────────────
# Auth: Login Required Decorator
# ─────────────────────────────────────────────────────────────

from functools import wraps
import hmac
import ipaddress
import threading
import time

# Legacy fallback so existing installs keep working. Set STAFF_PASSCODE in .env to replace it.
_LEGACY_DEFAULT_PASSCODE = 'otwxc8x'
if not os.environ.get('STAFF_PASSCODE'):
    logging.getLogger("pharmacy_app").warning(
        "STAFF_PASSCODE is not set: using the built-in default passcode. Set STAFF_PASSCODE in .env before exposing this server.")

_failed_passcodes = {}          # key -> list of failure timestamps
_failed_lock = threading.Lock()
_FAIL_WINDOW_SEC = 300
_FAIL_LIMIT_PER_IP = 5
_FAIL_LIMIT_GLOBAL = 40

def _is_trusted_proxy(addr: str) -> bool:
    if not addr:
        return False
    try:
        ip = ipaddress.ip_address(addr.strip())
        return ip.is_loopback or ip.is_private or ip.is_link_local
    except ValueError:
        return False

def _client_ip() -> str:
    remote = (request.remote_addr or '').strip()
    if _is_trusted_proxy(remote):
        cf_ip = (request.headers.get('CF-Connecting-IP') or '').strip()
        fwd = (request.headers.get('X-Forwarded-For') or '').split(',')[0].strip()
        cand = cf_ip or fwd
        if cand:
            return f"{remote}:{cand}"
    return remote or 'unknown'

def _passcode_rate_limited() -> bool:
    now = time.time()
    with _failed_lock:
        for k in list(_failed_passcodes):
            _failed_passcodes[k] = [t for t in _failed_passcodes[k] if now - t < _FAIL_WINDOW_SEC]
            if not _failed_passcodes[k]:
                del _failed_passcodes[k]
        per_ip = len(_failed_passcodes.get(_client_ip(), []))
        total = sum(len(v) for v in _failed_passcodes.values())
    return per_ip >= _FAIL_LIMIT_PER_IP or total >= _FAIL_LIMIT_GLOBAL

def _passcode_ok(code) -> bool:
    """Constant-time passcode check with brute-force throttling. Failed attempts are counted."""
    code = (code or '').strip()
    if not code:
        return False
    if _passcode_rate_limited():
        return False
    expected = (os.environ.get('STAFF_PASSCODE') or _LEGACY_DEFAULT_PASSCODE).strip()
    if hmac.compare_digest(code.encode('utf-8'), expected.encode('utf-8')):
        return True
    with _failed_lock:
        _failed_passcodes.setdefault(_client_ip(), []).append(time.time())
    return False

def _safe_next(url, default='/') -> str:
    """Only allow same-site relative redirects (blocks //evil.com, /\\evil.com, absolute URLs)."""
    url = (url or '').strip()
    if (not url.startswith('/') or url.startswith('//') or '\\' in url
            or any(ord(c) < 32 for c in url)):
        return default
    return url

def _int_arg(name, default, lo=1, hi=1000):
    """Parse an integer query parameter safely and clamp it to [lo, hi]."""
    try:
        val = int(request.args.get(name, default))
    except (TypeError, ValueError):
        val = default
    return max(lo, min(hi, val))

def _clean_text(value, max_len=200) -> str:
    """Trim, drop control characters and cap the length of free text coming from the browser."""
    text = "".join(ch for ch in str(value or "") if ch == "\n" or ord(ch) >= 32).strip()
    return text[:max_len]

def _clean_channel(value, default: str) -> str:
    """Channel labels are short UPPER_SNAKE tokens (WEB_MANUAL, QR_SCAN, ...). Anything else falls back to default."""
    v = str(value or "").strip().upper()
    return v if re.fullmatch(r"[A-Z0-9_]{1,30}", v) else default

def _strip_code_query_url() -> str:
    parsed = urllib.parse.urlsplit(request.full_path if request.query_string else request.path)
    pairs = [(k, v) for k, v in urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
             if k.lower() not in ('code', 'passcode')]
    clean_q = urllib.parse.urlencode(pairs)
    return parsed.path + (f"?{clean_q}" if clean_q else "")

def login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        code = (request.args.get('code') or request.args.get('passcode') or '').strip()
        if code and not session.get('user_email') and _passcode_ok(code):
            session['user_email'] = 'admin@pharmacore.clinic'
            session['user_name'] = 'ผู้ดูแลระบบคลังยา (Admin)'
            session['user_picture'] = '/static/uploads/drugs/app_icon_192.png'
            audit('LOGIN_PASSCODE', 'auth', '', 'admin@pharmacore.clinic', f'เข้าสู่ระบบด้วย Passcode ผ่านลิงก์ | IP: {_client_ip()}')
        if not session.get('user_email'):
            is_browser_download = (
                request.path.startswith('/api/auth/google/login')
                or request.path.startswith('/api/export/')
                or '/export-excel' in request.path
                or request.path.startswith('/api/system/backup/download/')
                or '/requisition' in request.path
            )
            if request.path.startswith('/api/') and not is_browser_download:
                return jsonify({"ok": False, "error": "กรุณาล็อกอินก่อนใช้งาน", "login_required": True}), 401
            next_target = request.full_path if request.query_string else request.path
            return redirect('/login?' + urllib.parse.urlencode({'next': next_target}))
        # Remove sensitive passcode query parameters from browser page URLs after login
        if (request.method == 'GET'
                and not request.path.startswith('/api/')
                and ('code' in request.args or 'passcode' in request.args)):
            return redirect(_strip_code_query_url())
        return f(*args, **kwargs)
    return decorated

def current_user() -> dict:
    """Return current session user info or empty dict."""
    return {
        "email": session.get('user_email', ''),
        "name": session.get('user_name', ''),
        "picture": session.get('user_picture', '')
    }

def audit(action: str, target_type: str = '', target_id='', target_name: str = '', detail: str = ''):
    """Helper to write audit log with current user & request IP."""
    u = current_user()
    ip = _client_ip()
    database.log_audit_action(
        user_email=u['email'] or 'anonymous',
        user_name=u['name'] or '',
        action=action,
        target_type=target_type,
        target_id=str(target_id),
        target_name=target_name,
        detail=detail,
        ip_address=ip
    )

@app.after_request
def disable_cache_for_dev(response):
    # Skip no-cache for file downloads — browsers refuse to save attachments with no-store
    if request.path.startswith("/api/export"):
        return response
    # Static assets: allow caching but always revalidate (ETag) so edits show up without re-downloading every time
    if request.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-cache"
        return response
    response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response

# ─────────────────────────────────────────────────────────────
# HTML Views
# ─────────────────────────────────────────────────────────────

@app.route("/")
@login_required
def index():
    u = current_user()
    return render_template("index.html", base_url=Config.BASE_URL, current_user=u)

@app.route("/scanner")
@login_required
def mobile_scanner():
    u = current_user()
    return render_template("index.html", initial_view="scanner", base_url=Config.BASE_URL, current_user=u)

def html_escape(value) -> str:
    """HTML-escape any value to a plain str (safe to embed in markup that is later rendered with |safe)."""
    return str(_md_escape("" if value is None else value))

def _save_workbook_safe(wb, target):
    """Save an openpyxl workbook after turning every 'formula' cell back into plain text.

    Names, lots, suppliers, notes ... come from users; openpyxl would store a value starting with '=' as a live
    formula (e.g. =HYPERLINK(...)). None of our exports use formulas, so every formula cell is text.
    """
    for ws in wb.worksheets:
        for row in ws.iter_rows():
            for cell in row:
                if cell.data_type == "f":
                    cell.data_type = "s"
    wb.save(target)


def summarize_quantities(logs):
    """Total quantity per unit, e.g. [('เม็ด', 10), ('ขวด', 2)]. Different units are never added together."""
    totals = {}
    for l in logs:
        unit = (l.get("unit") or "หน่วย").strip() or "หน่วย"
        totals[unit] = totals.get(unit, 0) + float(l.get("quantity") or 0)
    return [(u, database._clean_num(v)) for u, v in totals.items()]


def _requisition_totals(logs):
    """Line amounts and totals for a requisition. Cancelled lines are listed but never counted."""
    total_price = 0.0
    for it in logs:
        price = float(it.get("price") or 0.0)
        qty = database._clean_num(it.get("quantity") or 0)
        sub_total = price * qty
        it["price_val"] = price
        it["price_formatted"] = f"{price:,.2f}"
        it["subtotal_val"] = sub_total
        it["subtotal_formatted"] = f"{sub_total:,.2f}"
        if not it.get("is_voided"):
            total_price += sub_total
    active = [l for l in logs if not l.get("is_voided")]
    units = summarize_quantities(active)
    if len(units) <= 1:
        unit = units[0][0] if units else "หน่วย"
        qty = units[0][1] if units else 0
        qty_thai = number_to_thai_text(qty) + f" {unit}ถ้วน"
    else:
        qty, unit = None, ""
        qty_thai = " และ ".join(f"{number_to_thai_text(q)}{u}" for u, q in units) + "ถ้วน"
    return {
        "total_price": total_price,
        "total_price_formatted": f"{total_price:,.2f}",
        "total_price_thai": thai_baht_text(total_price),
        "qty_units": units,
        "total_qty": qty,
        "primary_unit": unit,
        "total_qty_thai": qty_thai,
        "active_count": len(active),
    }


def format_packaging_size(drug):
    if not drug:
        return "1*500 's"
    packaging = (drug.get("packaging") or "").strip()
    if packaging:          # e.g. "10x10" typed in the drug form wins over any guess from the strength
        return packaging
    strength = (drug.get("strength") or "").strip()
    if strength:
        cleaned = re.sub(r'\s*(เม็ด|ขวด|แคปซูล|ซอง|หลอด|ตลับ|กล่อง|ชิ้น|แผง)', '', strength).strip()
        if cleaned:
            return cleaned
    name = drug.get("name", "")
    m = re.search(r'(\d+(?:\.\d+)?\s*(?:mg|g|ml|mcg|มก\.?|มล\.?|%))', name, re.IGNORECASE)
    if m:
        return m.group(1)
    return "1*500 's"

@app.route("/stock-card")
@login_required
def stock_card_view():
    u = current_user()
    drugs = database.get_all_drugs()
    
    selected_drug_id = request.args.get("drug_id")
    try:
        selected_drug_id = int(selected_drug_id) if selected_drug_id else (drugs[0]["id"] if drugs else None)
    except (ValueError, TypeError):
        selected_drug_id = drugs[0]["id"] if drugs else None

    now = _now_bkk()
    fy_start_year = now.year if now.month >= 10 else now.year - 1
    default_start = database.normalize_ymd(request.args.get("start_date")) or f"{fy_start_year}-10-01"
    default_end = database.normalize_ymd(request.args.get("end_date")) or now.strftime("%Y-%m-%d")
    unit_mode = (request.args.get("unit_mode") or "auto").strip().lower()

    card_data = database.get_stock_card_data(selected_drug_id, default_start, default_end, unit_mode=unit_mode) if selected_drug_id else None
    
    selected_drug = card_data["drug"] if card_data else None
    transactions = card_data["transactions"] if card_data else []
    opening_balance = card_data["opening_balance"] if card_data else 0

    for tx in transactions:
        tx["date_short"] = format_thai_date_short(tx["created_at"])
        # These strings are rendered with |safe in the template, so every DB value is HTML-escaped here
        lot = html_escape((tx.get("lot_number") or "").strip())
        exp = html_escape((tx.get("expiry_date") or "").strip())

        if lot and exp:
            lot_exp_display = f'<div style="line-height:1.25;"><div style="font-weight:600;">{lot}</div><div style="font-size:0.85em; color:#475569;">{exp}</div></div>'
        elif lot:
            lot_exp_display = f'<span style="font-weight:600;">{lot}</span>'
        elif exp:
            lot_exp_display = exp
        else:
            lot_exp_display = "-"

        if tx["type"] == "RECEIVE":
            sup = (tx.get("supplier") or "").strip()
            is_gpo = "GPO" in sup or "องค์การ" in sup
            is_carried = "ยอดยกมา" in sup or "ยกยอด" in sup
            qty_in = html_escape(tx.get("qty_in") or tx.get("quantity") or "-")
            if is_carried:
                tx["particulars_html"] = f'ยอดยกมา ({html_escape(sup)}) <span class="fill-text">{qty_in}</span>'
            elif is_gpo:
                tx["particulars_html"] = f'รับจาก..<span class="fill-text">{qty_in}</span>..GPO/..-..บริษัท/จ่าย..-..'
            else:
                tx["particulars_html"] = f'รับจาก...-..GPO/..<span class="fill-text">{qty_in}</span>..บริษัท/จ่าย..-..'
            tx["lot_exp_html"] = lot_exp_display
        elif tx["type"] == "ADJUST":
            amount = tx.get("qty_in") if tx.get("qty_in") is not None else -(tx.get("qty_out") or 0)
            sign = "+" if amount > 0 else ""
            tx["particulars_html"] = f'ปรับยอด ({html_escape(tx.get("recipient") or "")}) <span class="fill-text">{sign}{html_escape(amount)}</span>'
            tx["lot_exp_html"] = lot_exp_display if lot else "-"
        else:
            qty_out = html_escape(tx.get("qty_out") or tx.get("quantity") or "-")
            tx["particulars_html"] = f'รับจาก...-..GPO/..-..บริษัท/จ่าย..<span class="fill-text">{qty_out}</span>..'
            tx["lot_exp_html"] = lot_exp_display if lot else "-"

        tot_p = tx.get("total_price")
        p = tx.get("price")
        if tot_p is not None and tot_p != "":
            try:
                tx["total_price_formatted"] = f"{float(tot_p):,.2f}"
            except (ValueError, TypeError):
                tx["total_price_formatted"] = str(tot_p)
        elif p is not None and p != "":
            try:
                tx["price_formatted"] = f"{float(p):,.2f}"
            except (ValueError, TypeError):
                tx["price_formatted"] = str(p)

    opening_date_short = ""
    used_rows = 1 + len(transactions)
    empty_rows_count = max(0, 24 - used_rows)
    opening_value_formatted = card_data.get("opening_value_formatted", "0") if card_data else "0"
    opening_price_formatted = card_data.get("opening_price_formatted", opening_value_formatted) if card_data else "0"

    opening_lot = html_escape((selected_drug.get("lot_number") or "").strip()) if selected_drug else ""
    opening_exp = html_escape((selected_drug.get("expiry_date") or "").strip()) if selected_drug else ""
    if opening_lot and opening_exp:
        opening_lot_exp = f'<div style="line-height:1.25;"><div style="font-weight:600;">{opening_lot}</div><div style="font-size:0.85em; color:#475569;">{opening_exp}</div></div>'
    elif opening_lot:
        opening_lot_exp = f'<span style="font-weight:600;">{opening_lot}</span>'
    elif opening_exp:
        opening_lot_exp = opening_exp
    else:
        opening_lot_exp = "-"
    if card_data and not card_data.get("opening_balance"):
        opening_lot_exp = ""      # nothing carried over -> no lot / expiry to print

    param_fy = (request.args.get("fiscal_year") or "").strip()
    drug_fy = (selected_drug.get("opening_fiscal_year") or "").strip() if selected_drug else ""
    opening_fy = param_fy or drug_fy or str(fiscal_year_be(default_start) - 1)

    return render_template(
        "stock_card.html",
        drugs=drugs,
        selected_drug=selected_drug,
        start_date=default_start,
        end_date=default_end,
        opening_date_short=opening_date_short,
        opening_balance=opening_balance,
        opening_price_formatted=opening_price_formatted,
        opening_value_formatted=opening_value_formatted,
        opening_lot_exp=opening_lot_exp,
        transactions=transactions,
        empty_rows_count=empty_rows_count,
        packaging=format_packaging_size(selected_drug),
        opening_sign=Config.ORG_OPENING_SIGN,
        pack_note=(card_data or {}).get("pack_note", ""),
        hospital_name=Config.ORG_NAME,
        opening_fiscal_year=opening_fy,   # balance carried over from fiscal year
        unit_mode=(card_data or {}).get("unit_mode", "auto"),
        pack_size=(card_data or {}).get("pack_size"),
        pack_unit=(card_data or {}).get("pack_unit", ""),
        base_unit=(card_data or {}).get("base_unit", ""),
        current_user=u,
        base_url=Config.BASE_URL
    )

@app.route("/api/stock-card/data", methods=["GET"])
@login_required
def api_stock_card_data():
    drug_id = request.args.get("drug_id")
    if not drug_id:
        return jsonify({"ok": False, "error": "ไม่ระบุ drug_id"}), 400
    try:
        drug_id = int(drug_id)
    except ValueError:
        return jsonify({"ok": False, "error": "drug_id ไม่ถูกต้อง"}), 400
        
    start_date = request.args.get("start_date")
    end_date = request.args.get("end_date")
    unit_mode = (request.args.get("unit_mode") or "auto").strip().lower()
    data = database.get_stock_card_data(drug_id, start_date, end_date, unit_mode=unit_mode)
    if not data:
        return jsonify({"ok": False, "error": "ไม่พบข้อมูลยา"}), 404
        
    return jsonify({"ok": True, "data": data})

@app.route("/api/stock-card/export-excel", methods=["GET"])
@login_required
def export_stock_card_excel():
    drug_id = request.args.get("drug_id")
    if not drug_id:
        return jsonify({"ok": False, "error": "ไม่ระบุ drug_id"}), 400
    try:
        drug_id = int(drug_id)
    except ValueError:
        return jsonify({"ok": False, "error": "drug_id ไม่ถูกต้อง"}), 400

    start_date = request.args.get("start_date")
    end_date = request.args.get("end_date")
    unit_mode = (request.args.get("unit_mode") or "auto").strip().lower()
    opening_sign = request.args.get("opening_sign") if "opening_sign" in request.args else Config.ORG_OPENING_SIGN
    data = database.get_stock_card_data(drug_id, start_date, end_date, unit_mode=unit_mode)
    if not data:
        return jsonify({"ok": False, "error": "ไม่พบข้อมูลยา"}), 404

    drug = data["drug"]
    param_fy = (request.args.get("fiscal_year") or "").strip()
    drug_fy = (drug.get("opening_fiscal_year") or "").strip() if drug else ""
    norm_start = data.get("start_date") or database.normalize_ymd(start_date)
    fiscal_year_text = param_fy or drug_fy or str(fiscal_year_be(norm_start) - 1)
    transactions = data.get("transactions", [])
    
    import openpyxl
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    import io

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Stock Card"

    font_title = Font(name="Sarabun", size=14, bold=True)
    font_bold = Font(name="Sarabun", size=11, bold=True)
    font_regular = Font(name="Sarabun", size=11)
    align_center = Alignment(horizontal="center", vertical="center")
    align_left = Alignment(horizontal="left", vertical="center")
    align_right = Alignment(horizontal="right", vertical="center")
    border_thin = Border(left=Side(style='thin'), right=Side(style='thin'), top=Side(style='thin'), bottom=Side(style='thin'))
    fill_header = PatternFill(start_color="F1F5F9", end_color="F1F5F9", fill_type="solid")

    ws.merge_cells("A1:H1")
    ws["A1"] = "บัญชีรายการรับ-จ่าย/เวชภัณฑ์มิใช่ยา/วัสดุการแพทย์"
    ws["A1"].font = font_title
    ws["A1"].alignment = align_center

    ws.merge_cells("A2:H2")
    ws["A2"] = Config.ORG_NAME
    ws["A2"].font = font_bold
    ws["A2"].alignment = align_center

    ws.merge_cells("A3:H3")
    ws["A3"] = f"ชื่อสามัญ: {drug.get('generic_name') or drug.get('name')}     ขนาดบรรจุ: {format_packaging_size(drug)}     ลักษณะ: {drug.get('dosage_form', 'tablet')}"
    ws["A3"].font = font_regular
    ws["A3"].alignment = align_left

    headers = ["วัน/เดือน/ปี", "รายการ", "รับ", "จ่าย", "คงเหลือ", "ราคา", "lot/exp.", "ลงชื่อ"]
    for col_num, header in enumerate(headers, 1):
        cell = ws.cell(row=5, column=col_num, value=header)
        cell.font = font_bold
        cell.alignment = align_center
        cell.border = border_thin
        cell.fill = fill_header

    r_idx = 6
    ws.merge_cells(start_row=r_idx, start_column=1, end_row=r_idx, end_column=4)
    ws.cell(row=r_idx, column=1, value=f"ยอดยกมา จากปีงบประมาณ {fiscal_year_text}").alignment = align_center
    ws.cell(row=r_idx, column=1).font = font_bold
    unit_cost = (drug.get("cost") if (drug.get("cost") is not None and drug.get("cost") > 0) else (drug.get("price") or 0.0)) or 0.0
    opening_price_val = data.get("opening_price")
    if opening_price_val is None:
        opening_price_val = unit_cost
    try:
        op_num = float(opening_price_val)
        opening_price_cell = int(op_num) if op_num.is_integer() else round(op_num, 2)
    except (TypeError, ValueError):
        opening_price_cell = "-"
    if not opening_price_cell or opening_price_cell == 0:
        opening_price_cell = "-"

    ws.cell(row=r_idx, column=5, value=data["opening_balance"]).alignment = align_center
    op_p_cell = ws.cell(row=r_idx, column=6, value=opening_price_cell)
    op_p_cell.alignment = align_right
    if isinstance(opening_price_cell, float):
        op_p_cell.number_format = "#,##0.00"
    elif isinstance(opening_price_cell, int):
        op_p_cell.number_format = "#,##0"
    opening_lot = (drug.get("lot_number") or "").strip()
    opening_exp = (drug.get("expiry_date") or "").strip()
    if opening_lot and opening_exp:
        opening_lot_exp_val = f"{opening_lot}\n{opening_exp}"
    elif opening_lot:
        opening_lot_exp_val = opening_lot
    elif opening_exp:
        opening_lot_exp_val = opening_exp
    else:
        opening_lot_exp_val = "-"
    if not data.get("opening_balance"):
        opening_lot_exp_val = ""      # nothing carried over -> no lot / expiry
    cell_op_lot = ws.cell(row=r_idx, column=7, value=opening_lot_exp_val)
    # openpyxl style objects are immutable: assign a new Alignment instead of mutating one
    cell_op_lot.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    ws.cell(row=r_idx, column=8, value=opening_sign).alignment = align_center
    for c in range(1, 9):
        ws.cell(row=r_idx, column=c).border = border_thin
        if c > 4:
            ws.cell(row=r_idx, column=c).font = font_regular

    for tx in transactions:
        r_idx += 1
        d_short = format_thai_date_short(tx["created_at"])
        if tx["type"] == "RECEIVE":
            sup = (tx.get("supplier") or "").strip()
            is_gpo = "GPO" in sup or "องค์การ" in sup
            is_carried = "ยอดยกมา" in sup or "ยกยอด" in sup
            qty_in = tx.get("qty_in") or tx.get("quantity") or "-"
            if is_carried:
                part = f"ยอดยกมา ({sup}) {qty_in}"
            elif is_gpo:
                part = f"รับจาก...{qty_in}...GPO/...-.....บริษัท/จ่าย...-....."
            else:
                part = f"รับจาก...-.....GPO/...{qty_in}...บริษัท/จ่าย...-....."
        elif tx["type"] == "ADJUST":
            amount = tx.get("qty_in") if tx.get("qty_in") is not None else -(tx.get("qty_out") or 0)
            part = f"ปรับยอด ({tx.get('recipient') or ''}) {'+' if amount > 0 else ''}{amount}"
        else:
            qty_out = tx.get("qty_out") or tx.get("quantity") or "-"
            part = f"รับจาก...-.....GPO/...-.....บริษัท/จ่าย...{qty_out}....."

        tx_price_val = tx.get("balance_value")
        if tx_price_val is None or tx_price_val == "":
            tx_price_val = round(float(tx.get("balance") or 0) * float(tx.get("price") or unit_cost or 0), 2)
        try:
            tp_num = float(tx_price_val)
            bal_num_tx = float(tx.get("balance") or 0)
            if tp_num < 0 or (tp_num == 0 and bal_num_tx != 0):
                tx_price_cell = "-"
            elif tp_num == 0:
                tx_price_cell = 0
            elif tp_num.is_integer():
                tx_price_cell = int(tp_num)
            else:
                tx_price_cell = round(tp_num, 2)
        except (TypeError, ValueError):
            tx_price_cell = "-"

        ws.cell(row=r_idx, column=1, value=d_short).alignment = align_center
        ws.cell(row=r_idx, column=2, value=part).alignment = align_left
        ws.cell(row=r_idx, column=3, value=tx["qty_in"] if tx["qty_in"] is not None else "-").alignment = align_center
        ws.cell(row=r_idx, column=4, value=tx["qty_out"] if tx["qty_out"] is not None else "-").alignment = align_center
        ws.cell(row=r_idx, column=5, value=tx["balance"]).alignment = align_center
        p_cell = ws.cell(row=r_idx, column=6, value=tx_price_cell)
        p_cell.alignment = align_right
        if isinstance(tx_price_cell, float):
            p_cell.number_format = "#,##0.00"
        elif isinstance(tx_price_cell, int):
            p_cell.number_format = "#,##0"
        lot = (tx.get("lot_number") or "").strip()
        exp = (tx.get("expiry_date") or "").strip()
        if lot and exp:
            lot_exp = f"{lot}\n{exp}"
        elif lot:
            lot_exp = lot
        elif exp:
            lot_exp = exp
        else:
            lot_exp = "-"
        ws.cell(row=r_idx, column=7, value=lot_exp).alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        ws.cell(row=r_idx, column=8, value="").alignment = align_center

        for c in range(1, 9):
            ws.cell(row=r_idx, column=c).border = border_thin
            ws.cell(row=r_idx, column=c).font = font_regular

    ws.column_dimensions['A'].width = 14
    ws.column_dimensions['B'].width = 38
    ws.column_dimensions['C'].width = 10
    ws.column_dimensions['D'].width = 10
    ws.column_dimensions['E'].width = 12
    ws.column_dimensions['F'].width = 12
    ws.column_dimensions['G'].width = 16
    ws.column_dimensions['H'].width = 14

    output = io.BytesIO()
    _save_workbook_safe(wb, output)
    output.seek(0)

    filename = f"stock_card_{drug.get('code', 'drug')}_{_now_bkk().strftime('%Y%m%d')}.xlsx"
    return send_file(
        output,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        as_attachment=True,
        download_name=filename
    )

@app.route("/daily-requisition")
@login_required
def daily_requisition_view():
    u = current_user()
    now_dt = _now_bkk()
    default_date = database.normalize_ymd(request.args.get("date")) or now_dt.strftime("%Y-%m-%d")

    data = database.get_daily_requisition_data(default_date)
    available_dates = database.get_daily_requisition_available_dates()
    items = data["items"]
    empty_rows_count = max(0, 18 - len(items))

    return render_template(
        "daily_requisition.html",
        selected_date=default_date,
        req_day=data["day"],
        req_month=data["month_thai"],
        req_year=data["year_be"],
        items=items,
        empty_rows_count=empty_rows_count,
        has_records=data.get("has_records", len(items) > 0),
        available_dates=available_dates,
        hospital_name=data["hospital_name"],
        requester_name=data["requester_name"],
        requester_title=data["requester_title"],
        dispenser_name=data["dispenser_name"],
        dispenser_title=data["dispenser_title"],
        authorizer_name=data["authorizer_name"],
        authorizer_title=data["authorizer_title"],
        receiver_name=data["receiver_name"],
        receiver_title=data["receiver_title"],
        current_user=u,
        base_url=Config.BASE_URL
    )

@app.route("/api/daily-requisition/data", methods=["GET"])
@login_required
def api_daily_requisition_data():
    date_val = request.args.get("date")
    if date_val and not database.normalize_ymd(date_val):
        return jsonify({"ok": False, "error": "รูปแบบวันที่ไม่ถูกต้อง (ใช้ YYYY-MM-DD)"}), 400
    data = database.get_daily_requisition_data(date_val)
    if not data:
        return jsonify({"ok": False, "error": "ไม่พบข้อมูลสำหรับวันที่ระบุ"}), 404
    available_dates = database.get_daily_requisition_available_dates()
    return jsonify({"ok": True, "data": data, "available_dates": available_dates})

@app.route("/api/daily-requisition/export-excel", methods=["GET", "POST"])
@login_required
def export_daily_requisition_excel():
    payload = _json_dict() if request.method == "POST" else {}
    date_val = (payload.get("date") if request.method == "POST" else request.args.get("date"))
    if date_val and not database.normalize_ymd(date_val):
        return jsonify({"ok": False, "error": "รูปแบบวันที่ไม่ถูกต้อง (ใช้ YYYY-MM-DD)"}), 400
    data = database.get_daily_requisition_data(date_val)
    if not data:
        return jsonify({"ok": False, "error": "ไม่พบข้อมูลสำหรับวันที่ระบุ"}), 404

    if request.method == "POST":
        if payload.get("hospital_name"):
            h_name = str(payload["hospital_name"]).strip()
            if h_name.startswith("จากหน่วยงาน"):
                h_name = h_name[len("จากหน่วยงาน"):].strip()
            if h_name:
                data["hospital_name"] = h_name
        if payload.get("day"):
            data["day"] = str(payload["day"]).strip()
        if payload.get("month_thai"):
            data["month_thai"] = str(payload["month_thai"]).strip()
        if payload.get("year_be"):
            data["year_be"] = str(payload["year_be"]).strip()
        for k_src, k_dst in [
            ("requester", "requester_name"),
            ("dispenser", "dispenser_name"),
            ("authorizer", "authorizer_name"),
            ("receiver", "receiver_name"),
            ("requester_title", "requester_title"),
            ("dispenser_title", "dispenser_title"),
            ("authorizer_title", "authorizer_title"),
            ("receiver_title", "receiver_title"),
        ]:
            if k_src in payload and payload[k_src] is not None:
                val = str(payload[k_src]).strip()
                if k_src.endswith("_title") and val.startswith("ตำแหน่ง"):
                    val = val[len("ตำแหน่ง"):].strip()
                if val:
                    data[k_dst] = val
        if isinstance(payload.get("items"), list):
            custom_items = []
            for row in payload["items"]:
                if not isinstance(row, dict):
                    continue
                name_v = str(row.get("name") or "").strip()
                unit_v = str(row.get("unit") or "").strip()
                q_req_v = str(row.get("qty_requested") if row.get("qty_requested") is not None else "").strip()
                q_disp_v = str(row.get("qty_dispensed") if row.get("qty_dispensed") is not None else "").strip()
                rem_v = str(row.get("remaining_stock") if row.get("remaining_stock") is not None else "").strip()
                remk_v = str(row.get("remark") or "").strip()
                if any([name_v, unit_v, q_req_v, q_disp_v, rem_v, remk_v]):
                    custom_items.append({
                        "name": name_v,
                        "unit": unit_v,
                        "qty_requested": q_req_v,
                        "qty_dispensed": q_disp_v,
                        "remaining_stock": rem_v,
                        "remark": remk_v,
                    })
            data["items"] = custom_items

    requester = data["requester_name"] if request.method == "POST" else (request.args.get("requester") or data["requester_name"])
    dispenser = data["dispenser_name"] if request.method == "POST" else (request.args.get("dispenser") or data["dispenser_name"])
    authorizer = data["authorizer_name"] if request.method == "POST" else (request.args.get("authorizer") or data["authorizer_name"])
    receiver = data["receiver_name"] if request.method == "POST" else (request.args.get("receiver") or data["receiver_name"])

    import openpyxl
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    import io

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Daily Requisition"

    font_title = Font(name="Sarabun", size=15, bold=True)
    font_bold = Font(name="Sarabun", size=11, bold=True)
    font_regular = Font(name="Sarabun", size=11)
    align_center = Alignment(horizontal="center", vertical="center")
    align_left = Alignment(horizontal="left", vertical="center")
    align_right = Alignment(horizontal="right", vertical="center")
    border_thin = Border(left=Side(style='thin'), right=Side(style='thin'), top=Side(style='thin'), bottom=Side(style='thin'))
    fill_header = PatternFill(start_color="F1F5F9", end_color="F1F5F9", fill_type="solid")

    ws.merge_cells("A1:G1")
    ws["A1"] = "ใบเบิกเวชภัณฑ์ยาและเวชภัณฑ์มิใช่ยา"
    ws["A1"].font = font_title
    ws["A1"].alignment = align_center

    ws.merge_cells("A2:G2")
    ws["A2"] = f"จากหน่วยงาน{data['hospital_name']}"
    ws["A2"].font = font_bold
    ws["A2"].alignment = align_center

    ws.merge_cells("A3:G3")
    ws["A3"] = "ถึง  ผู้รับผิดคลังยาใหญ่   ข้าพเจ้าขอเบิกเวชภัณฑ์มิใช่ยาตามข้างล่างนี้เพื่อใช้ในงานรักษาพยาบาล"
    ws["A3"].font = font_regular
    ws["A3"].alignment = align_center

    ws.merge_cells("A4:G4")
    ws["A4"] = f"ตามใบเบิกนี้ภายใน  วันที่ {data['day']}  เดือน {data['month_thai']}  พ.ศ. {data['year_be']}"
    ws["A4"].font = font_regular
    ws["A4"].alignment = align_center

    headers = ["ลำดับที่", "รายการ", "หน่วยนับ", "จำนวนเบิก", "จำนวนจ่าย", "คงเหลือ", "หมายเหตุ"]
    for col_num, header in enumerate(headers, 1):
        cell = ws.cell(row=6, column=col_num, value=header)
        cell.font = font_bold
        cell.alignment = align_center
        cell.border = border_thin
        cell.fill = fill_header

    r_idx = 6
    items = data.get("items", [])
    for idx, it in enumerate(items, 1):
        r_idx += 1
        ws.cell(row=r_idx, column=1, value=idx).alignment = align_center
        ws.cell(row=r_idx, column=2, value=it.get("name", "")).alignment = align_left
        ws.cell(row=r_idx, column=3, value=it.get("unit", "")).alignment = align_center
        ws.cell(row=r_idx, column=4, value=it.get("qty_requested") if it.get("qty_requested") not in (None, "") else "").alignment = align_center
        ws.cell(row=r_idx, column=5, value=it.get("qty_dispensed") if it.get("qty_dispensed") not in (None, "") else "").alignment = align_center
        ws.cell(row=r_idx, column=6, value=it.get("remaining_stock", 0)).alignment = align_center
        ws.cell(row=r_idx, column=7, value=it.get("remark", "")).alignment = align_left
        for c in range(1, 8):
            ws.cell(row=r_idx, column=c).border = border_thin
            ws.cell(row=r_idx, column=c).font = font_regular

    # Pad with empty rows to at least 18 rows
    empty_count = max(0, 18 - len(items))
    for i in range(empty_count):
        r_idx += 1
        seq_val = len(items) + i + 1 if len(items) == 0 else ""
        ws.cell(row=r_idx, column=1, value=seq_val).alignment = align_center
        for c in range(1, 8):
            ws.cell(row=r_idx, column=c).border = border_thin
            ws.cell(row=r_idx, column=c).font = font_regular

    # Signatures block
    r_idx += 2
    # Row 1 of signatures: ผู้เบิก and ผู้จ่าย
    ws.merge_cells(start_row=r_idx, start_column=1, end_row=r_idx, end_column=3)
    ws.cell(row=r_idx, column=1, value="(ลงชื่อ) .................................................... ผู้เบิก").alignment = align_center
    ws.cell(row=r_idx, column=1).font = font_regular

    ws.merge_cells(start_row=r_idx, start_column=5, end_row=r_idx, end_column=7)
    ws.cell(row=r_idx, column=5, value="(ลงชื่อ) .................................................... ผู้จ่าย").alignment = align_center
    ws.cell(row=r_idx, column=5).font = font_regular

    r_idx += 1
    ws.merge_cells(start_row=r_idx, start_column=1, end_row=r_idx, end_column=3)
    ws.cell(row=r_idx, column=1, value=f"( {requester} )").alignment = align_center
    ws.cell(row=r_idx, column=1).font = font_bold

    ws.merge_cells(start_row=r_idx, start_column=5, end_row=r_idx, end_column=7)
    ws.cell(row=r_idx, column=5, value=f"( {dispenser} )").alignment = align_center
    ws.cell(row=r_idx, column=5).font = font_bold

    r_idx += 1
    ws.merge_cells(start_row=r_idx, start_column=1, end_row=r_idx, end_column=3)
    ws.cell(row=r_idx, column=1, value=f"ตำแหน่ง {data['requester_title']}").alignment = align_center
    ws.cell(row=r_idx, column=1).font = font_regular

    ws.merge_cells(start_row=r_idx, start_column=5, end_row=r_idx, end_column=7)
    ws.cell(row=r_idx, column=5, value=f"ตำแหน่ง {data['dispenser_title']}").alignment = align_center
    ws.cell(row=r_idx, column=5).font = font_regular

    r_idx += 2
    # Row 2 of signatures: ผู้สั่งจ่าย and ผู้รับ
    ws.merge_cells(start_row=r_idx, start_column=1, end_row=r_idx, end_column=3)
    ws.cell(row=r_idx, column=1, value="(ลงชื่อ) .................................................... ผู้สั่งจ่าย").alignment = align_center
    ws.cell(row=r_idx, column=1).font = font_regular

    ws.merge_cells(start_row=r_idx, start_column=5, end_row=r_idx, end_column=7)
    ws.cell(row=r_idx, column=5, value="(ลงชื่อ) .................................................... ผู้รับ").alignment = align_center
    ws.cell(row=r_idx, column=5).font = font_regular

    r_idx += 1
    ws.merge_cells(start_row=r_idx, start_column=1, end_row=r_idx, end_column=3)
    ws.cell(row=r_idx, column=1, value=f"( {authorizer} )").alignment = align_center
    ws.cell(row=r_idx, column=1).font = font_bold

    ws.merge_cells(start_row=r_idx, start_column=5, end_row=r_idx, end_column=7)
    ws.cell(row=r_idx, column=5, value=f"( {receiver} )").alignment = align_center
    ws.cell(row=r_idx, column=5).font = font_bold

    r_idx += 1
    ws.merge_cells(start_row=r_idx, start_column=1, end_row=r_idx, end_column=3)
    ws.cell(row=r_idx, column=1, value=f"ตำแหน่ง {data['authorizer_title']}").alignment = align_center
    ws.cell(row=r_idx, column=1).font = font_regular

    ws.merge_cells(start_row=r_idx, start_column=5, end_row=r_idx, end_column=7)
    ws.cell(row=r_idx, column=5, value=f"ตำแหน่ง {data['receiver_title']}").alignment = align_center
    ws.cell(row=r_idx, column=5).font = font_regular

    ws.column_dimensions['A'].width = 10
    ws.column_dimensions['B'].width = 38
    ws.column_dimensions['C'].width = 14
    ws.column_dimensions['D'].width = 14
    ws.column_dimensions['E'].width = 14
    ws.column_dimensions['F'].width = 14
    ws.column_dimensions['G'].width = 16

    output = io.BytesIO()
    _save_workbook_safe(wb, output)
    output.seek(0)

    filename = f"daily_requisition_{data['date'].replace('-', '')}.xlsx"
    return send_file(
        output,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        as_attachment=True,
        download_name=filename
    )

@app.route("/login")
def login_page():
    code = (request.args.get('code') or request.args.get('passcode') or '').strip()
    next_url = _safe_next(request.args.get('next'))
    if session.get('user_email'):
        return redirect(next_url)
    if code and _passcode_ok(code):
        session['user_email'] = 'admin@pharmacore.clinic'
        session['user_name'] = 'ผู้ดูแลระบบคลังยา (Admin)'
        session['user_picture'] = '/static/uploads/drugs/app_icon_192.png'
        audit('LOGIN', 'AUTH', 'passcode', 'Admin', 'เข้าสู่ระบบด้วย Passcode')
        return redirect(next_url)
    error = request.args.get('error', '')
    return render_template("login.html", error=error, base_url=Config.BASE_URL, hospital_name=Config.ORG_NAME)

@app.route("/api/auth/passcode", methods=["POST"])
def passcode_login():
    data = request.get_json(silent=True) or request.form
    code = (data.get("passcode") or data.get("code") or "").strip()
    if _passcode_rate_limited():
        return jsonify({"ok": False, "error": "ลองรหัสผิดหลายครั้งเกินไป กรุณารอ 5 นาทีแล้วลองใหม่"}), 429
    if _passcode_ok(code):
        session["user_email"] = "admin@pharmacore.clinic"
        session["user_name"] = "ผู้ดูแลระบบคลังยา (Admin)"
        session["user_picture"] = "/static/uploads/drugs/app_icon_192.png"
        audit("LOGIN", "AUTH", "passcode", "Admin", "เข้าสู่ระบบด้วย Passcode")
        return jsonify({"ok": True, "redirect": "/"})
    return jsonify({"ok": False, "error": "รหัสผ่านเจ้าหน้าที่ไม่ถูกต้อง"}), 401

@app.route("/logout")
def logout():
    u = current_user()
    if u.get('email'):
        audit('LOGOUT', detail='ออกจากระบบเรียบร้อย')
    session.clear()
    return redirect('/login')


@app.route("/favicon.ico")
def favicon():
    return send_from_directory(str(Path(__file__).parent / "static"), "favicon.ico", mimetype="image/vnd.microsoft.icon")

@app.route("/manifest.json")
def manifest():
    return send_from_directory(str(Path(__file__).parent / "static"), "manifest.json", mimetype="application/manifest+json")

@app.route("/sw.js")
def service_worker():
    response = make_response(send_from_directory(str(Path(__file__).parent / "static"), "sw.js", mimetype="application/javascript"))
    response.headers["Service-Worker-Allowed"] = "/"
    return response

@app.route("/download/apk")
@app.route("/download/app.apk")
def download_apk():
    apk_path = Path(__file__).parent / "static" / "downloads" / "PharmaCore.apk"
    if apk_path.exists():
        return send_file(str(apk_path), as_attachment=True, download_name="PharmaCore.apk", mimetype="application/vnd.android.package-archive")
    # Redirect to mobile install view if apk binary is not physically compiled yet
    return redirect("/?install=apk")


# ─────────────────────────────────────────────────────────────
# Drug Inventory API (CRUD & Search)
# ─────────────────────────────────────────────────────────────

@app.route("/api/drugs", methods=["GET"])
@login_required
def list_drugs():
    search = request.args.get("q", "").strip()
    category = request.args.get("category", "").strip()
    low_stock = request.args.get("low_stock") == "1"
    
    expiring_param = request.args.get("expiring_days")
    if expiring_param:
        try:
            expiring_days = int(expiring_param)
        except ValueError:
            expiring_days = 60
    elif request.args.get("expiring") == "1":
        expiring_days = Config.EXPIRY_ALERT_DAYS or 60
    else:
        expiring_days = None

    drugs = database.get_all_drugs(search_query=search, category=category, low_stock_only=low_stock, expiring_soon_days=expiring_days)
    return jsonify({"ok": True, "drugs": drugs, "count": len(drugs)})

@app.route("/api/drugs/expiring", methods=["GET"])
@login_required
def list_expiring_drugs():
    days = _int_arg("days", Config.EXPIRY_ALERT_DAYS or 60, lo=1, hi=3650)
    drugs = database.get_expiring_drugs(days=days)
    return jsonify({"ok": True, "days": days, "drugs": drugs, "count": len(drugs)})

@app.route("/api/drugs/<int:drug_id>", methods=["GET"])
@login_required
def get_drug(drug_id):
    drug = database.get_drug_by_id(drug_id)
    if not drug:
        return jsonify({"ok": False, "error": "ไม่พบข้อมูลยา"}), 404
    return jsonify({"ok": True, "drug": drug})

@app.route("/api/drugs/<int:drug_id>/lots", methods=["GET"])
@login_required
def get_drug_lots_endpoint(drug_id):
    """Retrieve all lots/batches for a drug."""
    drug = database.get_drug_by_id(drug_id)
    if not drug:
        return jsonify({"ok": False, "error": "ไม่พบข้อมูลยา"}), 404
    lots = database.get_drug_lots(drug_id, active_only=False)
    return jsonify({"ok": True, "drug": drug, "lots": lots, "count": len(lots)})

@app.route("/api/lots/<int:lot_id>", methods=["GET"])
@login_required
def get_lot_endpoint(lot_id):
    """Retrieve details for a single specific lot."""
    lot = database.get_lot_by_id(lot_id)
    if not lot:
        return jsonify({"ok": False, "error": "ไม่พบข้อมูลล็อตยา"}), 404
    return jsonify({"ok": True, "lot": lot})

@app.route("/api/lots/<int:lot_id>", methods=["PUT", "POST"])
@login_required
def update_lot_endpoint(lot_id):
    """Update details of a specific drug lot (number, qty, expiry, cost, notes)."""
    data = request.get_json(silent=True) or {}
    lot_number = data.get("lot_number")
    stock_qty = data.get("stock_qty")
    expiry_date = data.get("expiry_date")
    cost_per_unit = data.get("cost_per_unit")
    notes = data.get("notes")

    before = database.get_lot_by_id(lot_id) or {}
    res = database.update_lot(
        lot_id,
        lot_number=lot_number,
        stock_qty=stock_qty,
        expiry_date=expiry_date,
        cost_per_unit=cost_per_unit,
        notes=notes,
        adjusted_by=current_user().get("name") or current_user().get("email") or ""
    )
    if not res.get("ok"):
        return jsonify(res), 400
    after = database.get_lot_by_id(lot_id) or {}
    # Lot edits change stock without a dispense/receive record, so they must at least leave an audit entry
    audit('UPDATE_LOT', 'drug_lot', lot_id, f"{before.get('lot_number', '')} → {after.get('lot_number', '')}",
          f"แก้ไขล็อต | จำนวน: {before.get('stock_qty')} → {after.get('stock_qty')} | "
          f"EXP: {before.get('expiry_date') or '-'} → {after.get('expiry_date') or '-'}")
    trigger_bg_sheet_sync()
    return jsonify(res)

@app.route("/api/lots/<int:lot_id>", methods=["DELETE"])
@login_required
def delete_lot_endpoint(lot_id):
    """Delete a specific drug lot."""
    before = database.get_lot_by_id(lot_id) or {}
    res = database.delete_lot(lot_id, adjusted_by=current_user().get("name") or current_user().get("email") or "")
    if not res.get("ok"):
        return jsonify(res), 400
    audit('DELETE_LOT', 'drug_lot', lot_id, before.get('lot_number', ''),
          f"ลบล็อต | จำนวนที่เหลือในล็อต: {before.get('stock_qty')} | EXP: {before.get('expiry_date') or '-'}")
    trigger_bg_sheet_sync()
    return jsonify(res)

@app.route("/api/drugs/scan-lookup", methods=["GET"])
@login_required
def scan_lookup():
    code = request.args.get("code", "").strip()
    lot_param = request.args.get("lot", "").strip()
    if not code:
        return jsonify({"ok": False, "error": "กรุณาระบุรหัสที่สแกน"}), 400

    clean_code = code
    lot_number = lot_param

    if "http://" in clean_code or "https://" in clean_code:
        try:
            from urllib.parse import urlparse, parse_qs
            parsed = urlparse(clean_code)
            qs = parse_qs(parsed.query)
            extracted = qs.get("scan", [None])[0] or qs.get("code", [None])[0] or qs.get("dispense", [None])[0]
            if not lot_number:
                lot_number = qs.get("lot", [None])[0] or ""
            if extracted:
                clean_code = extracted.strip()
            else:
                parts = [p for p in parsed.path.split('/') if p]
                if parts:
                    clean_code = parts[-1].strip()
        except Exception:
            pass

    clean_code = clean_code.replace("PHARM:", "").strip()

    # Support CODE#LOT format
    if "#" in clean_code:
        parts = clean_code.split("#", 1)
        clean_code = parts[0].strip()
        if not lot_number:
            lot_number = parts[1].strip()

    drug = database.get_drug_by_code(clean_code) or database.find_drug_by_name_or_alias(clean_code)
    
    if drug:
        matched_lot = None
        if lot_number:
            lots = database.get_drug_lots(drug["id"])
            for l in lots:
                if (l["lot_number"] or "").strip().lower() == lot_number.strip().lower():
                    matched_lot = l
                    break
        return jsonify({
            "ok": True, 
            "found": True, 
            "drug": drug, 
            "matched_lot": matched_lot,
            "scanned_lot": lot_number
        })
    else:
        return jsonify({
            "ok": True, 
            "found": False, 
            "scanned_code": code, 
            "clean_code": clean_code,
            "scanned_lot": lot_number
        })

_sheet_sync_lock = threading.Lock()
_last_inventory_sheet_sync = 0.0
_pending_inventory_timer = None

def _schedule_trailing_inventory_sync(delay: float = 15.0):
    global _pending_inventory_timer
    with _sheet_sync_lock:
        if _pending_inventory_timer is not None and _pending_inventory_timer.is_alive():
            return
        def _flush():
            global _last_inventory_sheet_sync, _pending_inventory_timer
            try:
                with _sheet_sync_lock:
                    _last_inventory_sheet_sync = time.time()
                    _pending_inventory_timer = None
                google_sync.sync_all_drugs_to_sheet(database.get_all_drugs())
            except Exception as exc:
                logger.warning(f"Trailing inventory sheet sync error: {exc}")
        t = threading.Timer(delay, _flush)
        t.daemon = True
        _pending_inventory_timer = t
        t.start()

def trigger_bg_sheet_sync(include_logs: bool = False):
    """Run Google Sheet sync in daemon thread so API responses are lightning fast."""
    def _run():
        global _last_inventory_sheet_sync
        try:
            with _sheet_sync_lock:
                _last_inventory_sheet_sync = time.time()
            google_sync.sync_all_drugs_to_sheet(database.get_all_drugs())
            if include_logs:
                google_sync.sync_all_dispensing_logs(database.get_dispensing_logs(limit=100000))
        except Exception as e:
            logger.warning(f"Background sheet sync error: {e}")
    threading.Thread(target=_run, daemon=True).start()

@app.route("/api/drugs", methods=["POST"])
@login_required
def create_drug():
    data = _json_dict()
    name = (data.get("name") or "").strip()
    if not name:
        return jsonify({"ok": False, "error": "กรุณาระบุชื่อยา"}), 400

    pack_size = database._norm_pack_size(data.get("pack_size"))
    if pack_size and str(data.get("stock_input_unit") or "").lower() == "pack":
        try:
            sq_pack = float(data.get("stock_qty") or 0)
            if not math.isfinite(sq_pack) or sq_pack < 0:
                return jsonify({"ok": False, "error": "จำนวนสต็อกต้องเป็นตัวเลขที่ไม่ติดลบ"}), 400
            data["stock_qty"] = round(sq_pack * pack_size, 6)
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "จำนวนสต็อกต้องเป็นตัวเลข"}), 400
    elif "stock_qty" in data and data.get("stock_qty") not in (None, ""):
        if not _is_finite_num(data.get("stock_qty")) or float(data.get("stock_qty")) < 0:
            return jsonify({"ok": False, "error": "จำนวนสต็อกต้องเป็นตัวเลขที่ไม่ติดลบ"}), 400

    u = current_user()
    if data.get("received_date") and not data.get("received_by"):
        data["received_by"] = (u.get("name") or u.get("email") or "ผู้ดูแลระบบคลังยา (Admin)") if u else "ผู้ดูแลระบบคลังยา (Admin)"

    try:
        new_drug = database.add_drug(data)
    except sqlite3.IntegrityError:
        return jsonify({"ok": False, "error": f"รหัสยา '{data.get('code')}' ซ้ำกับรายการยาที่มีอยู่แล้วในระบบ กรุณาใช้รหัสอื่นค่ะ"}), 400
    except Exception as e:
        return jsonify({"ok": False, "error": f"ไม่สามารถเพิ่มข้อมูลยาได้: {str(e)}"}), 400
    trigger_bg_sheet_sync()
    u = current_user()
    actor_email = u.get('email', '')
    actor_name = u.get('name', '')
    audit('ADD_DRUG', 'drug', new_drug.get('id',''), new_drug.get('name',''),
          f"รหัส: {new_drug.get('code','')} | หมวด: {new_drug.get('category','')} | สต็อก: {new_drug.get('stock_qty','')} {new_drug.get('unit','')}")

    import threading
    def _bg_notify_new_drug(d):
        try:
            from line_service import line_bot
            line_bot.send_new_drug_notification(d)
        except Exception as err:
            logger.error(f"Error sending LINE new drug notification: {err}")
    d_notify = dict(new_drug)
    d_notify['user_email'] = actor_email
    d_notify['user_name'] = actor_name
    threading.Thread(target=_bg_notify_new_drug, args=(d_notify,), daemon=True).start()

    return jsonify({"ok": True, "drug": new_drug, "message": "เพิ่มข้อมูลยาในคลังเรียบร้อยแล้ว"})

@app.route("/api/drugs/<int:drug_id>", methods=["PUT"])
@login_required
def edit_drug(drug_id):
    data = _json_dict()
    current = database.get_drug_by_id(drug_id)
    if not current:
        return jsonify({"ok": False, "error": "ไม่พบข้อมูลยาที่ต้องการแก้ไข"}), 404

    new_stock_target = None
    if "stock_qty" in data and data["stock_qty"] is not None:
        try:
            sq = float(data["stock_qty"])
        except (ValueError, TypeError):
            return jsonify({"ok": False, "error": "จำนวนสต็อกต้องเป็นตัวเลข"}), 400
        if not math.isfinite(sq) or sq < 0:
            return jsonify({"ok": False, "error": "จำนวนสต็อกต้องไม่ติดลบ"}), 400
        if abs(sq - float(current.get("stock_qty") or 0)) > 1e-9:
            new_stock_target = sq
        data.pop("stock_qty")   # update metadata first, then sync lots/ledger atomically below

    updated = database.update_drug(drug_id, data)
    if not updated:
        return jsonify({"ok": False, "error": "ไม่พบข้อมูลยาที่ต้องการแก้ไข"}), 404

    if new_stock_target is not None:
        u = current_user()
        adj_by = (u.get("name") or u.get("email") or "ผู้ดูแลระบบคลังยา (Admin)") if u else "ผู้ดูแลระบบคลังยา (Admin)"
        ok_adj, res_adj = database.adjust_drug_stock_total(
            drug_id,
            new_stock_target,
            reason="แก้ไขยอดคงเหลือจากหน้าแก้ไขข้อมูลยา",
            adjusted_by=adj_by,
        )
        if not ok_adj:
            return jsonify({"ok": False, "error": res_adj}), 400
        updated = database.get_drug_by_id(drug_id)

    audit('EDIT_DRUG', 'drug', drug_id, updated.get('name',''),
          f"แก้ไขข้อมูลยา | สต็อก: {updated.get('stock_qty','')} {updated.get('unit','')}")
    trigger_bg_sheet_sync()
    return jsonify({"ok": True, "drug": updated, "message": "แก้ไขข้อมูลยาเรียบร้อยแล้ว"})

@app.route("/api/drugs/<int:drug_id>", methods=["DELETE"])
@login_required
def remove_drug(drug_id):
    drug = database.get_drug_by_id(drug_id)
    if not drug:
        return jsonify({"ok": False, "error": "ไม่พบข้อมูลยาที่ต้องการลบ"}), 404
    drug_name = drug.get('name', '')
    database.delete_drug(drug_id)
    audit('DELETE_DRUG', 'drug', drug_id, drug_name, 'ลบรายการยาออกจากคลัง')
    trigger_bg_sheet_sync()
    return jsonify({"ok": True, "message": "ลบยาออกจากคลังเรียบร้อยแล้ว"})


@app.route("/api/drugs/<int:drug_id>/opening-balance", methods=["POST"])
@login_required
def set_opening_balance_endpoint(drug_id):
    data = _json_dict()
    qty = data.get("opening_balance")
    if qty is None or qty == "":
        return jsonify({"ok": False, "error": "กรุณาระบุจำนวนยอดยกมา"}), 400
    try:
        qty_val = float(qty)
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "จำนวนยอดยกมาต้องเป็นตัวเลข"}), 400
    if not math.isfinite(qty_val) or qty_val < 0:
        return jsonify({"ok": False, "error": "จำนวนยอดยกมาต้องไม่ติดลบ"}), 400

    if str(data.get("input_unit") or "").lower() == "pack":
        drug_row = database.get_drug_by_id(drug_id)
        if not drug_row:
            return jsonify({"ok": False, "error": "ไม่พบข้อมูลยา"}), 404
        pack_size = drug_row.get("pack_size") or 0
        if not pack_size or pack_size <= 1:
            return jsonify({"ok": False, "error": "ยานี้ยังไม่ได้ตั้ง 'จำนวนต่อกล่อง'"}), 400
        q_base = round(qty_val * pack_size, 6)
        qty_val = int(q_base) if float(q_base).is_integer() else q_base

    u = current_user()
    adj_by = (u.get("name") or u.get("email") or "ผู้ดูแลระบบคลังยา") if u else "ผู้ดูแลระบบคลังยา"
    ok, res = database.set_opening_balance(
        drug_id,
        qty_val,
        fiscal_year=data.get("fiscal_year"),
        start_date=data.get("start_date"),
        end_date=data.get("end_date"),
        adjusted_by=adj_by,
    )
    if not ok:
        return jsonify({"ok": False, "error": res}), 400

    audit(
        "ADJUST_OPENING_BALANCE",
        "drug",
        drug_id,
        res.get("drug_name", ""),
        f"แก้ไขยอดยกมา (ปีงบ {res.get('fiscal_year') or '-'}): {res.get('old_opening')} -> {res.get('new_opening')} {res.get('unit', '')}",
    )
    trigger_bg_sheet_sync()
    return jsonify({
        "ok": True,
        "result": res,
        "message": f"บันทึกยอดยกมา '{res.get('drug_name')}' เรียบร้อยแล้ว",
    })

# ─────────────────────────────────────────────────────────────
# Category Master Management API (CRUD)
# ─────────────────────────────────────────────────────────────

@app.route("/api/categories", methods=["GET"])
@login_required
def api_get_categories():
    categories = database.get_categories()
    return jsonify({"ok": True, "categories": categories})

@app.route("/api/categories", methods=["POST"])
@login_required
def api_add_category():
    data = request.get_json(silent=True) or {}
    name = data.get("name", "").strip()
    color = data.get("color", "teal").strip()
    if not name:
        return jsonify({"ok": False, "error": "กรุณาระบุชื่อหมวดหมู่"}), 400
    ok, res = database.add_category(name, color)
    if not ok:
        return jsonify({"ok": False, "error": res}), 400
    audit('ADD_CATEGORY', 'category', str(res['id']), name, f'เพิ่มหมวดหมู่ยา: {name}')
    return jsonify({"ok": True, "category": res, "message": "เพิ่มหมวดหมู่สำเร็จ"})

@app.route("/api/categories/<int:cat_id>", methods=["PUT"])
@login_required
def api_update_category(cat_id):
    data = request.get_json(silent=True) or {}
    name = data.get("name", "").strip()
    color = data.get("color")
    if not name:
        return jsonify({"ok": False, "error": "กรุณาระบุชื่อหมวดหมู่"}), 400
    ok, res = database.update_category(cat_id, name, color)
    if not ok:
        return jsonify({"ok": False, "error": res}), 400
    audit('UPDATE_CATEGORY', 'category', str(cat_id), name, f'แก้ไขหมวดหมู่ยา: {name}')
    return jsonify({"ok": True, "category": res, "message": "แก้ไขหมวดหมู่สำเร็จ"})

@app.route("/api/categories/<int:cat_id>", methods=["DELETE"])
@login_required
def api_delete_category(cat_id):
    fallback = request.args.get("fallback", "ทั่วไป")
    cats = database.get_categories()
    cat_name = next((c["name"] for c in cats if c.get("id") == cat_id), str(cat_id))
    ok, msg = database.delete_category(cat_id, fallback)
    if not ok:
        return jsonify({"ok": False, "error": msg}), 400
    audit('DELETE_CATEGORY', 'category', str(cat_id), cat_name, f'ลบหมวดหมู่ยา: {cat_name} (ย้ายยาไป {fallback})')
    return jsonify({"ok": True, "message": msg})

# ─────────────────────────────────────────────────────────────
# Stock Dispensing & Deduction API
# ─────────────────────────────────────────────────────────────

_recent_dispense_locks = {}

def _check_and_set_dispense_lock(user_key, drug_id, qty, patient_name, ttl=2.0):
    """Prevent accidental rapid double-clicking by locking duplicate dispense requests for 2 seconds."""
    import time
    now = time.time()
    # Clean expired locks
    stale = [k for k, exp in _recent_dispense_locks.items() if exp < now]
    for k in stale:
        _recent_dispense_locks.pop(k, None)

    lock_key = f"{user_key}:{drug_id}:{qty}:{patient_name}"
    if lock_key in _recent_dispense_locks and _recent_dispense_locks[lock_key] > now:
        return False  # Duplicate / rapid double-click detected
    _recent_dispense_locks[lock_key] = now + ttl
    return True

@app.route("/api/dispense", methods=["POST"])
@login_required
def dispense_stock():
    """
    Deduct stock via Web UI (Manual or QR Scan).
    Payload: {drug_id: int, quantity: int, channel: str, dispensed_by: str, patient_name: str, notes: str}
    """
    data = _json_dict()
    drug_id = data.get("drug_id")
    raw_q = data.get("quantity")
    try:
        q_val = float(1 if raw_q is None else raw_q)
        if not math.isfinite(q_val) or q_val <= 0:
            return jsonify({"ok": False, "error": "จำนวนที่ตัดต้องมากกว่า 0"}), 400
        quantity = int(q_val) if q_val.is_integer() else q_val
    except (ValueError, TypeError):
        return jsonify({"ok": False, "error": "จำนวนที่ตัดต้องเป็นตัวเลขมากกว่า 0"}), 400

    channel = _clean_channel(data.get("channel"), "WEB_MANUAL")
    # Auto-fill dispensed_by with logged-in user email/name if not provided.
    # The typed name is kept on purpose (staff share one passcode login), but the real signed-in account is always
    # recorded separately in the audit trail, so a typed name can never hide who performed the action.
    u = current_user()
    actor_email = u.get('email', '')
    actor_name = u.get('name', '')
    default_dispenser = actor_name or actor_email or "ผู้ดูแลระบบคลังยา (Admin)"
    dispensed_by = _clean_text(data.get("dispensed_by"), 100)
    if not dispensed_by or dispensed_by in ("เภสัชกร/เจ้าหน้าที่", "เจ้าหน้าที่"):
        dispensed_by = default_dispenser
    patient_name = _clean_text(data.get("patient_name"), 150)
    notes = _clean_text(data.get("notes"), 500)
    lot_id = data.get("lot_id")

    if not drug_id:
        return jsonify({"ok": False, "error": "กรุณาระบุรหัสยาที่ต้องการตัดสต็อก"}), 400

    if str(data.get("input_unit") or "").lower() == "pack":
        drug_row = (database.get_drug_by_id(int(drug_id)) if str(drug_id).isdigit()
                    else database.get_drug_by_code(str(drug_id).strip()))
        pack_size = (drug_row or {}).get("pack_size") or 0
        if not pack_size or pack_size <= 1:
            return jsonify({"ok": False, "error": "ยานี้ยังไม่ได้ตั้ง 'จำนวนต่อกล่อง' จึงตัดจ่ายเป็นกล่องไม่ได้"}), 400
        pack_unit = (drug_row.get("pack_unit") or "กล่อง").strip() or "กล่อง"
        pack_tag = f"[จ่าย {quantity:g} {pack_unit}]"
        if pack_tag not in notes:
            notes = (notes + f" {pack_tag}").strip()
        q_base = round(float(quantity) * pack_size, 6)
        quantity = int(q_base) if float(q_base).is_integer() else q_base

    # Anti double-click guard on backend
    user_key = actor_email or request.remote_addr or "client"
    if not _check_and_set_dispense_lock(user_key, drug_id, quantity, patient_name, ttl=2.0):
        return jsonify({
            "ok": False,
            "error": "ระบบกำลังประมวลผลคำขอตัดสต็อกรายการนี้อยู่ กรุณาอย่ากดซ้ำค่ะ"
        }), 429

    created_at = data.get("created_at") or data.get("dispense_date")
    success, result = database.deduct_stock(
        drug_id, quantity,
        channel=channel, dispensed_by=dispensed_by,
        patient_name=patient_name, notes=notes, lot_id=lot_id,
        created_at=created_at
    )

    if not success:
        return jsonify({"ok": False, "error": result}), 400

    lot_info = f" | ล็อต: {result.get('lot_number')}" if result.get('lot_number') else ""
    audit('DISPENSE', 'drug', drug_id, result.get('drug_name',''),
          f"ตัดจ่าย {quantity} {result.get('unit','')}{lot_info} | คงเหลือ: {result.get('balance_after','')} | ผู้รับ: {patient_name}")

    # Run Google Sheets sync & LINE notification in background thread
    # so HTTP response to the browser is near instantaneous (<50ms), preventing user wait/double-clicks!
    import threading
    import time
    def _bg_after_dispense(res, u_email, u_name, disp_by):
        global _last_inventory_sheet_sync
        try:
            google_sync.append_dispensing_log(res)
            # Throttle full inventory rewrite to prevent hitting Google API quotas,
            # while scheduling a trailing sync so rapid dispenses don't leave stale sheets.
            do_now = False
            with _sheet_sync_lock:
                now = time.time()
                if now - _last_inventory_sheet_sync > 15.0:
                    _last_inventory_sheet_sync = now
                    do_now = True
            if do_now:
                google_sync.sync_all_drugs_to_sheet(database.get_all_drugs())
            else:
                _schedule_trailing_inventory_sync(15.0)
        except Exception as e:
            logger.error(f"Error syncing to sheet after dispense: {e}")

        try:
            from line_service import line_bot
            res_notify = dict(res)
            res_notify['user_email'] = u_email
            res_notify['user_name'] = u_name
            res_notify['dispensed_by'] = disp_by
            line_bot.send_dispense_notification(res_notify)
        except Exception as err:
            logger.error(f"Error sending LINE dispense notification: {err}")

    threading.Thread(target=_bg_after_dispense, args=(result, actor_email, actor_name, dispensed_by), daemon=True).start()

    return jsonify({
        "ok": True,
        "result": result,
        "message": f"ตัดสต็อก '{result['drug_name']}' สำเร็จ - คงเหลือ {result['balance_after']} {result['unit']}"
    })


@app.route("/api/dispense/batch", methods=["POST"])
@login_required
def batch_dispense():
    """
    Multi-Drug Rx Cart Batch Dispense:
    Atomically deducts multiple drugs for a patient in a single prescription batch.
    """
    data = _json_dict()
    items = data.get("items", [])
    if not items or not isinstance(items, list):
        return jsonify({"ok": False, "error": "กรุณาระบุรายการยาในใบสั่งยาอย่างน้อย 1 รายการ"}), 400

    u = current_user()
    actor_email = u.get('email', '')
    actor_name = u.get('name', '')
    dispensed_by = _clean_text(data.get("dispensed_by") or (f"{actor_name}" if actor_name else "เภสัชกร/เจ้าหน้าที่"), 100)
    patient_name = _clean_text(data.get("patient_name"), 150)
    requester_dept = _clean_text(data.get("requester_dept") or "แผนกตรวจรักษา / หอผู้ป่วย", 150)
    notes = _clean_text(data.get("notes"), 500)
    channel = _clean_channel(data.get("channel"), "WEB_RX_CART")

    normalized_items = []
    for idx, it in enumerate(items, start=1):
        if not isinstance(it, dict):
            return jsonify({"ok": False, "error": f"รายการที่ {idx}: รูปแบบข้อมูลไม่ถูกต้อง"}), 400
        it_copy = dict(it)
        try:
            q_val = float(it_copy.get("quantity") or 0)
            if not math.isfinite(q_val) or q_val <= 0:
                return jsonify({"ok": False, "error": f"รายการที่ {idx}: จำนวนที่ตัดต้องมากกว่า 0"}), 400
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": f"รายการที่ {idx}: จำนวนที่ตัดต้องเป็นตัวเลขมากกว่า 0"}), 400
        if str(it_copy.get("input_unit") or "").lower() == "pack":
            d_ref = it_copy.get("drug_id") or it_copy.get("code") or it_copy.get("drug_code")
            d_row = (database.get_drug_by_id(int(d_ref)) if str(d_ref or "").isdigit()
                     else database.get_drug_by_code(str(d_ref or "").strip()))
            ps = (d_row or {}).get("pack_size") or 0
            if not ps or ps <= 1:
                return jsonify({"ok": False, "error": f"รายการที่ {idx}: ยานี้ยังไม่ได้ตั้ง 'จำนวนต่อกล่อง' จึงตัดจ่ายเป็นกล่องไม่ได้"}), 400
            pu = (d_row.get("pack_unit") or "กล่อง").strip() or "กล่อง"
            it_note = _clean_text(it_copy.get("notes"), 500)
            tag = f"[จ่าย {q_val:g} {pu}]"
            if tag not in it_note:
                it_note = (it_note + f" {tag}").strip()
            it_copy["notes"] = it_note
            q_base = round(q_val * ps, 6)
            it_copy["quantity"] = int(q_base) if float(q_base).is_integer() else q_base
        normalized_items.append(it_copy)

    created_at = data.get("created_at") or data.get("dispense_date")
    success, result = database.deduct_stock_batch(
        items=normalized_items,
        channel=channel,
        dispensed_by=dispensed_by,
        patient_name=patient_name,
        requester_dept=requester_dept,
        notes=notes,
        created_at=created_at
    )

    if not success:
        return jsonify({"ok": False, "error": result}), 400

    audit('BATCH_DISPENSE', 'prescription', result.get('batch_id', ''),
          f"ใบสั่งยา: {patient_name or 'ไม่ระบุผู้ป่วย'} ({result.get('total_items', 0)} รายการ)",
          f"ยอดรวม: {result.get('total_price_formatted', '')} | จำนวนยารวม: {result.get('total_qty', 0)}")

    # Background sync to sheets and LINE notify
    import threading
    def _bg_after_batch(res, u_email, u_name, disp_by):
        global _last_inventory_sheet_sync
        try:
            for item in res.get("items", []):
                google_sync.append_dispensing_log(item)
            # Sync full inventory table to sheet
            google_sync.sync_all_drugs_to_sheet(database.get_all_drugs())
        except Exception as e:
            logger.error(f"Error syncing batch dispense to sheet: {e}")

        try:
            from line_service import line_bot
            res_notify = dict(res)
            res_notify['user_email'] = u_email
            res_notify['user_name'] = u_name
            res_notify['dispensed_by'] = disp_by
            line_bot.send_batch_dispense_notification(res_notify)
        except Exception as err:
            logger.error(f"Error sending batch LINE notification: {err}")

    threading.Thread(target=_bg_after_batch, args=(result, actor_email, actor_name, dispensed_by), daemon=True).start()

    return jsonify({
        "ok": True,
        "result": result,
        "batch_id": result["batch_id"],
        "requisition_url": f"/api/dispense/requisition/batch/{result['batch_id']}",
        "message": f"ตัดสต็อกใบสั่งยา {result['batch_id']} สำเร็จ ({result['total_items']} รายการ, ยอดรวม {result['total_price_formatted']})"
    })


@app.route("/api/dispense/<int:log_id>/void", methods=["POST"])
@login_required
def void_dispense(log_id):
    """
    Cancel/void a dispensing log, restore drug stock, and record audit trail.
    """
    data = _json_dict()
    reason = _clean_text(data.get("reason") or "ยกเลิกรายการจ่ายโดยเจ้าหน้าที่", 300) or "ยกเลิกรายการจ่ายโดยเจ้าหน้าที่"

    u = current_user()
    actor_email = u.get('email', '')
    actor_name = u.get('name', '')
    voided_by = f"{actor_name} ({actor_email})" if actor_name and actor_name != actor_email else (actor_email or "เภสัชกร/เจ้าหน้าที่")

    success, result = database.void_dispensing_log(log_id, reason=reason, voided_by=voided_by)
    if not success:
        return jsonify({"ok": False, "error": result}), 400

    audit('VOID_DISPENSE', 'dispense_log', log_id, result.get('drug_name', ''),
          f"ยกเลิกการจ่าย คืนยา {result.get('quantity_restored')} หน่วย | คงเหลือใหม่: {result.get('new_stock')} | เหตุผล: {reason}")

    trigger_bg_sheet_sync(include_logs=True)

    return jsonify({
        "ok": True,
        "result": result,
        "message": f"ยกเลิกรายการจ่ายและคืนสต็อกยา '{result['drug_name']}' จำนวน {result['quantity_restored']} หน่วย เรียบร้อยแล้ว (คงเหลือใหม่: {result['new_stock']})"
    })

@app.route("/api/dispense/logs", methods=["GET"])
@login_required
def list_logs():
    limit = _int_arg("limit", 100, lo=1, hi=1000)
    date_filter = request.args.get("date")
    start_date = request.args.get("start_date")
    end_date = request.args.get("end_date")
    channel = request.args.get("channel")
    logs = database.get_dispensing_logs(
        limit=limit,
        date_filter=date_filter,
        channel_filter=channel,
        start_date=start_date,
        end_date=end_date
    )
    return jsonify({"ok": True, "logs": logs, "count": len(logs)})

@app.route("/api/dispense/logs/<int:log_id>", methods=["GET"])
@login_required
def get_single_dispense_log(log_id):
    log = database.get_dispensing_log_by_id(log_id)
    if not log:
        return jsonify({"ok": False, "error": f"ไม่พบรายการจ่ายยารหัส #{log_id}"}), 404
    return jsonify({"ok": True, "log": log})

@app.route("/api/dispense/logs/<int:log_id>", methods=["PUT"])
@login_required
def update_dispense_log(log_id):
    data = _json_dict()
    qty_in = data.get("quantity")
    if qty_in is not None:
        try:
            q_num = float(qty_in)
            if not math.isfinite(q_num) or q_num <= 0:
                return jsonify({"ok": False, "error": "จำนวนที่ตัดจ่ายต้องมากกว่า 0"}), 400
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "จำนวนที่ตัดจ่ายต้องเป็นตัวเลขมากกว่า 0"}), 400

    patient_in = _clean_text(data["patient_name"], 150) if data.get("patient_name") is not None else None
    disp_in = _clean_text(data["dispensed_by"], 100) if data.get("dispensed_by") is not None else None
    notes_in = _clean_text(data["notes"], 500) if data.get("notes") is not None else None
    ch_in = _clean_channel(data["channel"], "WEB_MANUAL") if data.get("channel") is not None else None

    if qty_in is not None:
        existing_log = database.get_dispensing_log_by_id(log_id)
        if not existing_log:
            return jsonify({"ok": False, "error": f"ไม่พบรายการจ่ายยารหัส #{log_id}"}), 404
        drug_id = existing_log.get("drug_id")
        drug_row = database.get_drug_by_id(drug_id) if drug_id else None
        pack_size = (drug_row or {}).get("pack_size") or 0
        pack_unit = ((drug_row or {}).get("pack_unit") or "กล่อง").strip() or "กล่อง"
        cur_notes = notes_in if notes_in is not None else (existing_log.get("notes") or "")
        # Strip any stale [จ่าย N <pack_unit>] tag before re-applying accurately
        cleaned_notes = re.sub(r'\s*\[จ่าย\s+[^\]]+\]', '', cur_notes).strip()
        if str(data.get("input_unit") or "").lower() == "pack":
            if not pack_size or pack_size <= 1:
                return jsonify({"ok": False, "error": "ยานี้ยังไม่ได้ตั้ง 'จำนวนต่อกล่อง' จึงแก้ไขเป็นกล่องไม่ได้"}), 400
            q_pack = float(qty_in)
            q_base = round(q_pack * pack_size, 6)
            qty_in = int(q_base) if float(q_base).is_integer() else q_base
            pack_tag = f"[จ่าย {q_pack:g} {pack_unit}]"
            notes_in = f"{cleaned_notes} {pack_tag}".strip()
        elif notes_in is not None:
            notes_in = cleaned_notes
        elif cleaned_notes != cur_notes:
            notes_in = cleaned_notes

    success, res = database.update_dispensing_log(
        log_id=log_id,
        quantity=qty_in,
        patient_name=patient_in,
        dispensed_by=disp_in,
        notes=notes_in,
        created_at=data.get("created_at"),
        channel=ch_in
    )
    if not success:
        return jsonify({"ok": False, "error": res}), 400

    u = current_user()
    audit('EDIT_DISPENSE', 'dispense_log', log_id, res.get('drug_name', ''),
          f"แก้ไขรายการจ่าย #{log_id}: จำนวน {res.get('quantity')} {res.get('unit','')} | ผู้รับ: {res.get('patient_name','')} | วันที่: {res.get('created_at','')}")

    trigger_bg_sheet_sync(include_logs=True)
    return jsonify({"ok": True, "log": res, "message": "แก้ไขรายการจ่ายยาเรียบร้อยแล้ว"})

# ─────────────────────────────────────────────────────────────
# Stock In & Receiving API (Batch & Lot Management)
# ─────────────────────────────────────────────────────────────

@app.route("/api/stock-in", methods=["POST"])
@login_required
def stock_in_endpoint():
    data = _json_dict()
    drug_id = data.get("drug_id")
    drug_code = data.get("drug_code")
    target = drug_id or drug_code

    if not target:
        return jsonify({"ok": False, "error": "กรุณาระบุรหัสยาหรือเลือกรายการยา"}), 400

    try:
        q_val = float(data.get("quantity") or 0)
        if not math.isfinite(q_val) or q_val <= 0:
            return jsonify({"ok": False, "error": "จำนวนรับเข้าต้องมากกว่า 0"}), 400
        quantity = int(q_val) if q_val.is_integer() else q_val
    except (ValueError, TypeError):
        return jsonify({"ok": False, "error": "จำนวนรับเข้าต้องเป็นตัวเลขมากกว่า 0"}), 400

    u = current_user()
    actor_email = u.get('email', '')
    actor_name = u.get('name', '')
    default_receiver = actor_name or actor_email or "ผู้ดูแลระบบคลังยา (Admin)"

    lot_number = (data.get("lot_number") or "").strip()
    cost_per_unit = data.get("cost_per_unit")
    if cost_per_unit not in (None, ""):
        try:
            c_val = float(cost_per_unit)
            if not math.isfinite(c_val) or c_val < 0:
                return jsonify({"ok": False, "error": "ราคาทุนต้องเป็นตัวเลขที่ไม่ติดลบ"}), 400
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "ราคาทุนต้องเป็นตัวเลข"}), 400
    expiry_date = (data.get("expiry_date") or "").strip()
    supplier = (data.get("supplier") or "องค์การเภสัชกรรม (GPO)").strip()
    received_by = (data.get("received_by") or "").strip()
    if not received_by or received_by in ("เภสัชกร/เจ้าหน้าที่", "เจ้าหน้าที่"):
        received_by = default_receiver
    notes = (data.get("notes") or "").strip()

    if str(data.get("input_unit") or "").lower() == "pack":
        drug_row = (database.get_drug_by_id(int(drug_id)) if str(drug_id or "").isdigit()
                    else database.get_drug_by_code(str(drug_code or "").strip()))
        pack_size = (drug_row or {}).get("pack_size") or 0
        if not pack_size or pack_size <= 1:
            return jsonify({"ok": False, "error": "ยานี้ยังไม่ได้ตั้ง 'จำนวนต่อกล่อง' จึงรับเข้าเป็นกล่องไม่ได้"}), 400
        pack_unit = (drug_row.get("pack_unit") or "กล่อง").strip() or "กล่อง"
        notes = (notes + f" [รับ {quantity:g} {pack_unit}]").strip()
        quantity = round(float(quantity) * pack_size, 6)
        quantity = int(quantity) if float(quantity).is_integer() else quantity
        if cost_per_unit not in (None, ""):
            cost_per_unit = round(float(cost_per_unit) / pack_size, 6)   # cost was typed per pack

    success, result = database.stock_in(
        drug_id_or_code=target,
        quantity=quantity,
        lot_number=lot_number,
        cost_per_unit=cost_per_unit,
        expiry_date=expiry_date,
        supplier=supplier,
        received_by=received_by,
        notes=notes,
        created_at=data.get("created_at")
    )

    if not success:
        return jsonify({"ok": False, "error": result}), 400

    audit('STOCK_IN', 'drug', result.get('drug_id',''), result.get('drug_name',''),
          f"รับเข้า {quantity} {result.get('unit','')} | Lot: {lot_number} | Supplier: {supplier}")

    # Sync inventory to Google Sheets in background
    trigger_bg_sheet_sync()

    # LINE Bot Stock In Notification
    import threading
    def _bg_notify_stock_in(res):
        try:
            from line_service import line_bot
            line_bot.send_stock_in_notification(res)
        except Exception as err:
            logger.error(f"Error sending LINE stock in notification: {err}")
    res_notify = dict(result)
    res_notify['user_email'] = actor_email
    res_notify['user_name'] = actor_name
    res_notify['received_by'] = received_by
    threading.Thread(target=_bg_notify_stock_in, args=(res_notify,), daemon=True).start()

    return jsonify({
        "ok": True,
        "result": result,
        "message": f"รับเข้า '{result['drug_name']}' จำนวน {result['quantity']} {result['unit']} สำเร็จ (คงเหลือใหม่ {result['balance_after']} {result['unit']})"
    })

@app.route("/api/stock-in/logs", methods=["GET"])
@login_required
def list_stock_in_logs():
    limit = _int_arg("limit", 100, lo=1, hi=1000)
    date_filter = request.args.get("date")
    start_date = request.args.get("start_date")
    end_date = request.args.get("end_date")
    drug_id = request.args.get("drug_id")
    logs = database.get_stock_in_logs(
        limit=limit,
        drug_id=drug_id,
        date_filter=date_filter,
        start_date=start_date,
        end_date=end_date
    )
    return jsonify({"ok": True, "logs": logs, "count": len(logs)})

@app.route("/api/stock-in/<int:log_id>", methods=["GET"])
@login_required
def get_stock_in_endpoint(log_id):
    log = database.get_stock_in_log(log_id)
    if not log:
        return jsonify({"ok": False, "error": f"ไม่พบรายการรับยาเข้ารหัส #{log_id}"}), 404
    return jsonify({"ok": True, "log": log})

@app.route("/api/stock-in/<int:log_id>", methods=["PUT", "POST"])
@login_required
def update_stock_in_endpoint(log_id):
    data = _json_dict()
    if "received_by" in data and data.get("received_by") is not None:
        rec_by = (data.get("received_by") or "").strip()
        if not rec_by or rec_by in ("เภสัชกร/เจ้าหน้าที่", "เจ้าหน้าที่"):
            rec_by = current_user().get('name') or current_user().get('email') or 'ผู้ดูแลระบบคลังยา (Admin)'
    else:
        rec_by = None

    quantity = data.get("quantity")
    cost_per_unit = data.get("cost_per_unit")
    if quantity is not None and not _is_finite_num(quantity):
        return jsonify({"ok": False, "error": "จำนวนรับเข้าต้องเป็นตัวเลข"}), 400
    if cost_per_unit not in (None, ""):
        try:
            c_val = float(cost_per_unit)
            if not math.isfinite(c_val) or c_val < 0:
                return jsonify({"ok": False, "error": "ราคาทุนต้องเป็นตัวเลขที่ไม่ติดลบ"}), 400
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "ราคาทุนต้องเป็นตัวเลข"}), 400

    if str(data.get("input_unit") or "").lower() == "pack":
        existing_log = database.get_stock_in_log(log_id)
        if not existing_log:
            return jsonify({"ok": False, "error": f"ไม่พบรายการรับยาเข้ารหัส #{log_id}"}), 404
        drug_id = existing_log.get("drug_id")
        drug_row = database.get_drug_by_id(drug_id) if drug_id else None
        pack_size = (drug_row or {}).get("pack_size") or 0
        if not pack_size or pack_size <= 1:
            return jsonify({"ok": False, "error": "ยานี้ยังไม่ได้ตั้ง 'จำนวนต่อกล่อง' จึงแก้ไขเป็นกล่องไม่ได้"}), 400
        if quantity is not None:
            try:
                q_pack = float(quantity)
                if not math.isfinite(q_pack) or q_pack <= 0:
                    return jsonify({"ok": False, "error": "จำนวนรับเข้าต้องมากกว่า 0"}), 400
                q_base = round(q_pack * pack_size, 6)
                quantity = int(q_base) if float(q_base).is_integer() else q_base
            except (TypeError, ValueError):
                return jsonify({"ok": False, "error": "จำนวนรับเข้าต้องเป็นตัวเลข"}), 400
        if cost_per_unit not in (None, ""):
            cost_per_unit = round(float(cost_per_unit) / pack_size, 6)

    success, result = database.update_stock_in_log(
        log_id,
        quantity=quantity,
        lot_number=data.get("lot_number"),
        expiry_date=data.get("expiry_date"),
        cost_per_unit=cost_per_unit,
        supplier=data.get("supplier"),
        received_by=rec_by,
        notes=data.get("notes"),
        created_at=data.get("created_at")
    )
    if not success:
        return jsonify({"ok": False, "error": result}), 400

    audit("UPDATE_STOCK_IN", "stock_in_log", log_id, result.get("drug_name", ""),
          f"แก้ไขรายการรับเข้าย้อนหลัง: จำนวน {result.get('quantity')} {result.get('unit', '')} | Lot {result.get('lot_number')} | ผู้จำหน่าย {result.get('supplier')} | วันที่ {result.get('created_at')}")

    trigger_bg_sheet_sync()
    return jsonify({"ok": True, "log": result, "message": f"แก้ไขรายการรับเข้ายา '{result.get('drug_name')}' เรียบร้อยแล้ว"})

@app.route("/api/stock-in/<int:log_id>/void", methods=["POST"])
@app.route("/api/stock-in/<int:log_id>", methods=["DELETE"])   # POST on this URL belongs to the edit endpoint above
@app.route("/api/stock-in/<int:log_id>/delete", methods=["POST", "DELETE"])
@login_required
def void_stock_in_endpoint(log_id):
    data = _json_dict()
    reason = _clean_text(data.get("reason") or "ยกเลิกรายการรับเข้าโดยเจ้าหน้าที่", 300) or "ยกเลิกรายการรับเข้าโดยเจ้าหน้าที่"

    u = current_user()
    actor_email = u.get('email', '')
    actor_name = u.get('name', '')
    voided_by = f"{actor_name} ({actor_email})" if actor_name and actor_name != actor_email else (actor_email or "เภสัชกร/เจ้าหน้าที่")

    success, result = database.void_stock_in_log(log_id, reason=reason, voided_by=voided_by)
    if not success:
        return jsonify({"ok": False, "error": result}), 400

    audit("VOID_STOCK_IN", "stock_in_log", log_id, result.get("drug_name", ""),
          f"ยกเลิกรายการรับเข้า คืนสต็อกลดลง {result.get('quantity')} หน่วย | Lot {result.get('lot_number')} | คงเหลือใหม่: {result.get('new_stock', '-')} | เหตุผล: {reason}")

    trigger_bg_sheet_sync()
    return jsonify({
        "ok": True,
        "log": result,
        "message": f"ยกเลิกรายการรับเข้ายา '{result.get('drug_name')}' จำนวน {result.get('quantity')} หน่วย เรียบร้อยแล้ว (สต็อกคงเหลือใหม่: {result.get('new_stock', '-')})"
    })

@app.route("/api/analytics/summary", methods=["GET"])
@login_required
def analytics_summary():
    summary = database.get_analytics_summary()
    return jsonify({"ok": True, "analytics": summary})

@app.route("/api/dashboard/stats", methods=["GET"])
@login_required
def dashboard_stats():
    stats = database.get_dashboard_stats()
    stats["google_sheet_connected"] = google_sync.is_connected
    stats["google_spreadsheet_id"] = google_sync.spreadsheet_id or "Not Configured"
    return jsonify({"ok": True, "stats": stats})

# ─────────────────────────────────────────────────────────────
# Google Drive & Sheets Connection Settings API
# ─────────────────────────────────────────────────────────────

@app.route("/api/google/config", methods=["GET"])
@login_required
def get_google_config():
    info = google_sync.get_connection_info()
    return jsonify({"ok": True, "config": info})

@app.route("/api/google/config", methods=["POST"])
@login_required
def update_google_config():
    data = _json_dict()
    sheet_input = data.get("spreadsheet_id")
    drive_input = data.get("drive_folder_id")
    sa_input = data.get("service_account_json")

    info = google_sync.update_and_reconnect(sheet_input, drive_input, sa_input)
    if info.get("is_connected") and info.get("spreadsheet_id"):
        try:
            google_sync.ensure_pharmacy_spreadsheet()
            google_sync.sync_all_drugs_to_sheet(database.get_all_drugs())
        except Exception as e:
            logger.warning(f"Sync after config update error: {e}")

    audit('UPDATE_GOOGLE_CONFIG', 'google', '', info.get('spreadsheet_id', ''), f"Connected: {bool(info.get('is_connected'))}")
    return jsonify({"ok": True, "config": info, "message": "อัปเดตการเชื่อมต่อ Google Drive & Sheets เรียบร้อยแล้ว"})

@app.route("/api/google/auto-create-sheet", methods=["POST"])
@login_required
def auto_create_google_sheet():
    sheet_id, err = google_sync.ensure_pharmacy_spreadsheet()
    if err:
        return jsonify({"ok": False, "error": err}), 400

    try:
        google_sync.sync_all_drugs_to_sheet(database.get_all_drugs())
    except Exception:
        pass

    audit('AUTO_CREATE_GOOGLE_SHEET', 'google', sheet_id or '', sheet_id or '', 'สร้าง Google Sheet อัตโนมัติ')
    return jsonify({"ok": True, "config": google_sync.get_connection_info(), "message": "สร้าง Google Sheet สำหรับคลังยาสำเร็จแล้ว"})

@app.route("/api/google/disconnect", methods=["POST"])
@login_required
def disconnect_google_endpoint():
    google_sync.disconnect_google()
    audit('DISCONNECT_GOOGLE', 'google', '', '', 'ตัดการเชื่อมต่อ Google Workspace')
    return jsonify({"ok": True, "message": "ตัดการเชื่อมต่อ Google สำเร็จแล้ว"})

# ─────────────────────────────────────────────────────────────
# Google OAuth2 Automatic Authorization (Drive & Sheets Auto-Create)
# ─────────────────────────────────────────────────────────────

def _determine_redirect_uri():
    """Google OAuth redirect URI.

    The Host header is attacker-controlled, so it is only trusted when it is localhost, the host of BASE_URL,
    or listed in OAUTH_TRUSTED_HOSTS. Otherwise the configured BASE_URL is used. Setting OAUTH2_REDIRECT_URI
    explicitly in .env always wins.
    """
    path = "/api/auth/google/callback"
    explicit = os.environ.get("OAUTH2_REDIRECT_URI", "").strip()
    if explicit:
        return explicit

    host_header = (request.headers.get("x-forwarded-host") or request.host or "").split(",")[0].strip().lower()
    hostname = host_header.split(":")[0]
    proto = (request.headers.get("x-forwarded-proto") or ("https" if request.is_secure else "http")).split(",")[0].strip()

    if hostname in ("localhost", "127.0.0.1"):
        return f"http://localhost:{Config.PORT}{path}"

    base_host = (urllib.parse.urlparse(Config.BASE_URL).hostname or "").lower()
    if hostname and (hostname == base_host or hostname in Config.OAUTH_TRUSTED_HOSTS):
        return f"{proto if proto in ('http', 'https') else 'https'}://{host_header}{path}"

    return f"{Config.BASE_URL}{path}"

@app.route("/api/auth/google/login")
@login_required
def google_oauth_login():
    """Start Google OAuth flow to grant Drive & Sheets access automatically."""
    client_id = Config.GOOGLE_OAUTH2_CLIENT_ID
    if not client_id:
        return "Google OAuth2 Client ID not configured", 500

    redirect_uri = _determine_redirect_uri()
    state_token = secrets.token_urlsafe(32)
    database.set_app_setting(f"oauth_state_{state_token}", redirect_uri)

    params = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": "openid https://www.googleapis.com/auth/userinfo.email https://www.googleapis.com/auth/userinfo.profile https://www.googleapis.com/auth/drive.file https://www.googleapis.com/auth/spreadsheets",
        "access_type": "offline",
        "prompt": "consent",
        "state": state_token
    }
    auth_url = "https://accounts.google.com/o/oauth2/auth?" + urllib.parse.urlencode(params)
    return redirect(auth_url)

# ─────────────────────────────────────────────────────────────
# Google OAuth2 — USER LOGIN (session-based, for access control)
# ─────────────────────────────────────────────────────────────

def _determine_user_login_redirect_uri():
    # Use the registered OAuth callback URI to prevent redirect_uri_mismatch
    return _determine_redirect_uri()

@app.route("/api/auth/google/user-login")
def google_user_login():
    """Initiate Google sign-in for user authentication (session login)."""
    client_id = Config.GOOGLE_OAUTH2_CLIENT_ID
    if not client_id:
        return render_template("login.html", error="ยังไม่ได้ตั้งค่า Google OAuth2 Client ID", base_url=Config.BASE_URL, hospital_name=Config.ORG_NAME)

    redirect_uri = _determine_user_login_redirect_uri()
    state_token  = secrets.token_urlsafe(32)
    next_url     = _safe_next(request.args.get('next'))
    database.set_app_setting(f"login_state_{state_token}", f"{redirect_uri}|||{next_url}")

    params = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": "openid https://www.googleapis.com/auth/userinfo.email https://www.googleapis.com/auth/userinfo.profile",
        "access_type": "online",
        "prompt": "select_account",
        "state": state_token
    }
    auth_url = "https://accounts.google.com/o/oauth2/auth?" + urllib.parse.urlencode(params)
    return redirect(auth_url)

def _finish_user_login(code, redirect_uri, next_url):
    """Exchange authorization code, extract user profile, establish session, and record audit log."""
    try:
        token_payload = urllib.parse.urlencode({
            "code": code,
            "client_id": Config.GOOGLE_OAUTH2_CLIENT_ID,
            "client_secret": Config.GOOGLE_OAUTH2_CLIENT_SECRET,
            "redirect_uri": redirect_uri,
            "grant_type": "authorization_code"
        }).encode("utf-8")

        req = urllib.request.Request("https://oauth2.googleapis.com/token", data=token_payload, method="POST")
        with urllib.request.urlopen(req) as resp:
            token_res = json.loads(resp.read().decode("utf-8"))

        access_token = token_res.get("access_token")
        if not access_token:
            return redirect("/login?error=token_failed")

        userinfo_req = urllib.request.Request(
            "https://www.googleapis.com/oauth2/v2/userinfo",
            headers={"Authorization": f"Bearer {access_token}"}
        )
        with urllib.request.urlopen(userinfo_req) as resp:
            user_info = json.loads(resp.read().decode("utf-8"))

        email   = user_info.get("email", "").strip()
        name    = user_info.get("name", email).strip()
        picture = user_info.get("picture", "").strip()
        sub     = user_info.get("id", "").strip()

        if not email:
            return redirect("/login?error=no_email")
        if user_info.get("verified_email") is False:
            return redirect("/login?error=" + urllib.parse.quote("อีเมล Google นี้ยังไม่ได้ยืนยัน"))

        # Access control: only allow-listed accounts may sign in (when an allow-list is configured)
        if Config.ALLOWED_LOGIN_EMAILS or Config.ALLOWED_LOGIN_DOMAINS:
            domain = email.rsplit("@", 1)[-1].lower()
            if email.lower() not in Config.ALLOWED_LOGIN_EMAILS and domain not in Config.ALLOWED_LOGIN_DOMAINS:
                logger.warning(f"Google login rejected (not in allow-list): {email}")
                return redirect("/login?error=" + urllib.parse.quote("บัญชีนี้ไม่ได้รับอนุญาตให้เข้าใช้งานระบบ"))
        else:
            logger.warning(
                "ALLOWED_LOGIN_EMAILS / ALLOWED_LOGIN_DOMAINS not set: ANY Google account can sign in. "
                "Set one of them in .env to restrict access.")

        # Upsert user record in SQLite
        database.add_or_update_user(email, name, picture, sub)

        # Set Flask session
        session.permanent = True
        session['user_email']   = email
        session['user_name']    = name
        session['user_picture'] = picture

        # Write login audit log
        ip = _client_ip()
        database.log_audit_action(
            user_email=email,
            user_name=name,
            action='LOGIN',
            target_type='auth',
            target_id=sub,
            target_name=email,
            detail=f'เข้าสู่ระบบผ่าน Google สำเร็จ | IP: {ip}',
            ip_address=ip
        )
        logger.info(f"✅ User authenticated: {email} ({name}) from {ip}")

        return redirect(_safe_next(next_url))

    except Exception as e:
        logger.error(f"Google user login callback error: {e}")
        # Details stay in the server log; don't echo internal error text into a URL
        return redirect("/login?error=" + urllib.parse.quote("เข้าสู่ระบบด้วย Google ไม่สำเร็จ กรุณาลองใหม่"))

# ─────────────────────────────────────────────────────────────
# Audit Log API
# ─────────────────────────────────────────────────────────────

@app.route("/api/audit/logs", methods=["GET"])
@login_required
def get_audit_logs_api():
    limit       = _int_arg("limit", 200, lo=1, hi=2000)
    user_email  = request.args.get("user_email")
    action      = request.args.get("action")
    date_filter = request.args.get("date")
    logs = database.get_audit_logs(limit=limit, user_email=user_email, action=action, date_filter=date_filter)
    return jsonify({"ok": True, "logs": logs, "count": len(logs)})

@app.route("/api/audit/users", methods=["GET"])
@login_required
def get_users_api():
    users = database.get_all_users()
    return jsonify({"ok": True, "users": users})

@app.route("/api/auth/me", methods=["GET"])
def get_me():
    u = current_user()
    if not u['email']:
        return jsonify({"ok": False, "authenticated": False}), 401
    return jsonify({"ok": True, "authenticated": True, "user": u})


@app.route("/api/auth/google/callback")
@app.route("/api/auth/google/user-callback")
def google_oauth_callback():
    """Unified OAuth callback for both User Session Login and Google Drive/Sheets Setup."""
    error = request.args.get("error")
    if error:
        return redirect("/login?error=" + urllib.parse.quote(error))

    code = request.args.get("code")
    state = request.args.get("state")
    if not code:
        return redirect("/login?error=no_code")

    # 1. Check if this is a user login authentication flow
    saved_login = database.get_app_setting(f"login_state_{state}") if state else None
    if request.path.endswith("user-callback") and not saved_login:
        # A login callback must carry a state we issued (prevents login-CSRF / forged callbacks)
        return redirect("/login?error=" + urllib.parse.quote("เซสชันการเข้าสู่ระบบหมดอายุ กรุณาลองใหม่"))
    if saved_login:
        database.set_app_setting(f"login_state_{state}", "")   # single use: a state can't be replayed
        parts = saved_login.split("|||", 1)
        redirect_uri = parts[0] if parts[0] else _determine_user_login_redirect_uri()
        next_url = parts[1] if len(parts) > 1 else "/"
        return _finish_user_login(code, redirect_uri, next_url)

    # 2. Workspace Drive & Sheets setup — signed-in staff only, and only with a state we issued
    if not session.get("user_email"):
        return redirect("/login?error=" + urllib.parse.quote("กรุณาเข้าสู่ระบบก่อนเชื่อมต่อ Google Drive/Sheets"))
    saved_redirect_uri = database.get_app_setting(f"oauth_state_{state}") if state else None
    if not saved_redirect_uri:
        return redirect("/?google_error=" + urllib.parse.quote("คำขอเชื่อมต่อหมดอายุหรือไม่ถูกต้อง กรุณาลองใหม่"))
    database.set_app_setting(f"oauth_state_{state}", "")   # single use

    try:
        # Exchange code for token with Google
        token_payload = urllib.parse.urlencode({
            "code": code,
            "client_id": Config.GOOGLE_OAUTH2_CLIENT_ID,
            "client_secret": Config.GOOGLE_OAUTH2_CLIENT_SECRET,
            "redirect_uri": saved_redirect_uri,
            "grant_type": "authorization_code"
        }).encode("utf-8")

        req = urllib.request.Request("https://oauth2.googleapis.com/token", data=token_payload, method="POST")
        with urllib.request.urlopen(req) as resp:
            token_res = json.loads(resp.read().decode("utf-8"))

        access_token = token_res.get("access_token")
        refresh_token = token_res.get("refresh_token")

        # Get user email
        userinfo_req = urllib.request.Request(
            "https://www.googleapis.com/oauth2/v2/userinfo",
            headers={"Authorization": f"Bearer {access_token}"}
        )
        with urllib.request.urlopen(userinfo_req) as resp:
            user_info = json.loads(resp.read().decode("utf-8"))
        google_email = user_info.get("email", "unknown@gmail.com")

        # Setup workspace automatically
        ok, res = google_sync.setup_oauth_workspace(google_email, access_token, refresh_token)
        if ok:
            return redirect(f"/?google_connected=1&email={urllib.parse.quote(google_email)}")
        else:
            return redirect(f"/?google_error={urllib.parse.quote(str(res))}")

    except Exception as e:
        logger.error(f"Google OAuth callback error: {e}")
        return redirect(f"/?google_error={urllib.parse.quote(str(e))}")


# ─────────────────────────────────────────────────────────────
# Image Upload & OCR Analysis (Prescription / QR scan)
# ─────────────────────────────────────────────────────────────

@app.route("/api/scan-image", methods=["POST"])
@login_required
def scan_image():
    """
    Accepts uploaded photo of prescription, label, or QR code.
    Runs OCR and returns detected drug and quantity.
    """
    if "file" not in request.files:
        return jsonify({"ok": False, "error": "ไม่พบไฟล์ภาพที่อัปโหลด"}), 400

    f = request.files["file"]
    image_bytes = f.read()
    if not image_bytes:
        return jsonify({"ok": False, "error": "ไฟล์ภาพว่างเปล่า"}), 400

    analysis = parse_drug_from_image(image_bytes)
    return jsonify({"ok": True, "analysis": analysis})

UPLOAD_DRUG_FOLDER = os.environ.get(
    "UPLOAD_DRUG_FOLDER",
    "/tmp/uploads/drugs" if os.environ.get("VERCEL") else os.path.join(os.path.dirname(__file__), "static", "uploads", "drugs")
)
try:
    os.makedirs(UPLOAD_DRUG_FOLDER, exist_ok=True)
except Exception:
    pass
ALLOWED_IMAGE_EXTS = {"png", "jpg", "jpeg", "webp", "gif"}

def allowed_image_file(filename):
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_IMAGE_EXTS

@app.route("/api/upload/drug-image", methods=["POST"])
@login_required
def upload_drug_image():
    """Upload drug image and return accessible static URL."""
    file = request.files.get("image") or request.files.get("file")
    if not file or file.filename == "":
        return jsonify({"ok": False, "error": "ไม่พบไฟล์ภาพที่อัปโหลด"}), 400
    if not allowed_image_file(file.filename):
        return jsonify({"ok": False, "error": "รองรับเฉพาะไฟล์รูปภาพ (PNG, JPG, JPEG, WEBP, GIF)"}), 400

    # The extension alone proves nothing: make sure the bytes really are an image
    try:
        from PIL import Image
        Image.open(file.stream).verify()
        file.stream.seek(0)
    except Exception:
        return jsonify({"ok": False, "error": "ไฟล์ที่อัปโหลดไม่ใช่รูปภาพที่ถูกต้อง"}), 400

    try:
        import uuid
        ext = file.filename.rsplit(".", 1)[1].lower()
        unique_name = f"drug_{uuid.uuid4().hex[:12]}.{ext}"
        filepath = os.path.join(UPLOAD_DRUG_FOLDER, unique_name)
        file.save(filepath)
        image_url = f"/static/uploads/drugs/{unique_name}"
        return jsonify({"ok": True, "image_url": image_url})
    except Exception as e:
        logger.error(f"Error saving uploaded drug image: {e}")
        return jsonify({"ok": False, "error": f"เกิดข้อผิดพลาดในการบันทึกรูปภาพ: {str(e)}"}), 500

@app.route("/api/sync-sheet", methods=["POST"])
@login_required
def trigger_sheet_sync():
    """Manually force re-sync with Google Sheets (both inventory and dispensing logs)."""
    drugs = database.get_all_drugs()
    success1, msg1 = google_sync.sync_all_drugs_to_sheet(drugs)
    success2, msg2 = google_sync.sync_all_dispensing_logs()
    ok_all = bool(success1 and success2)
    audit('SYNC_GOOGLE_SHEET', 'google', '', '', f"ok={ok_all}")
    if not ok_all:
        err_msg = msg1 if not success1 else msg2
        return jsonify({"ok": False, "error": err_msg or "ซิงค์ Google Sheets ไม่สำเร็จ"}), 400
    return jsonify({
        "ok": True,
        "message": "ซิงค์ข้อมูลทั้งคลังยาและประวัติการตัดสต็อกขึ้น Google Sheets เรียบร้อยแล้ว"
    })

# ─────────────────────────────────────────────────────────────
# Excel Export Routes
# ─────────────────────────────────────────────────────────────

@app.route("/api/export/inventory", methods=["GET"])
@login_required
def export_inventory_excel():
    """Export all drug inventory to a styled Excel (.xlsx) file."""
    try:
        import openpyxl
        from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
        from openpyxl.utils import get_column_letter
    except ImportError:
        return jsonify({"ok": False, "error": "openpyxl is not installed"}), 500

    drugs = database.get_all_drugs()
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "รายการยาในคลัง"

    # ── Style helpers ──
    header_fill   = PatternFill("solid", fgColor="1E3A5F")
    low_fill      = PatternFill("solid", fgColor="FFF1F2")
    alt_fill      = PatternFill("solid", fgColor="F8FAFC")
    header_font   = Font(name="Calibri", bold=True, color="FFFFFF", size=11)
    body_font     = Font(name="Calibri", size=10)
    bold_font     = Font(name="Calibri", bold=True, size=10)
    danger_font   = Font(name="Calibri", bold=True, color="E11D48", size=10)
    center        = Alignment(horizontal="center", vertical="center", wrap_text=False)
    left          = Alignment(horizontal="left",   vertical="center", wrap_text=False)
    thin_side     = Side(style="thin", color="CBD5E1")
    thin_border   = Border(left=thin_side, right=thin_side, top=thin_side, bottom=thin_side)

    # ── Title row ──
    ws.merge_cells("A1:M1")
    title_cell = ws["A1"]
    title_cell.value = f"รายงานคลังยา — PharmaCore  (ส่งออก {_now_bkk().strftime('%d/%m/%Y %H:%M')})"
    title_cell.font  = Font(name="Calibri", bold=True, color="1E3A5F", size=14)
    title_cell.alignment = left
    ws.row_dimensions[1].height = 26

    # ── Header row ──
    headers = ["ลำดับ", "รหัสยา", "ชื่อยา", "ชื่อสามัญ", "หมวดหมู่",
               "รูปแบบยา", "สต็อกคงเหลือ", "หน่วย", "จุดเตือนขั้นต่ำ",
               "ราคา (บาท)", "เลขล็อต (Lot)", "วันหมดอายุ", "ตำแหน่งจัดเก็บ"]
    col_widths = [6, 13, 30, 25, 22, 20, 15, 10, 17, 13, 16, 14, 20]

    ws.append(headers)
    for c_idx, (header, width) in enumerate(zip(headers, col_widths), start=1):
        cell = ws.cell(row=2, column=c_idx)
        cell.font      = header_font
        cell.fill      = header_fill
        cell.alignment = center
        cell.border    = thin_border
        ws.column_dimensions[get_column_letter(c_idx)].width = width
    ws.row_dimensions[2].height = 22

    # ── Data rows ──
    for row_num, d in enumerate(drugs, start=1):
        min_th = d["min_threshold"] if d.get("min_threshold") is not None else 10
        is_low = (d.get("stock_qty", 0) or 0) <= min_th
        row_data = [
            row_num,
            d.get("code", ""),
            d.get("name", ""),
            d.get("generic_name") or "",
            d.get("category", ""),
            d.get("dosage_form") or "",
            d.get("stock_qty", 0),
            d.get("unit", ""),
            min_th,
            d.get("price") or 0,
            d.get("lot_number") or "",
            d.get("expiry_date") or "",
            d.get("location") or "",
        ]
        ws.append(row_data)
        xlsx_row = row_num + 2
        row_fill = low_fill if is_low else (alt_fill if row_num % 2 == 0 else None)
        for c_idx in range(1, 14):
            cell = ws.cell(row=xlsx_row, column=c_idx)
            cell.border    = thin_border
            cell.alignment = center if c_idx in (1, 7, 8, 9, 10, 11, 12) else left
            cell.font      = (danger_font if c_idx == 7 and is_low else body_font)
            if c_idx == 7 and is_low:
                cell.font = danger_font
            elif c_idx in (1, 2):
                cell.font = bold_font
            if row_fill:
                cell.fill = row_fill
        ws.row_dimensions[xlsx_row].height = 18

    # ── Freeze panes (keep header visible) ──
    ws.freeze_panes = "A3"
    ws.auto_filter.ref = f"A2:M{len(drugs) + 2}"

    buf = BytesIO()
    _save_workbook_safe(wb, buf)
    xlsx_bytes = buf.getvalue()
    filename = f"pharmacore_inventory_{_now_bkk().strftime('%Y%m%d_%H%M')}.xlsx"
    resp = make_response(xlsx_bytes)
    resp.headers["Content-Type"] = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    resp.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
    resp.headers["Content-Length"] = len(xlsx_bytes)
    return resp


@app.route("/api/export/logs", methods=["GET"])
@login_required
def export_logs_excel():
    """Export dispensing logs to a styled Excel (.xlsx) file."""
    try:
        import openpyxl
        from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
        from openpyxl.utils import get_column_letter
    except ImportError:
        return jsonify({"ok": False, "error": "openpyxl is not installed"}), 500

    date_filter    = request.args.get("date")
    start_date     = request.args.get("start_date")
    end_date       = request.args.get("end_date")
    channel_filter = request.args.get("channel")
    include_voided = request.args.get("include_voided") == "1"
    logs = database.get_dispensing_logs(
        limit=100000,
        date_filter=date_filter,
        channel_filter=channel_filter,
        start_date=start_date,
        end_date=end_date
    )
    if not include_voided:
        logs = [l for l in logs if not l.get("is_voided")]

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "ประวัติการตัดสต็อก"

    header_fill = PatternFill("solid", fgColor="0D3B66")
    alt_fill    = PatternFill("solid", fgColor="F1F5F9")
    header_font = Font(name="Calibri", bold=True, color="FFFFFF", size=11)
    body_font   = Font(name="Calibri", size=10)
    bold_font   = Font(name="Calibri", bold=True, size=10)
    red_font    = Font(name="Calibri", bold=True, color="E11D48", size=10)
    green_font  = Font(name="Calibri", bold=True, color="059669", size=10)
    center      = Alignment(horizontal="center", vertical="center")
    left        = Alignment(horizontal="left",   vertical="center")
    thin_side   = Side(style="thin", color="CBD5E1")
    thin_border = Border(left=thin_side, right=thin_side, top=thin_side, bottom=thin_side)

    # ── Title ──
    ws.merge_cells("A1:I1")
    title_cell = ws["A1"]
    if start_date and end_date:
        date_label = f" ({start_date} ถึง {end_date})"
        file_suffix = f"{start_date.replace('-', '')}_{end_date.replace('-', '')}"
    elif start_date:
        date_label = f" (ตั้งแต่ {start_date})"
        file_suffix = f"from_{start_date.replace('-', '')}"
    elif end_date:
        date_label = f" (ถึง {end_date})"
        file_suffix = f"until_{end_date.replace('-', '')}"
    elif date_filter:
        date_label = f" ({date_filter})"
        file_suffix = f"{date_filter.replace('-', '')}"
    else:
        date_label = ""
        file_suffix = datetime.now().strftime('%Y%m%d_%H%M')

    title_cell.value = f"ประวัติการตัดสต็อก — PharmaCore{date_label}  (ส่งออก {datetime.now().strftime('%d/%m/%Y %H:%M')})"
    title_cell.font  = Font(name="Calibri", bold=True, color="0D3B66", size=14)
    title_cell.alignment = left
    ws.row_dimensions[1].height = 26

    # ── Header ──
    headers    = ["ลำดับ", "วัน-เวลา", "รหัสยา", "ชื่อยา", "จำนวนจ่าย",
                  "คงก่อน", "คงหลัง", "ช่องทาง", "ผู้จ่ายยา"]
    col_widths = [6, 20, 13, 30, 13, 10, 10, 16, 22]

    ws.append(headers)
    for c_idx, (header, width) in enumerate(zip(headers, col_widths), start=1):
        cell = ws.cell(row=2, column=c_idx)
        cell.font      = header_font
        cell.fill      = header_fill
        cell.alignment = center
        cell.border    = thin_border
        ws.column_dimensions[get_column_letter(c_idx)].width = width
    ws.row_dimensions[2].height = 22

    # ── Data ──
    for row_num, l in enumerate(logs, start=1):
        row_data = [
            row_num,
            l.get("created_at", ""),
            l.get("drug_code", ""),
            l.get("drug_name", ""),
            -abs(l.get("quantity", 0)),
            l.get("balance_before", 0),
            l.get("balance_after", 0),
            l.get("channel", ""),
            l.get("dispensed_by", ""),
        ]
        ws.append(row_data)
        xlsx_row = row_num + 2
        row_fill = alt_fill if row_num % 2 == 0 else None
        for c_idx in range(1, 10):
            cell = ws.cell(row=xlsx_row, column=c_idx)
            cell.border    = thin_border
            cell.alignment = center if c_idx in (1, 5, 6, 7) else left
            if c_idx == 5:
                cell.font = red_font
            elif c_idx == 7:
                cell.font = green_font
            elif c_idx in (1, 3):
                cell.font = bold_font
            else:
                cell.font = body_font
            if row_fill:
                cell.fill = row_fill
        ws.row_dimensions[xlsx_row].height = 18

    ws.freeze_panes = "A3"
    ws.auto_filter.ref = f"A2:I{len(logs) + 2}"

    buf = BytesIO()
    _save_workbook_safe(wb, buf)
    xlsx_bytes = buf.getvalue()
    filename = f"pharmacore_logs_{file_suffix}.xlsx"
    resp = make_response(xlsx_bytes)
    resp.headers["Content-Type"] = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    resp.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
    resp.headers["Content-Length"] = len(xlsx_bytes)
    return resp


# ─────────────────────────────────────────────────────────────
# Official Thai Requisition Slip / Voucher Routes
# ─────────────────────────────────────────────────────────────

THAI_MONTHS_FULL = [
    '', 'มกราคม', 'กุมภาพันธ์', 'มีนาคม', 'เมษายน', 'พฤษภาคม', 'มิถุนายน',
    'กรกฎาคม', 'สิงหาคม', 'กันยายน', 'ตุลาคม', 'พฤศจิกายน', 'ธันวาคม'
]

def format_thai_date_full(dt_str):
    if not dt_str:
        return "-"
    try:
        parts = dt_str.split(' ')[0].split('-')
        y, m, d = int(parts[0]), int(parts[1]), int(parts[2])
        if y > 2400:
            y -= 543
        thai_year = y + 543
        return f"{d} {THAI_MONTHS_FULL[m]} พ.ศ. {thai_year}"
    except Exception:
        return str(dt_str)

def format_thai_date_short(dt_str):
    if not dt_str:
        return "-/-/----"
    try:
        parts = dt_str.split(' ')[0].split('-')
        y, m, d = int(parts[0]), int(parts[1]), int(parts[2])
        if y > 2400:
            y -= 543
        thai_year = (y + 543) % 100
        return f"{d:02d}/{m:02d}/{thai_year:02d}"
    except Exception:
        return str(dt_str)

_TH_UNITS = ['', 'หนึ่ง', 'สอง', 'สาม', 'สี่', 'ห้า', 'หก', 'เจ็ด', 'แปด', 'เก้า']
_TH_POS = ['', 'สิบ', 'ร้อย', 'พัน', 'หมื่น', 'แสน']


def _thai_chunk(n: int, has_higher: bool = False) -> str:
    """Thai words for 0 < n < 1,000,000.

    'เอ็ด' is used for a final digit 1 whenever something precedes it (11, 21, 101, 1001 ... and the 1 after
    'ล้าน' in 1,000,001), 'ยี่สิบ' for 20-29 and a bare 'สิบ' for 10-19.
    """
    s = str(n)
    length = len(s)
    out = []
    for i, ch in enumerate(s):
        d = int(ch)
        pos = length - i - 1
        if d == 0:
            continue
        if pos == 0 and d == 1 and (length > 1 or has_higher):
            out.append('เอ็ด')
        elif pos == 1 and d == 2:
            out.append('ยี่สิบ')
        elif pos == 1 and d == 1:
            out.append('สิบ')
        else:
            out.append(_TH_UNITS[d] + _TH_POS[pos])
    return ''.join(out)


def _thai_int_text(n: int) -> str:
    """Thai words for any non-negative integer (handles 'ล้าน' recursively: สิบล้าน, ร้อยล้าน, ล้านล้าน ...)."""
    if n <= 0:
        return ''
    if n < 1_000_000:
        return _thai_chunk(n)
    millions, rest = divmod(n, 1_000_000)
    return _thai_int_text(millions) + 'ล้าน' + (_thai_chunk(rest, has_higher=True) if rest else '')


def number_to_thai_text(n):
    """Spell a quantity in Thai (101 -> หนึ่งร้อยเอ็ด, 2.5 -> สองจุดห้า). Float noise is rounded to 6 decimals."""
    from decimal import Decimal, InvalidOperation
    try:
        dec = Decimal(str(round(float(n), 6)))
    except (InvalidOperation, ValueError, TypeError):
        return str(n)
    if dec == 0:
        return 'ศูนย์'
    if dec < 0:
        return 'ลบ' + number_to_thai_text(-dec)
    text = format(dec, 'f')
    int_part, _, frac_part = text.partition('.')
    frac_part = frac_part.rstrip('0')
    words = _thai_int_text(int(int_part)) or 'ศูนย์'
    if frac_part:
        words += 'จุด' + ''.join(_TH_UNITS[int(c)] if c != '0' else 'ศูนย์' for c in frac_part)
    return words


def thai_baht_text(amount):
    """Formal Thai baht text, e.g. 150.50 -> หนึ่งร้อยห้าสิบบาทห้าสิบสตางค์, 1.999 -> สองบาทถ้วน.

    The amount is rounded to whole satang first (half-up) so the satang part can never reach 100.
    """
    from decimal import Decimal, ROUND_HALF_UP, InvalidOperation
    try:
        dec = Decimal(str(float(amount))).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError, TypeError):
        return 'ศูนย์บาทถ้วน'
    if dec == 0:
        return 'ศูนย์บาทถ้วน'
    if dec < 0:
        return 'ลบ' + thai_baht_text(-dec)
    baht = int(dec)
    satang = int((dec - baht) * 100)
    text = (_thai_int_text(baht) + 'บาท') if baht > 0 else 'ศูนย์บาท'
    text += 'ถ้วน' if satang == 0 else _thai_chunk(satang) + 'สตางค์'
    return text


def sanitize_formal_signatory_name(name: str) -> str:
    """
    Filter out email addresses, informal Google account nicknames (e.g. 'FU TRUE'),
    system defaults, and usernames so they don't appear in official Thai document signatures.
    Returns clean formal name if valid, otherwise empty string '' to render dotted signature line.
    """
    if not name:
        return ""
    # Strip parenthesized email/notes e.g. "FU TRUE (mxmm2547@gmail.com)" -> "FU TRUE"
    clean = name.split("(")[0].strip() if "(" in name else name.strip()
    
    # Check for emails or domain extensions
    if "@" in clean or any(ext in clean.lower() for ext in [".com", ".co.th", ".net", ".org", "gmail", "hotmail", "yahoo"]):
        return ""
        
    # Check for system/informal tokens
    informal_tokens = {
        "fu true", "fewit", "atommic", "mratommic", "mr.atommic", "admin", "administrator",
        "user", "anonymous", "null", "none", "test", "tester", "automated tester", "automated",
        "demo", "root", "staff", "guest", "bot", "system",
        "เจ้าหน้าที่", "เจ้าหน้าที่คลังยา", "เภสัชกร/เจ้าหน้าที่", "เภสัชกร / เจ้าหน้าที่",
        "เภสัชกร / เจ้าหน้าที่คลังยา", "line user"
    }
    if clean.lower() in informal_tokens or any(tok in clean.lower() for tok in ["test", "bot", "demo", "null", "none"]):
        return ""
        
    # Check if string contains numbers (not a real person's formal Thai name)
    import re
    if re.search(r'\d', clean):
        return ""
        
    # If purely Latin characters (no Thai characters), require a space and reject single nicknames
    has_thai = any('\u0E00' <= ch <= '\u0E7F' for ch in clean)
    if not has_thai:
        if " " not in clean or clean.lower() in informal_tokens:
            return ""
            
    return clean


@app.route("/api/dispense/requisition/<int:log_id>", methods=["GET"])
@login_required
def view_single_requisition(log_id):
    """View and export official Thai requisition slip for a single dispense log with drug price."""
    log = database.get_dispensing_log_by_id(log_id)
    if not log:
        return "ไม่พบข้อมูลประวัติการตัดสต็อกสำหรับเลขที่นี้", 404

    created_at = log.get("created_at", "")
    time_str = created_at.split(" ")[1] if " " in created_at else ""
    date_str = created_at.split(" ")[0] if " " in created_at else ""

    clean_date = date_str.replace("-", "") or _now_bkk().strftime("%Y%m%d")
    requisition_no = f"REQ-{clean_date}-{log['id']:04d}"

    channel_raw = log.get("channel", "WEB_MANUAL")
    channel_map = {
        "WEB_MANUAL": "ระบบคลังยาหน้าเคาน์เตอร์",
        "QR_SCAN": "สแกน QR Code / บาร์โค้ด",
        "BARCODE_SCAN": "สแกนเนอร์บาร์โค้ด",
        "LINE_TEXT": "ระบบสั่งการผ่าน LINE Bot (ข้อความ)",
        "LINE_OCR": "ระบบสั่งการผ่าน LINE Bot (รูปภาพ/OCR)",
        "LINE_OCR_TEXT": "ระบบสั่งการผ่าน LINE Bot (อ่านฉลาก OCR)",
        "LINE_BARCODE_OR_QR": "ระบบสั่งการผ่าน LINE Bot (บาร์โค้ด/QR)",
    }
    channel_label = channel_map.get(str(channel_raw).upper(), str(channel_raw))

    dispenser_query = request.args.get("dispenser", "").strip()
    dispensed_by_raw = log.get("dispensed_by") or ""
    formal_name = dispenser_query or sanitize_formal_signatory_name(dispensed_by_raw)

    dispenser_formal_title = formal_name if formal_name else "เภสัชกร / เจ้าหน้าที่ประจำคลังยา"
    dispenser_clean_name = formal_name

    patient_raw = (log.get("patient_name") or "").strip()
    patient_name = patient_raw if patient_raw and patient_raw != "-" else "-"
    requester_dept = "หน่วยบริการตรวจรักษา / หอผู้ป่วย"

    _t = _requisition_totals([log])
    total_qty, primary_unit, qty_thai = _t["total_qty"], _t["primary_unit"], _t["total_qty_thai"]
    total_price, total_price_formatted, total_price_thai = _t["total_price"], _t["total_price_formatted"], _t["total_price_thai"]
    qty_units, active_count = _t["qty_units"], _t["active_count"]

    print_datetime = _now_bkk().strftime("%d/%m/%Y %H:%M:%S")
    ref_code = secrets.token_hex(4).upper()

    return render_template(
        "requisition_slip.html",
        requisition_no=requisition_no,
        thai_date=format_thai_date_full(created_at),
        thai_date_short=format_thai_date_short(created_at),
        time_str=time_str,
        requester_dept=requester_dept,
        patient_name=patient_name,
        channel_label=channel_label,
        purpose_text=log.get("notes") or "จ่ายยาตามใบสั่งแพทย์ / เบิกใช้เพื่อการรักษา",
        dispenser_display=dispenser_formal_title,
        dispenser_formal_title=dispenser_formal_title,
        dispenser_clean_name=dispenser_clean_name,
        requester_name=patient_name if patient_name != "-" else "",
        requester_position="ผู้ขอเบิก / ผู้รับมอบ",
        items=[log],
        total_qty=total_qty,
        primary_unit=primary_unit,
        total_qty_thai=qty_thai,
        qty_units=qty_units,
        active_count=active_count,
        total_price=total_price,
        total_price_formatted=total_price_formatted,
        total_price_thai=total_price_thai,
        print_datetime=print_datetime,
        ref_code=ref_code,
        hospital_name=Config.ORG_NAME,
        is_voided=bool(log.get("is_voided")),
        void_reason=log.get("void_reason", "")
    )


@app.route("/api/dispense/requisition-batch", methods=["GET"])
@login_required
def view_batch_requisition():
    """View and export official Thai requisition slip for multiple logs (filtered by date or range) with prices."""
    date_filter = request.args.get("date")
    start_date = request.args.get("start_date")
    end_date = request.args.get("end_date")
    channel_filter = request.args.get("channel")
    requester_input = request.args.get("requester", "").strip()

    logs = database.get_dispensing_logs(
        limit=100000,
        date_filter=date_filter,
        channel_filter=channel_filter,
        start_date=start_date,
        end_date=end_date
    )
    logs = list(reversed([l for l in logs if not l.get("is_voided")]))

    if not logs:
        return "ไม่พบข้อมูลรายการเบิกจ่ายตามเงื่อนไขที่เลือก (หรือรายการทั้งหมดถูกยกเลิกแล้ว)", 404

    norm_s = database.normalize_ymd(start_date) or start_date
    norm_e = database.normalize_ymd(end_date) or end_date
    norm_d = database.normalize_ymd(date_filter) or date_filter

    if norm_s and norm_e:
        thai_date = f"{format_thai_date_full(norm_s)} ถึง {format_thai_date_full(norm_e)}"
        batch_code = f"{norm_s.replace('-','')}_{norm_e.replace('-','')}"
    elif norm_s:
        thai_date = f"ตั้งแต่ {format_thai_date_full(norm_s)}"
        batch_code = f"from_{norm_s.replace('-','')}"
    elif norm_e:
        thai_date = f"ถึงวันที่ {format_thai_date_full(norm_e)}"
        batch_code = f"until_{norm_e.replace('-','')}"
    elif norm_d:
        thai_date = format_thai_date_full(norm_d)
        batch_code = norm_d.replace("-", "")
    else:
        today_s = _now_bkk().strftime("%Y-%m-%d")
        thai_date = format_thai_date_full(today_s)
        batch_code = _now_bkk().strftime("%Y%m%d")

    import hashlib
    batch_code = re.sub(r"[^0-9A-Za-z_]", "", batch_code)
    filter_sig = "|".join(str(x or "") for x in (date_filter, start_date, end_date, channel_filter, requester_input))
    requisition_no = f"REQ-BATCH-{batch_code}-{hashlib.md5(filter_sig.encode('utf-8')).hexdigest()[:4].upper()}"

    _t = _requisition_totals(logs)
    total_qty, primary_unit, qty_thai = _t["total_qty"], _t["primary_unit"], _t["total_qty_thai"]
    total_price, total_price_formatted, total_price_thai = _t["total_price"], _t["total_price_formatted"], _t["total_price_thai"]
    qty_units, active_count = _t["qty_units"], _t["active_count"]

    dispenser_query = request.args.get("dispenser", "").strip()
    u = current_user()
    current_actor = u.get("name") or u.get("email") or ""
    formal_name = dispenser_query or sanitize_formal_signatory_name(current_actor)

    dispenser_formal_title = formal_name if formal_name else "เภสัชกร / เจ้าหน้าที่ประจำคลังยา"
    dispenser_clean_name = formal_name

    print_datetime = datetime.now().strftime("%d/%m/%Y %H:%M:%S")
    ref_code = secrets.token_hex(4).upper()

    return render_template(
        "requisition_slip.html",
        requisition_no=requisition_no,
        thai_date=thai_date,
        thai_date_short=format_thai_date_short(date_filter or start_date or datetime.now().strftime("%Y-%m-%d")),
        time_str=datetime.now().strftime("%H:%M"),
        requester_dept=requester_input or "แผนกตรวจรักษา / หอผู้ป่วยสามัญ",
        patient_name="ตามบัญชีแนบท้าย",
        channel_label="รายงานรวมตามงวดประจำวัน",
        purpose_text="สรุปยอดการเบิกจ่ายยาและเวชภัณฑ์ประจำงวด",
        dispenser_display=dispenser_formal_title,
        dispenser_formal_title=dispenser_formal_title,
        dispenser_clean_name=dispenser_clean_name,
        requester_name="",
        requester_position="หัวหน้างาน / ผู้รับมอบ",
        items=logs,
        total_qty=total_qty,
        primary_unit=primary_unit,
        total_qty_thai=qty_thai,
        qty_units=qty_units,
        active_count=active_count,
        total_price=total_price,
        total_price_formatted=total_price_formatted,
        total_price_thai=total_price_thai,
        print_datetime=print_datetime,
        ref_code=ref_code,
        hospital_name=Config.ORG_NAME
    )


@app.route("/api/dispense/requisition/batch/<batch_id>", methods=["GET"])
@login_required
def view_prescription_batch_requisition(batch_id):
    """
    View and export official Thai consolidated A4 requisition slip for a specific multi-drug Rx Cart batch.
    Lists all medicines prescribed for this patient in a single formatted table.
    """
    logs = database.get_dispensing_logs_by_batch(batch_id)
    if not logs:
        return f"ไม่พบข้อมูลใบเบิกจ่ายยาสำหรับเลขที่ใบสั่งยา: {html_escape(batch_id)}", 404

    first_log = logs[0]
    created_at = first_log.get("created_at", "")
    time_str = created_at.split(" ")[1] if " " in created_at else ""
    date_str = created_at.split(" ")[0] if " " in created_at else ""

    requisition_no = f"REQ-{batch_id}"

    patient_raw = (first_log.get("patient_name") or "").strip()
    patient_name = patient_raw if patient_raw and patient_raw != "-" else "-"
    requester_dept = (first_log.get("requester_dept") or "").strip() or "แผนกตรวจรักษา / หอผู้ป่วยสามัญ"
    channel_label = "ใบสั่งยาอิเล็กทรอนิกส์ (Rx Cart)"

    _t = _requisition_totals(logs)
    total_qty, primary_unit, qty_thai = _t["total_qty"], _t["primary_unit"], _t["total_qty_thai"]
    total_price, total_price_formatted, total_price_thai = _t["total_price"], _t["total_price_formatted"], _t["total_price_thai"]
    qty_units, active_count = _t["qty_units"], _t["active_count"]

    dispenser_query = request.args.get("dispenser", "").strip()
    dispensed_by_raw = first_log.get("dispensed_by") or ""
    formal_name = dispenser_query or sanitize_formal_signatory_name(dispensed_by_raw)

    dispenser_formal_title = formal_name if formal_name else "เภสัชกร / เจ้าหน้าที่ประจำคลังยา"
    dispenser_clean_name = formal_name

    print_datetime = _now_bkk().strftime("%d/%m/%Y %H:%M:%S")
    ref_code = batch_id.split("-")[-1] if "-" in batch_id else secrets.token_hex(4).upper()

    is_any_voided = any(bool(l.get("is_voided")) for l in logs)
    all_voided = all(bool(l.get("is_voided")) for l in logs)

    return render_template(
        "requisition_slip.html",
        requisition_no=requisition_no,
        thai_date=format_thai_date_full(created_at),
        thai_date_short=format_thai_date_short(created_at),
        time_str=time_str,
        requester_dept=requester_dept,
        patient_name=patient_name,
        channel_label=channel_label,
        purpose_text=first_log.get("notes") or f"ใบสั่งยาผู้ป่วย ({len(logs)} รายการ) / เบิกใช้เพื่อการรักษา",
        dispenser_display=dispenser_formal_title,
        dispenser_formal_title=dispenser_formal_title,
        dispenser_clean_name=dispenser_clean_name,
        requester_name=patient_name if patient_name != "-" else "",
        requester_position="ผู้ขอเบิก / ผู้รับมอบยา",
        items=logs,
        total_qty=total_qty,
        primary_unit=primary_unit,
        total_qty_thai=qty_thai,
        qty_units=qty_units,
        active_count=active_count,
        total_price=total_price,
        total_price_formatted=total_price_formatted,
        total_price_thai=total_price_thai,
        print_datetime=print_datetime,
        ref_code=ref_code,
        hospital_name=Config.ORG_NAME,
        is_voided=is_any_voided,
        void_reason="มีรายการยาในใบสั่งนี้ถูกยกเลิก" if is_any_voided else ""
    )


@app.route("/api/export/stock-in", methods=["GET"])
@login_required
def export_stock_in_excel():
    """Export stock-in receiving logs to a styled Excel (.xlsx) file."""
    try:
        import openpyxl
        from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
        from openpyxl.utils import get_column_letter
    except ImportError:
        return jsonify({"ok": False, "error": "openpyxl is not installed"}), 500

    date_filter = request.args.get("date")
    start_date  = request.args.get("start_date")
    end_date    = request.args.get("end_date")
    drug_id     = request.args.get("drug_id")
    include_voided = request.args.get("include_voided") == "1"
    logs = database.get_stock_in_logs(
        limit=100000,
        drug_id=drug_id,
        date_filter=date_filter,
        start_date=start_date,
        end_date=end_date
    )
    if not include_voided:
        logs = [l for l in logs if not l.get("is_voided")]

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "ประวัติการรับยาเข้า"

    header_fill = PatternFill("solid", fgColor="059669")
    alt_fill    = PatternFill("solid", fgColor="F0FDF4")
    header_font = Font(name="Calibri", bold=True, color="FFFFFF", size=11)
    body_font   = Font(name="Calibri", size=10)
    bold_font   = Font(name="Calibri", bold=True, size=10)
    green_font  = Font(name="Calibri", bold=True, color="059669", size=10)
    center      = Alignment(horizontal="center", vertical="center")
    left        = Alignment(horizontal="left",   vertical="center")
    right       = Alignment(horizontal="right",  vertical="center")
    thin_side   = Side(style="thin", color="CBD5E1")
    thin_border = Border(left=thin_side, right=thin_side, top=thin_side, bottom=thin_side)

    # ── Title ──
    ws.merge_cells("A1:N1")
    title_cell = ws["A1"]
    if start_date and end_date:
        date_label = f" ({start_date} ถึง {end_date})"
        file_suffix = f"{start_date.replace('-', '')}_{end_date.replace('-', '')}"
    elif start_date:
        date_label = f" (ตั้งแต่ {start_date})"
        file_suffix = f"from_{start_date.replace('-', '')}"
    elif end_date:
        date_label = f" (ถึง {end_date})"
        file_suffix = f"until_{end_date.replace('-', '')}"
    elif date_filter:
        date_label = f" ({date_filter})"
        file_suffix = f"{date_filter.replace('-', '')}"
    else:
        date_label = ""
        file_suffix = datetime.now().strftime('%Y%m%d_%H%M')

    title_cell.value = f"ประวัติการรับยาเข้าคลัง — PharmaCore{date_label}  (ส่งออก {datetime.now().strftime('%d/%m/%Y %H:%M')})"
    title_cell.font  = Font(name="Calibri", bold=True, color="059669", size=14)
    title_cell.alignment = left
    ws.row_dimensions[1].height = 26

    # ── Header ──
    headers = [
        "ลำดับ", "วัน-เวลาที่รับ", "รหัสยา", "ชื่อยา", "เลขล็อต (Lot)",
        "จำนวนรับเข้า", "คงเหลือก่อน", "คงเหลือหลัง", "ทุน/หน่วย (฿)", "รวมมูลค่าทุน (฿)",
        "ผู้จัดจำหน่าย (Supplier)", "วันหมดอายุ", "ผู้ตรวจรับ", "หมายเหตุ"
    ]
    col_widths = [6, 20, 13, 30, 16, 14, 12, 12, 14, 16, 24, 14, 18, 22]

    ws.append(headers)
    for c_idx, (header, width) in enumerate(zip(headers, col_widths), start=1):
        cell = ws.cell(row=2, column=c_idx)
        cell.font      = header_font
        cell.fill      = header_fill
        cell.alignment = center
        cell.border    = thin_border
        ws.column_dimensions[get_column_letter(c_idx)].width = width
    ws.row_dimensions[2].height = 22

    # ── Data ──
    for row_num, l in enumerate(logs, start=1):
        row_data = [
            row_num,
            l.get("created_at", ""),
            l.get("drug_code", ""),
            l.get("drug_name", ""),
            l.get("lot_number", "-") or "-",
            l.get("quantity", 0),
            l.get("balance_before", 0),
            l.get("balance_after", 0),
            float(l.get("cost_per_unit", 0) or 0),
            float(l.get("total_cost", 0) or 0),
            l.get("supplier", "-") or "-",
            l.get("expiry_date", "-") or "-",
            l.get("received_by", "-") or "-",
            l.get("notes", "") or "",
        ]
        ws.append(row_data)
        xlsx_row = row_num + 2
        row_fill = alt_fill if row_num % 2 == 0 else None
        for c_idx in range(1, 15):
            cell = ws.cell(row=xlsx_row, column=c_idx)
            cell.border    = thin_border
            cell.alignment = center if c_idx in (1, 5, 6, 7, 8, 12) else (right if c_idx in (9, 10) else left)
            if c_idx in (6, 8, 10):
                cell.font = green_font
            elif c_idx in (1, 3):
                cell.font = bold_font
            else:
                cell.font = body_font
            if row_fill:
                cell.fill = row_fill
            if c_idx in (9, 10):
                cell.number_format = "#,##0.00"
        ws.row_dimensions[xlsx_row].height = 18

    ws.freeze_panes = "A3"
    ws.auto_filter.ref = f"A2:N{len(logs) + 2}"

    buf = BytesIO()
    _save_workbook_safe(wb, buf)
    xlsx_bytes = buf.getvalue()
    filename = f"pharmacore_stockin_{file_suffix}.xlsx"
    resp = make_response(xlsx_bytes)
    resp.headers["Content-Type"] = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    resp.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
    resp.headers["Content-Length"] = len(xlsx_bytes)
    return resp

# ─────────────────────────────────────────────────────────────
# LINE Webhook Endpoint
# ─────────────────────────────────────────────────────────────

@app.route("/webhook", methods=["POST", "GET"])
@app.route("/line/webhook", methods=["POST", "GET"])
@app.route("/api/line/webhook", methods=["POST", "GET"])
@app.route("/api/line-webhook", methods=["POST", "GET"])
@app.route("/api/webhook", methods=["POST", "GET"])
def line_webhook():
    if request.method == "GET":
        return "Pharmacy LINE Bot Webhook Active", 200

    # Only LINE may call this endpoint: verify the X-Line-Signature HMAC of the raw body
    import base64, hashlib
    secret = (Config.LINE_CHANNEL_SECRET or "").encode("utf-8")
    if not secret:
        logger.warning("LINE webhook rejected: LINE_CHANNEL_SECRET is not configured")
        return "LINE not configured", 403
    raw = request.get_data()
    expected = base64.b64encode(hmac.new(secret, raw, hashlib.sha256).digest())
    given = (request.headers.get("X-Line-Signature") or "").encode("utf-8")
    if not hmac.compare_digest(expected, given):
        logger.warning("LINE webhook rejected: invalid signature")
        return "Invalid signature", 403

    body = raw.decode("utf-8", errors="replace")
    try:
        events = json.loads(body).get("events", [])
        for ev in events:
            line_bot.handle_webhook_event(ev)
        return "OK", 200
    except Exception as e:
        logger.error(f"Error handling LINE webhook: {e}")
        return "Internal Error", 500

# ─────────────────────────────────────────────────────────────
# LINE Notification & Expiry Alert API
# ─────────────────────────────────────────────────────────────

@app.route("/api/line/config", methods=["GET"])
@login_required
def get_line_config():
    subscribers = database.get_line_subscribers()
    target_id = Config.PHARMACY_LINE_TARGET_ID or database.get_app_setting("line_notify_target") or ""
    try:
        days = int(database.get_app_setting("expiry_alert_days") or Config.EXPIRY_ALERT_DAYS or 60)
    except (TypeError, ValueError):
        days = int(Config.EXPIRY_ALERT_DAYS or 60)
    last_sent = database.get_app_setting("last_expiry_alert_sent") or "ยังไม่เคยส่ง"
    expiring = database.get_expiring_drugs(days=days)

    return jsonify({
        "ok": True,
        "is_configured": bool(Config.LINE_CHANNEL_ACCESS_TOKEN),
        "bot_basic_id": Config.LINE_BOT_BASIC_ID,
        "target_id": target_id,
        "expiry_alert_days": days,
        "expiring_count": len(expiring),
        "subscribers_count": len(subscribers),
        "subscribers": subscribers[:10],
        "last_alert_sent": last_sent,
        "webhook_url": f"{Config.BASE_URL}/webhook"
    })

@app.route("/api/line/config", methods=["POST"])
@login_required
def update_line_config():
    data = _json_dict()
    target_id = data.get("target_id")
    days = data.get("expiry_alert_days")

    if target_id is not None:
        database.set_app_setting("line_notify_target", str(target_id).strip())
    if days is not None and str(days).strip() != "":
        try:
            days_int = int(days)
            if days_int < 1 or days_int > 3650:
                return jsonify({"ok": False, "error": "จำนวนวันแจ้งเตือนต้องอยู่ระหว่าง 1 ถึง 3650 วัน"}), 400
            database.set_app_setting("expiry_alert_days", days_int)
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "จำนวนวันแจ้งเตือนต้องเป็นตัวเลขจำนวนเต็ม"}), 400

    audit('UPDATE_LINE_CONFIG', 'line', '', str(target_id or ''), f"expiry_alert_days={days}")
    return jsonify({"ok": True, "message": "อัปเดตการตั้งค่า LINE เรียบร้อยแล้ว"})

@app.route("/api/line/send-expiry-alert", methods=["POST"])
@login_required
def trigger_line_expiry_alert():
    """Manual or API trigger to send expiration alert to LINE."""
    data = _json_dict()
    days_input = data.get("days")
    try:
        days = int(days_input) if days_input else int(database.get_app_setting("expiry_alert_days") or Config.EXPIRY_ALERT_DAYS or 60)
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "จำนวนวันต้องเป็นตัวเลข"}), 400
    target_id = data.get("target_id")
    force = data.get("force", True)

    result = line_bot.send_expiring_drugs_alert(days=days, target_id=target_id, force=force)
    audit('SEND_LINE_EXPIRY_ALERT', 'line', '', str(target_id or ''), f"days={days} ok={result.get('ok')}")
    if not result.get("ok"):
        return jsonify(result), 400
    return jsonify(result)

# ─────────────────────────────────────────────────────────────
# Automatic Scheduled Expiry Alert Daemon
# ─────────────────────────────────────────────────────────────

def start_expiry_alert_scheduler():
    """
    Background daemon thread that checks expiring drugs once per day and alerts LINE.
    Runs silently in background.
    """
    import threading
    import time

    def _loop():
        time.sleep(10) # Initial grace period
        while True:
            try:
                try:
                    days = int(database.get_app_setting("expiry_alert_days") or Config.EXPIRY_ALERT_DAYS or 60)
                except (TypeError, ValueError):
                    days = int(Config.EXPIRY_ALERT_DAYS or 60)
                # Calls send_expiring_drugs_alert with force=False so it only triggers once per day
                line_bot.send_expiring_drugs_alert(days=days, force=False)
            except Exception as e:
                logger.warning(f"Expiry alert background loop error: {e}")
            time.sleep(3600 * 2) # Check every 2 hours

    scheduler_thread = threading.Thread(target=_loop, daemon=True, name="PharmacyExpiryScheduler")
    scheduler_thread.start()
    logger.info("⏰ Pharmacy Expiry Alert background scheduler started.")

# ─────────────────────────────────────────────────────────────
# System Status & Health
# ─────────────────────────────────────────────────────────────

@app.route("/api/status", methods=["GET"])
def system_status():
    return jsonify({
        "status": "healthy",
        "app": "Pharmacy Stock Management System",
        "version": "1.1.0",
        "google_sheets_connected": google_sync.is_connected,
        "line_bot_configured": bool(Config.LINE_CHANNEL_ACCESS_TOKEN),
        "expiry_alert_configured": True
    })

@app.route("/api/system/backup", methods=["POST"])
@login_required
def trigger_backup():
    try:
        res = database.perform_db_backup(backup_type="manual")
        if res.get("success"):
            audit("DATABASE_BACKUP", target_type="DATABASE", target_name=res["filename"], detail="Manual backup triggered by user")
            return jsonify({"ok": True, "data": res, "message": f"สำรองข้อมูลสำเร็จ ({res['filename']})"})
        else:
            return jsonify({"ok": False, "error": res.get("error", "ไม่สามารถสำรองข้อมูลได้")}), 500
    except Exception as e:
        logger.error(f"Backup endpoint error: {e}")
        return jsonify({"ok": False, "error": str(e)}), 500

@app.route("/api/system/backups", methods=["GET"])
@login_required
def get_backups():
    try:
        backups = database.list_db_backups()
        return jsonify({"ok": True, "backups": backups})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500

@app.route("/api/system/backup/download/<filename>", methods=["GET"])
@login_required
def download_backup_file(filename):
    safe_name = os.path.basename(filename)
    backup_file = BASE_DIR / "backups" / safe_name
    if not backup_file.exists() or not safe_name.endswith(".db"):
        return jsonify({"ok": False, "error": "ไม่พบไฟล์สำรองข้อมูลนี้"}), 404
    return send_file(str(backup_file), as_attachment=True, download_name=safe_name)

if __name__ == "__main__":
    port = Config.PORT
    print(f"\n=======================================================")
    print(f"🏥 PHARMACY STOCK MANAGEMENT SYSTEM RUNNING ON PORT {port}")
    print(f"👉 Local Access:   http://localhost:{port}")
    print(f"👉 Public Domain:  {Config.BASE_URL}")
    print(f"👉 LINE Webhook:   {Config.BASE_URL}/webhook")
    print(f"=======================================================\n")
    app.run(host="0.0.0.0", port=port, debug=False)
