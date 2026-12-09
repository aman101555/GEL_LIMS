import io
import re
import smtplib
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.mime.base import MIMEBase
from email import encoders
from fastapi import APIRouter, HTTPException, UploadFile, File
from pydantic import BaseModel
from typing import Optional, List
from datetime import datetime
from db import get_connection
from fastapi.responses import StreamingResponse
from template_processor import QuotationTemplateProcessor
from utils import resource_path

import requests
from io import BytesIO


router = APIRouter(prefix="/quotations", tags=["3. Quotations"])

VAT_RATE = 0.05

RESEND_API_KEY = "re_NqwQ7LHE_5BRb671vNkFWpgcsoNVunSHX"
SENDER_DOMAIN = "glabint.com"

# ============================================================
# Supabase Storage Config
# ============================================================
SUPABASE_URL = "https://hqwgkmbjmcxpxbwccclo.supabase.co"
SUPABASE_ANON_KEY = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJpc3MiOiJzdXBhYmFzZSIsInJlZiI6Imhxd2drbWJqbWN4cHhid2NjY2xvIiwicm9sZSI6ImFub24iLCJpYXQiOjE3NjkzNjA3MjcsImV4cCI6MjA4NDkzNjcyN30.lyvXvkNe5dYeXj6_zVGReHZDph-QZm35BFp6RcgB0Gk"   # ← paste anon key from Supabase → Settings → API
EDITED_BUCKET = "quotation-edits"


def _get_edited_file_url(quotation_id: int) -> str:
    return f"{SUPABASE_URL}/storage/v1/object/public/{EDITED_BUCKET}/edited_{quotation_id}.docx"


def _edited_file_exists(quotation_id: int) -> bool:
    url = _get_edited_file_url(quotation_id)
    try:
        response = requests.head(url, timeout=10)
        return response.status_code == 200
    except Exception:
        return False


def _upload_to_supabase(quotation_id: int, file_bytes: bytes) -> tuple[bool, str]:
    """
    Upload edited DOCX to Supabase quotation-edits bucket.
    Returns (success: bool, error_detail: str).
    Supabase Storage requires Authorization header for writes even on public buckets.
    """
    upload_url = f"{SUPABASE_URL}/storage/v1/object/{EDITED_BUCKET}/edited_{quotation_id}.docx"

    headers = {
        "Authorization": f"Bearer {SUPABASE_ANON_KEY}",
        "Content-Type": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "x-upsert": "true",
    }

    try:
        response = requests.put(upload_url, headers=headers, data=file_bytes, timeout=30)
        print(f"DEBUG Supabase upload status: {response.status_code} | body: {response.text[:300]}")
        if response.status_code in (200, 201):
            return True, ""
        else:
            return False, f"Supabase returned {response.status_code}: {response.text[:200]}"
    except Exception as e:
        print(f"ERROR uploading to Supabase: {e}")
        return False, str(e)


# ============================================================
# Pydantic Models
# ============================================================

class QuotationCreate(BaseModel):
    enquiry_id: int
    division: str
    payment_terms: Optional[str] = None
    prepared_under: Optional[str] = None
    validity_days: Optional[int] = 30


class QuotationItemCreate(BaseModel):
    description: str
    test_standard: Optional[str] = None
    unit_rate: float
    quantity: int
    net_unit: Optional[str] = None
    group_name: Optional[str] = None   # when set, the custom test is also saved to price_catalog under this group


# ============================================================
# CUSTOM TESTS -> PRICE CATALOG
# ============================================================
# A test typed in through any "+ Custom" form is saved to price_catalog, so it is
# there next time (search / group browse) instead of having to be typed again.
# Shared by Quotation Details, Walk-In Customers and the Create Test Request screen.

CUSTOM_TEST_CATALOG_RATE = 50       # AED. Catalogue price of a saved custom test, for the safe side.
                                    # (the line on the quotation / LP keeps its own rate)
CUSTOM_TEST_CODE_PREFIX = "CUS"     # CUS-0001, CUS-0002 ...

CATALOG_GROUPS = [
    "Admixture", "Aggregate", "Asphalt", "Blocks/Tiles", "Cement/Materials",
    "Concrete", "Fresh Concrete", "Geotechnical", "Grout", "Hardened Concrete",
    "In-Situ", "Lab", "Microbiology", "NDT", "Rebound", "Soil", "Steel",
    "Storage", "Water", "Waterproofing",
]


def _canonical_catalog_group(group_name):
    key = re.sub(r"\s+", "", group_name or "").lower()
    if not key:
        raise HTTPException(400, "Select a group for the custom test")
    for g in CATALOG_GROUPS:
        if re.sub(r"\s+", "", g).lower() == key:
            return g
    raise HTTPException(400, f"Unknown group '{group_name}'")


def save_custom_test_to_catalog(cur, description, test_standard, group_name):
    """
    Save a custom test to price_catalog (active, CUSTOM_TEST_CATALOG_RATE AED) and return its row.
    Runs on the caller's cursor, so it commits / rolls back together with the item being added.
    If an active catalog test with the same description + standard + group already exists it is
    reused (created=False) rather than duplicated.
    """
    desc = (description or "").strip()
    if not desc:
        raise HTTPException(400, "A custom test needs a description")
    std = (test_standard or "").strip() or None
    group = _canonical_catalog_group(group_name)

    # one at a time, so two people saving at once cannot be given the same code
    cur.execute("SELECT pg_advisory_xact_lock(hashtext('price_catalog_custom_test'))")

    cur.execute("""
        SELECT catalog_id, code, unit_rate, unit
        FROM price_catalog
        WHERE active IS DISTINCT FROM FALSE
          AND group_name = %s
          AND LOWER(TRIM(description)) = LOWER(%s)
          AND LOWER(COALESCE(TRIM(test_standard), '')) = LOWER(%s)
        ORDER BY catalog_id
        LIMIT 1
    """, (group, desc, std or ""))
    row = cur.fetchone()
    if row:
        return {
            "catalog_id": row[0], "code": row[1], "description": desc, "test_standard": std,
            "unit_rate": float(row[2]) if row[2] is not None else float(CUSTOM_TEST_CATALOG_RATE),
            "unit": row[3], "active": True, "group_name": group, "created": False,
        }

    prefix = CUSTOM_TEST_CODE_PREFIX
    cur.execute(
        f"SELECT COALESCE(MAX(CAST(SUBSTRING(code FROM {len(prefix) + 2}) AS INTEGER)), 0) "
        f"FROM price_catalog WHERE code ~ %s",
        (f"^{prefix}-[0-9]+$",),
    )
    code = f"{prefix}-{cur.fetchone()[0] + 1:04d}"

    cur.execute("""
        INSERT INTO price_catalog (code, description, test_standard, unit_rate, active, group_name)
        VALUES (%s, %s, %s, %s, TRUE, %s)
        RETURNING catalog_id
    """, (code, desc, std, CUSTOM_TEST_CATALOG_RATE, group))
    return {
        "catalog_id": cur.fetchone()[0], "code": code, "description": desc, "test_standard": std,
        "unit_rate": float(CUSTOM_TEST_CATALOG_RATE), "unit": None, "active": True,
        "group_name": group, "created": True,
    }


class SendEmailPayload(BaseModel):
    from_local: str
    to_email: str


class QuotationItemFromCatalog(BaseModel):
    catalog_id: int
    quantity: int

class ItemQuantityUpdate(BaseModel):
    quantity: int

class UnitRateUpdate(BaseModel):
    unit_rate: float

class ItemUpdate(BaseModel):
    quantity: Optional[int] = None
    unit_rate: Optional[float] = None
    test_standard: Optional[str] = None
    net_unit: Optional[str] = None
    description: Optional[str] = None

# ============================================================
# Generate Quotation Number
# ============================================================

TEMPLATE_URLS = {
    "GEO": "https://hqwgkmbjmcxpxbwccclo.supabase.co/storage/v1/object/public/templates/quotations/GEOT_fixed.docx",
    "SRV": "https://hqwgkmbjmcxpxbwccclo.supabase.co/storage/v1/object/public/templates/quotations/SRV.docx",
    "DEFAULT": "https://hqwgkmbjmcxpxbwccclo.supabase.co/storage/v1/object/public/templates/quotations/QT.docx"
}

def _generate_quotation_no(cur, division, prepared_under):
    if division == 'GEO':
        prefix = 'QG'
    elif division == 'SRV':
        prefix = 'QS'
    else:
        prefix = 'QL'

    year_short = datetime.now().strftime('%y')
    year_full = datetime.now().year

    initials = None
    if prepared_under and prepared_under.strip().upper() not in ('', 'NONE'):
        initials = prepared_under.strip().upper()[:2]

    cur.execute("LOCK TABLE quotations IN EXCLUSIVE MODE")

    cur.execute("""
        SELECT MAX(
            CAST(
                regexp_replace(
                    quotation_no,
                    '^[A-Z]+-(?:[A-Z]{2}-)?([0-9]{3})-.*$',
                    '\\1'
                ) AS INTEGER
            )
        )
        FROM quotations
        WHERE quotation_no LIKE %s
        AND EXTRACT(YEAR FROM created_at) = %s
    """, (f"{prefix}-%-{year_short}", year_full))

    max_seq = cur.fetchone()[0] or 0
    next_seq = max_seq + 1

    if initials:
        quotation_no = f"{prefix}-{initials}-{next_seq:03d}-{year_short}"
    else:
        quotation_no = f"{prefix}-{next_seq:03d}-{year_short}"

    return quotation_no


# ============================================================
# 1️⃣ CREATE QUOTATION
# ============================================================

@router.post("/", summary="Create Quotation")
def create_quotation(payload: QuotationCreate):
    conn = get_connection()
    cur = conn.cursor()

    try:
        cur.execute("SELECT enquiry_id FROM enquiries WHERE enquiry_id = %s", (payload.enquiry_id,))
        if cur.fetchone() is None:
            raise HTTPException(404, "Enquiry not found")

        if not payload.division:
            raise HTTPException(400, "Division is required")

        quotation_no = _generate_quotation_no(cur, payload.division, payload.prepared_under)
        revision = 1

        cur.execute("SELECT quotation_id FROM quotations WHERE quotation_no = %s", (quotation_no,))
        if cur.fetchone():
            quotation_no = _increment_quotation_no(cur, quotation_no)

        cur.execute("""
            INSERT INTO quotations (
                quotation_no, enquiry_id, division, revision,
                payment_terms, prepared_under, validity_days, status,
                total_amount, vat, grand_total, created_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, 'DRAFT', 0, 0, 0, NOW())
            RETURNING quotation_id
        """, (
            quotation_no, payload.enquiry_id, payload.division,
            revision, payload.payment_terms, payload.prepared_under,
            payload.validity_days
        ))

        qid = cur.fetchone()[0]
        conn.commit()

        return {
            "message": "Quotation created",
            "quotation_id": qid,
            "quotation_no": quotation_no
        }

    except Exception as e:
        conn.rollback()
        raise HTTPException(500, str(e))
    finally:
        cur.close()
        conn.close()


def _increment_quotation_no(cur, quotation_no):
    parts = quotation_no.split('-')
    if len(parts) == 4:
        try:
            seq_num = int(parts[2])
            new_seq = seq_num + 1
            return f"{parts[0]}-{parts[1]}-{new_seq:03d}-{parts[3]}"
        except:
            pass
    elif len(parts) == 3:
        try:
            seq_num = int(parts[1])
            new_seq = seq_num + 1
            return f"{parts[0]}-{new_seq:03d}-{parts[2]}"
        except:
            pass
    return quotation_no


# ============================================================
# 2️⃣ ADD ITEM FROM PRICE CATALOG
# ============================================================

@router.post("/{quotation_id}/items/from-catalog", summary="Add Item From Price Catalog")
def add_item_from_catalog(quotation_id: int, payload: QuotationItemFromCatalog):
    conn = get_connection()
    cur = conn.cursor()

    try:
        cur.execute("SELECT quotation_id FROM quotations WHERE quotation_id = %s", (quotation_id,))
        if cur.fetchone() is None:
            raise HTTPException(404, "Quotation not found")

        cur.execute("""
            SELECT code, description, test_standard, unit_rate
            FROM price_catalog
            WHERE catalog_id = %s
        """, (payload.catalog_id,))
        catalog = cur.fetchone()

        if catalog is None:
            raise HTTPException(404, "Catalog item not found")

        code, description, test_standard, unit_rate = catalog

        if payload.quantity <= 0:
            raise HTTPException(400, "Quantity must be greater than zero")

        cur.execute("""
            INSERT INTO quotation_items
                (quotation_id, item_code, description, test_standard, unit_rate, quantity)
            VALUES (%s, %s, %s, %s, %s, %s)
            RETURNING item_id
        """, (
            quotation_id, code, description, test_standard, unit_rate, payload.quantity
        ))

        item_id = cur.fetchone()[0]

        cur.execute("""
            UPDATE quotations
            SET total_amount = COALESCE(sub.total, 0),
                vat = COALESCE(sub.total, 0) * %s,
                grand_total = COALESCE(sub.total, 0) * (1 + %s)
            FROM (
                SELECT SUM(amount) AS total
                FROM quotation_items
                WHERE quotation_id = %s
            ) sub
            WHERE quotation_id = %s
            RETURNING total_amount, vat, grand_total
        """, (VAT_RATE, VAT_RATE, quotation_id, quotation_id))

        totals = cur.fetchone()
        conn.commit()

        return {
            "message": "Item added from catalog",
            "item_id": item_id,
            "quotation_id": quotation_id,
            "totals": {
                "total_amount": float(totals[0]),
                "vat": float(totals[1]),
                "grand_total": float(totals[2]),
            },
        }

    except Exception as e:
        conn.rollback()
        raise HTTPException(500, str(e))

    finally:
        cur.close()
        conn.close()


# ============================================================
# 3️⃣ ADD CUSTOM ITEM
# ============================================================

@router.post("/{quotation_id}/items", summary="Add Custom Item to Quotation")
def add_item(quotation_id: int, item: QuotationItemCreate):
    conn = get_connection()
    cur = conn.cursor()

    try:
        cur.execute("SELECT quotation_id FROM quotations WHERE quotation_id = %s", (quotation_id,))
        if cur.fetchone() is None:
            raise HTTPException(404, "Quotation not found")

        if item.unit_rate < 0 or item.quantity <= 0:
            raise HTTPException(400, "Invalid unit_rate or quantity")

        # Save the custom test to the price catalog too, so it does not have to be typed again
        catalog_item = None
        if item.group_name:
            catalog_item = save_custom_test_to_catalog(cur, item.description, item.test_standard, item.group_name)

        cur.execute("""
            INSERT INTO quotation_items (quotation_id, item_code, description, test_standard, unit_rate, quantity, net_unit)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            RETURNING item_id
        """, (quotation_id, catalog_item["code"] if catalog_item else None,
              item.description, item.test_standard, item.unit_rate, item.quantity, item.net_unit))

        item_id = cur.fetchone()[0]

        cur.execute("""
            UPDATE quotations
            SET total_amount = COALESCE(sub.total, 0),
                vat = COALESCE(sub.total, 0) * %s,
                grand_total = COALESCE(sub.total, 0) * (1 + %s)
            FROM (
                SELECT SUM(amount) AS total
                FROM quotation_items
                WHERE quotation_id = %s
            ) sub
            WHERE quotations.quotation_id = %s
            RETURNING total_amount, vat, grand_total
        """, (VAT_RATE, VAT_RATE, quotation_id, quotation_id))

        totals = cur.fetchone()
        conn.commit()

        return {
            "message": "Item added",
            "item_id": item_id,
            "quotation_id": quotation_id,
            "catalog_item": catalog_item,
            "totals": {
                "total_amount": float(totals[0]),
                "vat": float(totals[1]),
                "grand_total": float(totals[2]),
            },
        }

    except HTTPException:
        conn.rollback()
        raise
    except Exception as e:
        conn.rollback()
        raise HTTPException(500, str(e))

    finally:
        cur.close()
        conn.close()


# ============================================================
# 4️⃣ SEND QUOTATION
# ============================================================

@router.post("/{quotation_id}/send", summary="Send Quotation to Client")
def send_quotation(quotation_id: int):
    conn = get_connection()
    cur = conn.cursor()

    try:
        cur.execute("""
            UPDATE quotations
            SET status = 'SENT', approved_at = NULL
            WHERE quotation_id = %s
            RETURNING quotation_id
        """, (quotation_id,))

        if cur.fetchone() is None:
            raise HTTPException(404, "Quotation not found")

        conn.commit()
        return {"message": "Quotation sent", "quotation_id": quotation_id}

    except Exception as e:
        conn.rollback()
        raise HTTPException(500, str(e))

    finally:
        cur.close()
        conn.close()


# ============================================================
# 5️⃣ APPROVE QUOTATION
# ============================================================

@router.post("/{quotation_id}/approve", summary="Approve Quotation")
def approve_quotation(quotation_id: int):
    conn = get_connection()
    cur = conn.cursor()

    try:
        cur.execute("""
            UPDATE quotations
            SET status = 'APPROVED', approved_at = NOW()
            WHERE quotation_id = %s
            RETURNING quotation_id, enquiry_id
        """, (quotation_id,))

        row = cur.fetchone()

        if row is None:
            raise HTTPException(404, "Quotation not found")

        conn.commit()

        return {
            "message": "Quotation approved",
            "quotation_id": row[0],
            "enquiry_id": row[1]
        }

    except Exception as e:
        conn.rollback()
        raise HTTPException(500, str(e))

    finally:
        cur.close()
        conn.close()


# ============================================================
# 6️⃣ REJECT QUOTATION
# ============================================================

@router.post("/{quotation_id}/reject", summary="Reject Quotation")
def reject_quotation(quotation_id: int):
    conn = get_connection()
    cur = conn.cursor()

    try:
        cur.execute("""
            UPDATE quotations
            SET status = 'REJECTED'
            WHERE quotation_id = %s
            RETURNING quotation_id
        """, (quotation_id,))

        if cur.fetchone() is None:
            raise HTTPException(404, "Quotation not found")

        conn.commit()

        return {"message": "Quotation rejected", "quotation_id": quotation_id}

    except Exception as e:
        conn.rollback()
        raise HTTPException(500, str(e))

    finally:
        cur.close()
        conn.close()


# ============================================================
# 7️⃣ CLARIFICATION REQUEST
# ============================================================

@router.post("/{quotation_id}/clarification", summary="Request Clarification")
def clarification_request(quotation_id: int):
    conn = get_connection()
    cur = conn.cursor()

    try:
        cur.execute("""
            UPDATE quotations
            SET status = 'CLARIFICATION'
            WHERE quotation_id = %s
            RETURNING quotation_id
        """, (quotation_id,))

        if cur.fetchone() is None:
            raise HTTPException(404, "Quotation not found")

        conn.commit()

        return {"message": "Clarification added", "quotation_id": quotation_id}

    except Exception as e:
        conn.rollback()
        raise HTTPException(500, str(e))

    finally:
        cur.close()
        conn.close()


# ============================================================
# 8️⃣ CREATE REVISION
# ============================================================

@router.post("/{quotation_id}/revision", summary="Create Revision of Quotation")
def create_revision(quotation_id: int):
    conn = get_connection()
    cur = conn.cursor()

    try:
        cur.execute("""
            SELECT quotation_no, enquiry_id, division, payment_terms,
                   prepared_under, validity_days, revision
            FROM quotations
            WHERE quotation_id = %s
        """, (quotation_id,))

        orig = cur.fetchone()

        if orig is None:
            raise HTTPException(404, "Quotation not found")

        (orig_no, enquiry_id, division, payment_terms,
         prepared_under, validity_days, orig_rev) = orig

        new_rev = orig_rev + 1

        parts = orig_no.split('-')
        if len(parts) == 4:
            new_q_no = f"{orig_no}-V{new_rev}"
        else:
            base = orig_no.rsplit('-V', 1)[0]
            new_q_no = f"{base}-V{new_rev}"

        cur.execute("""
            INSERT INTO quotations (
                quotation_no, enquiry_id, division, revision,
                payment_terms, prepared_under, validity_days, status,
                total_amount, vat, grand_total, created_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, 'DRAFT', 0, 0, 0, NOW())
            RETURNING quotation_id
        """, (
            new_q_no, enquiry_id, division, new_rev,
            payment_terms, prepared_under, validity_days
        ))

        new_qid = cur.fetchone()[0]

        cur.execute("""
            INSERT INTO quotation_items (quotation_id, description, test_standard, unit_rate, quantity)
            SELECT %s, description, test_standard, unit_rate, quantity
            FROM quotation_items
            WHERE quotation_id = %s
              AND micro_sample_id IS NULL
        """, (new_qid, quotation_id))

        # Microbiology samples: copy each sample, then its parameters, re-linked
        cur.execute("""
            SELECT micro_sample_id, sample_seq, sample_details, site_temp_time, lab_temp_time
            FROM micro_samples
            WHERE quotation_id = %s
            ORDER BY sample_seq
        """, (quotation_id,))
        for old_ms_id, seq, details, site_tt, lab_tt in cur.fetchall():
            cur.execute("""
                INSERT INTO micro_samples (quotation_id, sample_seq, sample_details, site_temp_time, lab_temp_time)
                VALUES (%s, %s, %s, %s, %s)
                RETURNING micro_sample_id
            """, (new_qid, seq, details, site_tt, lab_tt))
            new_ms_id = cur.fetchone()[0]
            cur.execute("""
                INSERT INTO quotation_items
                    (quotation_id, catalog_id, item_code, description, test_standard,
                     unit, unit_rate, quantity, micro_sample_id)
                SELECT %s, catalog_id, item_code, description, test_standard,
                       unit, unit_rate, quantity, %s
                FROM quotation_items
                WHERE micro_sample_id = %s
                ORDER BY item_id
            """, (new_qid, new_ms_id, old_ms_id))

        cur.execute("""
            UPDATE quotations
            SET total_amount = sub.total,
                vat = sub.total * %s,
                grand_total = sub.total * (1 + %s)
            FROM (
                SELECT SUM(amount) AS total
                FROM quotation_items
                WHERE quotation_id = %s
            ) sub
            WHERE quotation_id = %s
            RETURNING total_amount, vat, grand_total
        """, (VAT_RATE, VAT_RATE, new_qid, new_qid))

        totals = cur.fetchone()
        conn.commit()

        return {
            "message": "Revision created",
            "new_quotation_id": new_qid,
            "new_quotation_no": new_q_no,
            "totals": {
                "total_amount": float(totals[0]),
                "vat": float(totals[1]),
                "grand_total": float(totals[2]),
            }
        }

    except Exception as e:
        conn.rollback()
        raise HTTPException(500, str(e))
    finally:
        cur.close()
        conn.close()


# ============================================================
# 9️⃣ LIST QUOTATIONS
# ============================================================

@router.get("/", summary="List All Quotations")
def list_quotations(limit: int = 100, offset: int = 0):
    conn = get_connection()
    cur = conn.cursor()
    try:
        cur.execute("""
            SELECT q.quotation_id, q.quotation_no, q.division, q.revision,
                   q.status, q.total_amount, q.grand_total,
                   e.enquiry_ref, c.client_id, c.name, c.email
            FROM quotations q
            LEFT JOIN enquiries e ON q.enquiry_id = e.enquiry_id
            LEFT JOIN clients c ON e.client_id = c.client_id
            ORDER BY q.quotation_id DESC
            LIMIT %s OFFSET %s
        """, (limit, offset))
        rows = cur.fetchall()
        return [
            {
                "quotation_id": r[0],
                "quotation_no": r[1],
                "division": r[2],
                "revision": r[3],
                "status": r[4],
                "total_amount": float(r[5] or 0),
                "grand_total": float(r[6] or 0),
                "enquiry_ref": r[7],
                "client_id": r[8],
                "client_name": r[9],
                "client_email": r[10],
            }
            for r in rows
        ]
    except Exception as e:
        raise HTTPException(500, str(e))
    finally:
        cur.close()
        conn.close()


# ============================================================
# GET /quotations/verified
# ============================================================

@router.get("/verified", summary="List Verified Quotations (ready to become projects)")
def list_verified_quotations():
    conn = get_connection()
    cur = conn.cursor()
    try:
        cur.execute("""
            SELECT q.quotation_id, q.quotation_no, q.division, q.revision,
                   q.status, q.total_amount, q.grand_total,
                   e.enquiry_ref, c.client_id, c.name,
                   q.verified_at
            FROM quotations q
            LEFT JOIN enquiries e ON q.enquiry_id = e.enquiry_id
            LEFT JOIN clients c ON e.client_id = c.client_id
            WHERE q.status = 'APPROVED'
              AND q.receipt_path IS NOT NULL
              AND q.verified_at IS NOT NULL
            ORDER BY q.verified_at DESC
        """)

        rows = cur.fetchall()
        return [
            {
                "quotation_id": r[0],
                "quotation_no": r[1],
                "division": r[2],
                "revision": r[3],
                "status": r[4],
                "total_amount": float(r[5] or 0),
                "grand_total": float(r[6] or 0),
                "enquiry_ref": r[7],
                "client_id": r[8],
                "client_name": r[9],
                "verified_at": r[10].isoformat() if r[10] else None,
            }
            for r in rows
        ]
    except Exception as e:
        raise HTTPException(500, str(e))
    finally:
        cur.close()
        conn.close()


# ============================================================
# DOWNLOAD QUOTATION
# Smart download: returns edited file if uploaded, otherwise generates fresh
# ============================================================

@router.get("/{quotation_id}/download", summary="Download Quotation as Word Document")
def download_quotation(quotation_id: int):
    """
    Smart download logic:
    1. Check if an edited file exists in Supabase quotation-edits bucket
    2. If yes → serve that exact file (preserves manual edits like changed text)
    3. If no → generate fresh from template
    """
    conn = get_connection()
    cur = conn.cursor()

    try:
        # Fetch quotation number for filename (needed either way)
        cur.execute("""
            SELECT q.quotation_no, q.division
            FROM quotations q
            WHERE q.quotation_id = %s
        """, (quotation_id,))

        row = cur.fetchone()
        if not row:
            raise HTTPException(404, "Quotation not found")

        quotation_no, division = row
        filename = f"Quotation_{quotation_no}_{division}.docx"

        # ── Step 1: Check for edited version ──────────────────────
        edited_url = _get_edited_file_url(quotation_id)
        edited_exists = _edited_file_exists(quotation_id)

        if edited_exists:
            # Serve the user-uploaded edited file directly
            edited_response = requests.get(edited_url, timeout=30)
            if edited_response.status_code == 200:
                return StreamingResponse(
                    BytesIO(edited_response.content),
                    media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                    headers={"Content-Disposition": f"attachment; filename={filename}"}
                )

        # ── Step 2: No edited version → generate fresh ─────────────
        cur.execute("""
            SELECT
                q.quotation_id, q.quotation_no, q.division, q.revision,
                q.status, q.total_amount, q.vat, q.grand_total,
                q.payment_terms, q.validity_days, q.created_at,
                e.enquiry_ref, e.project_name, e.location,
                e.enquiry_date,
                c.client_id, c.name, c.contact_person, c.email,
                c.phone, c.address
            FROM quotations q
            LEFT JOIN enquiries e ON q.enquiry_id = e.enquiry_id
            LEFT JOIN clients c ON e.client_id = c.client_id
            WHERE q.quotation_id = %s
        """, (quotation_id,))

        full_row = cur.fetchone()
        if not full_row:
            raise HTTPException(404, "Quotation not found")

        division = full_row[2]

        division_names = {'GEO': 'Geotechnical', 'SRV': 'Services', 'MAT': 'Material Testing'}
        division_full_name = division_names.get(division, division)

        cur.execute("""
            SELECT description, test_standard, unit_rate, quantity,
                   COALESCE(amount, unit_rate * quantity) as amount,
                   COALESCE(unit, 'No.') as unit,
                   net_unit
            FROM quotation_items
            WHERE quotation_id = %s
            ORDER BY item_id
        """, (quotation_id,))

        items = [
            {"description": r[0], "test_standard": r[1], "unit_rate": float(r[2]),
             "quantity": r[3], "amount": float(r[4]), "unit": r[5], "net_unit": r[6]}
            for r in cur.fetchall()
        ]

        quotation_data = {
            "quotation_id": full_row[0], "quotation_no": full_row[1], "division": division,
            "division_full_name": division_full_name, "revision": full_row[3],
            "total_amount": float(full_row[5] or 0), "vat": float(full_row[6] or 0),
            "grand_total": float(full_row[7] or 0), "payment_terms": full_row[8],
            "validity_days": full_row[9], "created_at": full_row[10], "enquiry_ref": full_row[11],
            "project_name": full_row[12] or "Proposed Project", "location": full_row[13] or "Dubai, UAE"
        }
        client_data = {
            "name": full_row[16] or "", "contact_person": full_row[17] or "",
            "email": full_row[18] or "", "phone": full_row[19] or "", "address": full_row[20] or ""
        }

        template_url = TEMPLATE_URLS.get(division, TEMPLATE_URLS["DEFAULT"])
        response = requests.get(template_url)
        if response.status_code != 200:
            raise HTTPException(500, f"Cloud Template for {division} not found at {template_url}")

        template_stream = BytesIO(response.content)
        template_processor = QuotationTemplateProcessor(template_stream)
        doc_bytes = template_processor.process_quotation(quotation_data, client_data, items)

        return StreamingResponse(
            io.BytesIO(doc_bytes.getvalue()),
            media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            headers={"Content-Disposition": f"attachment; filename={filename}"}
        )

    except Exception as e:
        raise HTTPException(500, f"Generation failed: {str(e)}")
    finally:
        cur.close()
        conn.close()


# ============================================================
# UPLOAD EDITED QUOTATION
# User edits the DOCX manually and uploads it here.
# Future downloads will serve this file instead of regenerating.
# ============================================================

@router.post("/{quotation_id}/upload-edited", summary="Upload Manually Edited Quotation DOCX")
async def upload_edited_quotation(quotation_id: int, file: UploadFile = File(...)):
    conn = get_connection()
    cur = conn.cursor()

    try:
        cur.execute("SELECT quotation_id, quotation_no FROM quotations WHERE quotation_id = %s", (quotation_id,))
        row = cur.fetchone()
        if not row:
            raise HTTPException(404, "Quotation not found")

        quotation_no = row[1]

        if not file.filename.endswith('.docx'):
            raise HTTPException(400, "Only .docx files are accepted")

        file_bytes = await file.read()

        if len(file_bytes) == 0:
            raise HTTPException(400, "Uploaded file is empty")

        success, error_detail = _upload_to_supabase(quotation_id, file_bytes)

        if not success:
            raise HTTPException(500, f"Storage upload failed: {error_detail}")

        return {
            "message": "Edited quotation uploaded successfully",
            "quotation_id": quotation_id,
            "quotation_no": quotation_no,
        }

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, str(e))
    finally:
        cur.close()
        conn.close()


# ============================================================
# CHECK IF EDITED FILE EXISTS
# ============================================================

@router.get("/{quotation_id}/edited-file-status", summary="Check if Edited File Exists")
def check_edited_file_status(quotation_id: int):
    """Check whether an edited file exists for this quotation."""
    exists = _edited_file_exists(quotation_id)
    return {
        "quotation_id": quotation_id,
        "has_edited_file": exists,
        "edited_file_url": _get_edited_file_url(quotation_id) if exists else None
    }


# ============================================================
# DELETE EDITED FILE (Revert to auto-generate)
# ============================================================

@router.delete("/{quotation_id}/edited-file", summary="Delete Edited File (Revert to Auto-Generated)")
def delete_edited_file(quotation_id: int):
    """
    Deletes the stored edited DOCX from Supabase.
    Future downloads will regenerate from template instead.
    """
    delete_url = f"{SUPABASE_URL}/storage/v1/object/{EDITED_BUCKET}/edited_{quotation_id}.docx"

    headers = {}
    if SUPABASE_SERVICE_KEY:
        headers["Authorization"] = f"Bearer {SUPABASE_SERVICE_KEY}"

    try:
        response = requests.delete(delete_url, headers=headers, timeout=10)
        if response.status_code in (200, 204):
            return {
                "message": "Edited file deleted. Downloads will now regenerate from template.",
                "quotation_id": quotation_id
            }
        else:
            raise HTTPException(500, f"Failed to delete from Supabase: {response.text}")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, str(e))


# ============================================================
# 🔟 QUOTATION DETAILS
# ============================================================

@router.get("/{quotation_id}", summary="Get Quotation Details")
def quotation_details(quotation_id: int):
    conn = get_connection()
    cur = conn.cursor()

    try:
        cur.execute("""
            SELECT q.quotation_id, q.quotation_no, q.division, q.revision,
                   q.status, q.total_amount, q.vat, q.grand_total,
                   q.payment_terms, q.validity_days,
                   e.enquiry_ref,
                   c.client_id, c.name, c.contact_person, c.email,
                   e.project_name, e.location
            FROM quotations q
            LEFT JOIN enquiries e ON q.enquiry_id = e.enquiry_id
            LEFT JOIN clients c ON e.client_id = c.client_id
            WHERE q.quotation_id = %s
        """, (quotation_id,))

        row = cur.fetchone()

        if not row:
            raise HTTPException(404, "Quotation not found")

        cur.execute("""
            SELECT qi.description, qi.test_standard, qi.unit_rate, qi.quantity,
                   qi.amount, qi.net_unit, qi.item_id, qi.micro_sample_id,
                   ms.sample_seq, ms.sample_details, qi.unit
            FROM quotation_items qi
            LEFT JOIN micro_samples ms ON ms.micro_sample_id = qi.micro_sample_id
            WHERE qi.quotation_id = %s
            ORDER BY qi.item_id
        """, (quotation_id,))

        items = [
            {
                "description": r[0],
                "test_standard": r[1],
                "unit_rate": float(r[2]),
                "quantity": r[3],
                "amount": float(r[4]),
                "net_unit": r[5],
                "item_id": r[6],
                "micro_sample_id": r[7],
                "sample_seq": r[8],
                "sample_details": r[9],
                "unit": r[10],
            }
            for r in cur.fetchall()
        ]

        micro_samples = _fetch_micro_samples(cur, quotation_id)

        # Also check if edited file exists
        has_edited_file = _edited_file_exists(quotation_id)

        return {
            "quotation_id": row[0],
            "quotation_no": row[1],
            "division": row[2],
            "revision": row[3],
            "status": row[4],
            "total_amount": float(row[5] or 0),
            "vat": float(row[6] or 0),
            "grand_total": float(row[7] or 0),
            "payment_terms": row[8],
            "validity_days": row[9],
            "enquiry_ref": row[10],
            "client_id": row[11],
            "client_name": row[12],
            "client_contact": row[13],
            "client_email": row[14],
            "project_name": row[15],
            "location": row[16],
            "items": items,
            "micro_samples": micro_samples,
            "has_edited_file": has_edited_file,
        }

    except Exception as e:
        raise HTTPException(500, str(e))

    finally:
        cur.close()
        conn.close()


# ============================================================
# PRICE CATALOG
# ============================================================

@router.get("/price-catalog/", summary="Get Active Price Catalog Items")
def get_price_catalog():
    conn = get_connection()
    cur = conn.cursor()

    try:
        cur.execute("""
            SELECT catalog_id, code, description, test_standard, unit_rate, unit, active, group_name
            FROM price_catalog
            WHERE active = true
            ORDER BY code
        """)

        items = cur.fetchall()

        return [
            {
                "catalog_id": item[0],
                "code": item[1],
                "description": item[2],
                "test_standard": item[3],
                "unit_rate": float(item[4]),
                "unit": item[5],
                "active": item[6],
                "group_name": item[7]
            }
            for item in items
        ]

    except Exception as e:
        raise HTTPException(500, f"Failed to fetch price catalog: {str(e)}")
    finally:
        cur.close()
        conn.close()


# ============================================================
# UPDATE ITEM
# ============================================================

@router.put("/{quotation_id}/items/{item_index}", summary="Update Item Quantity, Unit Rate, or Test Standard")
def update_item(quotation_id: int, item_index: int, payload: ItemUpdate):
    conn = get_connection()
    cur = conn.cursor()

    try:
        cur.execute("""
            SELECT status FROM quotations
            WHERE quotation_id = %s
        """, (quotation_id,))

        quote = cur.fetchone()

        if not quote:
            raise HTTPException(404, "Quotation not found")

        if quote[0] not in ['DRAFT', 'APPROVED']:
            raise HTTPException(400, "Only DRAFT or APPROVED quotations can be modified")

        cur.execute("""
            SELECT item_id, unit_rate, quantity, test_standard, net_unit, description
            FROM quotation_items
            WHERE quotation_id = %s
            ORDER BY item_id
            OFFSET %s LIMIT 1
        """, (quotation_id, item_index))

        item = cur.fetchone()

        if not item:
            raise HTTPException(404, "Item not found")

        item_id, current_unit_rate, current_quantity, current_test_standard, current_net_unit, current_description = item

        quantity = payload.quantity
        unit_rate = payload.unit_rate
        test_standard = payload.test_standard
        net_unit = payload.net_unit
        description = payload.description

        update_field = None
        new_value = None
        current_value = None

        if quantity is not None:
            if quantity <= 0:
                raise HTTPException(400, "Quantity must be greater than zero")
            update_field = 'quantity'
            new_value = quantity
            current_value = current_quantity
        elif unit_rate is not None:
            if unit_rate < 0:
                raise HTTPException(400, "Unit rate cannot be negative")
            update_field = 'unit_rate'
            new_value = unit_rate
            current_value = current_unit_rate
        elif test_standard is not None:
            update_field = 'test_standard'
            new_value = test_standard
            current_value = current_test_standard
        elif net_unit is not None:
            update_field = 'net_unit'
            new_value = net_unit
            current_value = current_net_unit
        elif description is not None:
            update_field = 'description'
            new_value = description
            current_value = current_description
        else:
            raise HTTPException(400, "Must provide quantity, unit_rate, test_standard, net_unit, or description")

        if update_field == 'quantity':
            cur.execute("""
                UPDATE quotation_items SET quantity = %s WHERE item_id = %s RETURNING amount
            """, (new_value, item_id))
        elif update_field == 'unit_rate':
            cur.execute("""
                UPDATE quotation_items SET unit_rate = %s WHERE item_id = %s RETURNING amount
            """, (new_value, item_id))
        elif update_field == 'test_standard':
            cur.execute("""
                UPDATE quotation_items SET test_standard = %s WHERE item_id = %s RETURNING amount
            """, (new_value, item_id))
        elif update_field == 'net_unit':
            cur.execute("""
                UPDATE quotation_items SET net_unit = %s WHERE item_id = %s RETURNING amount
            """, (new_value, item_id))
        elif update_field == 'description':
            cur.execute("""
                UPDATE quotation_items SET description = %s WHERE item_id = %s RETURNING amount
            """, (new_value, item_id))

        updated_amount = cur.fetchone()[0]

        if update_field in ['quantity', 'unit_rate']:
            cur.execute("""
                UPDATE quotations
                SET total_amount = COALESCE(sub.total, 0),
                    vat = COALESCE(sub.total, 0) * %s,
                    grand_total = COALESCE(sub.total, 0) * (1 + %s)
                FROM (
                    SELECT SUM(amount) AS total
                    FROM quotation_items
                    WHERE quotation_id = %s
                ) sub
                WHERE quotation_id = %s
                RETURNING total_amount, vat, grand_total
            """, (VAT_RATE, VAT_RATE, quotation_id, quotation_id))

            totals = cur.fetchone()
            total_amount = float(totals[0])
            vat = float(totals[1])
            grand_total = float(totals[2])
        else:
            cur.execute("""
                SELECT total_amount, vat, grand_total FROM quotations WHERE quotation_id = %s
            """, (quotation_id,))
            totals = cur.fetchone()
            total_amount = float(totals[0])
            vat = float(totals[1])
            grand_total = float(totals[2])

        conn.commit()

        return {
            "message": f"Item {update_field} updated",
            "item_id": item_id,
            "update_field": update_field,
            "old_value": current_value if update_field not in ('test_standard', 'net_unit', 'description') else str(current_value or ''),
            "new_value": new_value if update_field not in ('test_standard', 'net_unit', 'description') else str(new_value or ''),
            "new_amount": float(updated_amount) if update_field in ['quantity', 'unit_rate'] else None,
            "totals": {
                "total_amount": total_amount,
                "vat": vat,
                "grand_total": grand_total,
            }
        }

    except Exception as e:
        conn.rollback()
        raise HTTPException(500, str(e))
    finally:
        cur.close()
        conn.close()


# ============================================================
# DELETE ITEM
# ============================================================

@router.delete("/{quotation_id}/items/{item_index}", summary="Delete Item from Quotation")
def delete_item(quotation_id: int, item_index: int):
    conn = get_connection()
    cur = conn.cursor()

    try:
        cur.execute("""
            SELECT status FROM quotations WHERE quotation_id = %s
        """, (quotation_id,))

        quote = cur.fetchone()

        if not quote:
            raise HTTPException(404, "Quotation not found")

        if quote[0] not in ['DRAFT', 'APPROVED']:
            raise HTTPException(400, "Only DRAFT quotations can be modified")

        cur.execute("""
            SELECT item_id, micro_sample_id
            FROM quotation_items
            WHERE quotation_id = %s
            ORDER BY item_id
            OFFSET %s LIMIT 1
        """, (quotation_id, item_index))

        item = cur.fetchone()

        if not item:
            raise HTTPException(404, "Item not found")

        item_id, micro_sample_id = item

        cur.execute("DELETE FROM quotation_items WHERE item_id = %s", (item_id,))

        # Microbiology: a sample with no parameters left is removed too
        if micro_sample_id:
            cur.execute("""
                DELETE FROM micro_samples ms
                WHERE ms.micro_sample_id = %s
                  AND NOT EXISTS (
                      SELECT 1 FROM quotation_items qi WHERE qi.micro_sample_id = ms.micro_sample_id
                  )
            """, (micro_sample_id,))

        cur.execute("""
            UPDATE quotations
            SET total_amount = COALESCE(sub.total, 0),
                vat = COALESCE(sub.total, 0) * %s,
                grand_total = COALESCE(sub.total, 0) * (1 + %s)
            FROM (
                SELECT SUM(amount) AS total
                FROM quotation_items
                WHERE quotation_id = %s
            ) sub
            WHERE quotation_id = %s
            RETURNING total_amount, vat, grand_total
        """, (VAT_RATE, VAT_RATE, quotation_id, quotation_id))

        totals = cur.fetchone()
        conn.commit()

        return {
            "message": "Item deleted",
            "item_id": item_id,
            "totals": {
                "total_amount": float(totals[0]),
                "vat": float(totals[1]),
                "grand_total": float(totals[2]),
            }
        }

    except Exception as e:
        conn.rollback()
        raise HTTPException(500, str(e))
    finally:
        cur.close()
        conn.close()


# ============================================================
# SEND EMAIL
# ============================================================

@router.post("/{quotation_id}/send-email", summary="Email Quotation as Attachment")
def send_quotation_email(quotation_id: int, payload: SendEmailPayload):
    import base64, httpx

    if not payload.from_local.strip():
        raise HTTPException(400, "From address is required")
    if not payload.to_email.strip():
        raise HTTPException(400, "To address is required")

    from_email = f"{payload.from_local.strip().lower()}@{SENDER_DOMAIN}"

    conn = get_connection()
    cur = conn.cursor()

    try:
        cur.execute("""
            SELECT q.quotation_id, q.quotation_no, q.division, q.revision,
                   q.status, q.total_amount, q.vat, q.grand_total,
                   q.payment_terms, q.validity_days, q.created_at,
                   e.enquiry_ref, e.project_name, e.location, e.enquiry_date,
                   c.client_id, c.name, c.contact_person, c.email,
                   c.phone, c.address
            FROM quotations q
            LEFT JOIN enquiries e ON q.enquiry_id = e.enquiry_id
            LEFT JOIN clients c ON e.client_id = c.client_id
            WHERE q.quotation_id = %s
        """, (quotation_id,))
        row = cur.fetchone()
        if not row:
            raise HTTPException(404, "Quotation not found")

        division = row[2]
        division_names = {
            'GEO': 'Geotechnical', 'SRV': 'Services', 'MAT': 'Material Testing',
            'NDT': 'NDT', 'CHM': 'Chemical', 'BIO': 'Biological',
            'ENV': 'Environmental', 'SPJ': 'Special Jobs'
        }

        quotation_data = {
            "quotation_id": row[0], "quotation_no": row[1], "division": division,
            "division_full_name": division_names.get(division, division),
            "revision": row[3],
            "total_amount": float(row[5] or 0), "vat": float(row[6] or 0),
            "grand_total": float(row[7] or 0), "payment_terms": row[8],
            "validity_days": row[9], "created_at": row[10],
            "enquiry_ref": row[11],
            "project_name": row[12] or "Proposed Project",
            "location": row[13] or "Dubai, UAE"
        }
        client_data = {
            "name": row[16] or "", "contact_person": row[17] or "",
            "email": row[18] or "", "phone": row[19] or "", "address": row[20] or ""
        }

        filename = f"Quotation_{quotation_data['quotation_no']}.docx"

        # ── Smart: use edited file if available ──────────────────
        edited_url = _get_edited_file_url(quotation_id)
        edited_exists = _edited_file_exists(quotation_id)

        if edited_exists:
            edited_response = requests.get(edited_url, timeout=30)
            if edited_response.status_code == 200:
                doc_content = edited_response.content
            else:
                edited_exists = False  # Fall through to generate

        if not edited_exists:
            cur.execute("""
                SELECT description, test_standard, unit_rate, quantity,
                       COALESCE(amount, unit_rate * quantity) as amount,
                       COALESCE(unit, 'No.') as unit, net_unit
                FROM quotation_items
                WHERE quotation_id = %s ORDER BY item_id
            """, (quotation_id,))
            items = [
                {"description": r[0], "test_standard": r[1], "unit_rate": float(r[2]),
                 "quantity": r[3], "amount": float(r[4]), "unit": r[5], "net_unit": r[6]}
                for r in cur.fetchall()
            ]

            template_url = TEMPLATE_URLS.get(division, TEMPLATE_URLS["DEFAULT"])
            tmpl_response = requests.get(template_url)
            if tmpl_response.status_code != 200:
                raise HTTPException(500, f"Template fetch failed for division {division}")

            template_stream = BytesIO(tmpl_response.content)
            template_processor = QuotationTemplateProcessor(template_stream)
            doc_bytes = template_processor.process_quotation(quotation_data, client_data, items)
            doc_content = doc_bytes.getvalue()

        doc_b64 = base64.b64encode(doc_content).decode()

        contact_name = client_data['contact_person'] or client_data['name'] or "Sir/Madam"
        created_date = quotation_data['created_at']
        if hasattr(created_date, 'strftime'):
            date_str = created_date.strftime("%d %B %Y")
        else:
            date_str = str(created_date)[:10]

        email_html = f"""
        <div style="font-family: Arial, sans-serif; max-width: 600px; margin: 0 auto; color: #333;">
            <div style="background: #1a1a2e; padding: 24px 32px; border-radius: 8px 8px 0 0;">
                <h1 style="color: #ffffff; margin: 0; font-size: 20px; font-weight: 500;">
                    Quotation {quotation_data['quotation_no']}
                </h1>
                <p style="color: #aaa; margin: 4px 0 0; font-size: 13px;">{date_str}</p>
            </div>
            <div style="background: #f9f9f9; padding: 28px 32px; border: 1px solid #e5e5e5; border-top: none;">
                <p style="margin: 0 0 16px;">Dear {contact_name},</p>
                <p style="margin: 0 0 16px; line-height: 1.6;">
                    Please find attached our quotation <strong>{quotation_data['quotation_no']}</strong>
                    for the project <strong>{quotation_data['project_name']}</strong>.
                </p>
                <div style="background: #fff; border: 1px solid #e0e0e0; border-radius: 6px; padding: 16px 20px; margin: 20px 0;">
                    <table style="width: 100%; border-collapse: collapse; font-size: 14px;">
                        <tr>
                            <td style="padding: 5px 0; color: #666;">Quotation No.</td>
                            <td style="padding: 5px 0; text-align: right; font-weight: 500;">{quotation_data['quotation_no']}</td>
                        </tr>
                        <tr>
                            <td style="padding: 5px 0; color: #666;">Project</td>
                            <td style="padding: 5px 0; text-align: right;">{quotation_data['project_name']}</td>
                        </tr>
                        <tr>
                            <td style="padding: 5px 0; color: #666;">Total Amount (excl. VAT)</td>
                            <td style="padding: 5px 0; text-align: right;">AED {quotation_data['total_amount']:,.2f}</td>
                        </tr>
                        <tr>
                            <td style="padding: 5px 0; color: #666;">VAT (5%)</td>
                            <td style="padding: 5px 0; text-align: right;">AED {quotation_data['vat']:,.2f}</td>
                        </tr>
                        <tr style="border-top: 1px solid #eee;">
                            <td style="padding: 10px 0 5px; font-weight: 600; font-size: 15px;">Grand Total</td>
                            <td style="padding: 10px 0 5px; text-align: right; font-weight: 600; font-size: 15px; color: #1a1a2e;">AED {quotation_data['grand_total']:,.2f}</td>
                        </tr>
                    </table>
                </div>
                <p style="margin: 16px 0; line-height: 1.6; font-size: 14px; color: #555;">
                    This quotation is valid for <strong>{quotation_data['validity_days']} days</strong>
                    from the date of issue. Please review the attached document and feel free
                    to reach out if you have any questions or require clarification.
                </p>
                <p style="margin: 24px 0 0; font-size: 14px;">
                    Best regards,<br>
                    <strong>Global Engineering Laboratory</strong><br>
                    <span style="color: #888; font-size: 13px;">{from_email}</span>
                </p>
            </div>
            <div style="background: #f0f0f0; padding: 12px 32px; border-radius: 0 0 8px 8px; border: 1px solid #e5e5e5; border-top: none;">
                <p style="margin: 0; font-size: 11px; color: #999; text-align: center;">
                    Global Engineering · Dubai, UAE · www.glabint.com
                </p>
            </div>
        </div>
        """

        resend_response = httpx.post(
            "https://api.resend.com/emails",
            headers={
                "Authorization": f"Bearer {RESEND_API_KEY}",
                "Content-Type": "application/json"
            },
            json={
                "from": f"Global Engineering Laboratory <{from_email}>",
                "to": [payload.to_email.strip()],
                "subject": f"Quotation {quotation_data['quotation_no']} – {quotation_data['project_name']}",
                "html": email_html,
                "attachments": [{"filename": filename, "content": doc_b64}]
            },
            timeout=30
        )

        if resend_response.status_code not in (200, 201):
            raise HTTPException(500, f"Email send failed: {resend_response.text}")

        return {"message": f"Quotation emailed successfully to {payload.to_email.strip()}"}

    except HTTPException:
        raise
    except Exception as e:
        conn.rollback()
        raise HTTPException(500, str(e))
    finally:
        cur.close()
        conn.close()



# ============================================================
# MICROBIOLOGY  (one sample -> many parameters)
# ------------------------------------------------------------
# micro_samples holds the sample (details, site/lab temp-time, ...).
# Each parameter is a normal quotation_items row (qty 1, priced from the
# catalog) with micro_sample_id pointing at its sample. So totals, invoices,
# GR/GS and test-request allocation keep working on quotation_items as before.
# ============================================================

MICRO_GROUP = "Microbiology"


class MicroSampleIn(BaseModel):
    sample_details: str
    site_temp_time: Optional[str] = None
    lab_temp_time: Optional[str] = None
    catalog_ids: List[int]


class MicroSamplesCreate(BaseModel):
    samples: List[MicroSampleIn]


class MicroSampleUpdate(BaseModel):
    sample_details: Optional[str] = None
    site_temp_time: Optional[str] = None
    lab_temp_time: Optional[str] = None


def _fetch_micro_samples(cur, quotation_id):
    """Samples of a quotation, each with its parameters (ordered)."""
    cur.execute("""
        SELECT micro_sample_id, sample_seq, sample_details, site_temp_time, lab_temp_time
        FROM micro_samples
        WHERE quotation_id = %s
        ORDER BY sample_seq, micro_sample_id
    """, (quotation_id,))
    samples = [
        {
            "micro_sample_id": r[0],
            "sample_seq": r[1],
            "sample_details": r[2],
            "site_temp_time": r[3],
            "lab_temp_time": r[4],
            "parameters": [],
        }
        for r in cur.fetchall()
    ]
    if not samples:
        return samples

    by_id = {s["micro_sample_id"]: s for s in samples}
    cur.execute("""
        SELECT item_id, micro_sample_id, catalog_id, item_code, description,
               test_standard, unit, unit_rate
        FROM quotation_items
        WHERE quotation_id = %s AND micro_sample_id IS NOT NULL
        ORDER BY item_id
    """, (quotation_id,))
    for r in cur.fetchall():
        if r[1] in by_id:
            by_id[r[1]]["parameters"].append({
                "item_id": r[0],
                "catalog_id": r[2],
                "item_code": r[3],
                "description": r[4],
                "test_standard": r[5],
                "unit": r[6],          # TAT
                "unit_rate": float(r[7] or 0),
            })
    return samples


def _recalc_quotation_totals(cur, quotation_id):
    cur.execute("""
        UPDATE quotations
        SET total_amount = COALESCE(sub.total, 0),
            vat = COALESCE(sub.total, 0) * %s,
            grand_total = COALESCE(sub.total, 0) * (1 + %s)
        FROM (
            SELECT SUM(amount) AS total
            FROM quotation_items
            WHERE quotation_id = %s
        ) sub
        WHERE quotations.quotation_id = %s
        RETURNING total_amount, vat, grand_total
    """, (VAT_RATE, VAT_RATE, quotation_id, quotation_id))
    t = cur.fetchone()
    return {"total_amount": float(t[0]), "vat": float(t[1]), "grand_total": float(t[2])}


@router.get("/{quotation_id}/micro-samples", summary="List Microbiology Samples of a Quotation")
def list_micro_samples(quotation_id: int):
    conn = get_connection()
    cur = conn.cursor()
    try:
        return _fetch_micro_samples(cur, quotation_id)
    except Exception as e:
        raise HTTPException(500, str(e))
    finally:
        cur.close()
        conn.close()


@router.post("/{quotation_id}/micro-samples", summary="Add Microbiology Samples (each with 1+ parameters)")
def add_micro_samples(quotation_id: int, payload: MicroSamplesCreate):
    conn = get_connection()
    cur = conn.cursor()
    try:
        cur.execute("SELECT status FROM quotations WHERE quotation_id = %s", (quotation_id,))
        qrow = cur.fetchone()
        if qrow is None:
            raise HTTPException(404, "Quotation not found")
        if qrow[0] == "REJECTED":
            raise HTTPException(400, "Rejected quotations cannot be modified")
        if not payload.samples:
            raise HTTPException(400, "Add at least one sample")

        wanted = {cid for s in payload.samples for cid in s.catalog_ids}
        cur.execute("""
            SELECT catalog_id, code, description, test_standard, unit, unit_rate
            FROM price_catalog
            WHERE catalog_id = ANY(%s) AND active = true AND group_name = %s
        """, (list(wanted), MICRO_GROUP))
        catalog = {r[0]: r for r in cur.fetchall()}
        bad = wanted - set(catalog)
        if bad:
            raise HTTPException(400, f"Not active Microbiology tests: {sorted(bad)}")

        cur.execute(
            "SELECT COALESCE(MAX(sample_seq), 0) FROM micro_samples WHERE quotation_id = %s",
            (quotation_id,),
        )
        seq = cur.fetchone()[0]

        created = []
        for i, s in enumerate(payload.samples, start=1):
            details = (s.sample_details or "").strip()
            if not details:
                raise HTTPException(400, f"Sample {i}: sample details are required")
            if not s.catalog_ids:
                raise HTTPException(400, f"Sample {i}: select at least one parameter")

            seq += 1
            cur.execute("""
                INSERT INTO micro_samples (quotation_id, sample_seq, sample_details, site_temp_time, lab_temp_time)
                VALUES (%s, %s, %s, %s, %s)
                RETURNING micro_sample_id
            """, (quotation_id, seq, details, s.site_temp_time, s.lab_temp_time))
            ms_id = cur.fetchone()[0]

            item_ids = []
            for cid in dict.fromkeys(s.catalog_ids):          # de-dupe, keep order
                _, code, desc, std, unit, rate = catalog[cid]
                cur.execute("""
                    INSERT INTO quotation_items
                        (quotation_id, catalog_id, item_code, description, test_standard,
                         unit, unit_rate, quantity, micro_sample_id)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, 1, %s)
                    RETURNING item_id
                """, (quotation_id, cid, code, desc, std, unit, rate, ms_id))
                item_ids.append(cur.fetchone()[0])

            created.append({"micro_sample_id": ms_id, "sample_seq": seq, "item_ids": item_ids})

        totals = _recalc_quotation_totals(cur, quotation_id)
        conn.commit()
        return {"message": "Microbiology samples added", "samples": created, "totals": totals}

    except HTTPException:
        conn.rollback()
        raise
    except Exception as e:
        conn.rollback()
        raise HTTPException(500, str(e))
    finally:
        cur.close()
        conn.close()


@router.put("/{quotation_id}/micro-samples/{micro_sample_id}", summary="Edit Microbiology Sample Details")
def update_micro_sample(quotation_id: int, micro_sample_id: int, payload: MicroSampleUpdate):
    conn = get_connection()
    cur = conn.cursor()
    try:
        fields = payload.dict(exclude_unset=True)
        if "sample_details" in fields:
            fields["sample_details"] = (fields["sample_details"] or "").strip()
            if not fields["sample_details"]:
                raise HTTPException(400, "Sample details cannot be empty")
        if not fields:
            raise HTTPException(400, "Nothing to update")

        sets = ", ".join(f"{k} = %s" for k in fields)           # keys come from the Pydantic model
        cur.execute(
            f"UPDATE micro_samples SET {sets} WHERE micro_sample_id = %s AND quotation_id = %s RETURNING micro_sample_id",
            (*fields.values(), micro_sample_id, quotation_id),
        )
        if cur.fetchone() is None:
            raise HTTPException(404, "Sample not found on this quotation")
        conn.commit()
        return {"message": "Sample updated"}

    except HTTPException:
        conn.rollback()
        raise
    except Exception as e:
        conn.rollback()
        raise HTTPException(500, str(e))
    finally:
        cur.close()
        conn.close()


@router.delete("/{quotation_id}/micro-samples/{micro_sample_id}", summary="Delete Microbiology Sample and its Parameters")
def delete_micro_sample(quotation_id: int, micro_sample_id: int):
    conn = get_connection()
    cur = conn.cursor()
    try:
        cur.execute("SELECT status FROM quotations WHERE quotation_id = %s", (quotation_id,))
        qrow = cur.fetchone()
        if qrow is None:
            raise HTTPException(404, "Quotation not found")
        if qrow[0] not in ("DRAFT", "APPROVED"):
            raise HTTPException(400, "Only DRAFT quotations can be modified")

        cur.execute(
            "SELECT 1 FROM micro_samples WHERE micro_sample_id = %s AND quotation_id = %s",
            (micro_sample_id, quotation_id),
        )
        if cur.fetchone() is None:
            raise HTTPException(404, "Sample not found on this quotation")

        # parameters first (explicit, so a downstream-FK block gives a clear message)
        try:
            cur.execute("DELETE FROM quotation_items WHERE micro_sample_id = %s", (micro_sample_id,))
            cur.execute("DELETE FROM micro_samples WHERE micro_sample_id = %s", (micro_sample_id,))
        except Exception as fk_err:
            conn.rollback()
            if "foreign key" in str(fk_err).lower():
                raise HTTPException(409, "This sample is already used in a test request / invoice and cannot be deleted")
            raise

        totals = _recalc_quotation_totals(cur, quotation_id)
        conn.commit()
        return {"message": "Sample deleted", "totals": totals}

    except HTTPException:
        conn.rollback()
        raise
    except Exception as e:
        conn.rollback()
        raise HTTPException(500, str(e))
    finally:
        cur.close()
        conn.close()