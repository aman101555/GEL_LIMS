import json
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel
from datetime import datetime
import datetime as _dt
from typing import Optional, List
from db import get_connection
from psycopg2.extras import DictCursor
from openpyxl import load_workbook
from utils import resource_path

import tempfile
import os
from fastapi.responses import FileResponse
import requests  # For Supabase downloads
from io import BytesIO  # For handling template bytes

router = APIRouter(prefix="/test-requests", tags=["5. Test Requests"])


def download_test_request_template_from_supabase(template_url: str = None):
    """
    Download test request template from Supabase storage.
    
    Args:
        template_url: Optional specific URL. If not provided, uses default.
    
    Returns:
        BytesIO object containing the template
    """
    try:
        # Default template URL
        default_url = "https://hqwgkmbjmcxpxbwccclo.supabase.co/storage/v1/object/public/templates/test-requests/ST_Test_Request.xlsx"
        
        url = template_url or default_url
        print(f"DEBUG: Downloading test request template from Supabase: {url}")
        
        response = requests.get(url, timeout=30)
        response.raise_for_status()
        
        # Return the template as BytesIO
        template_bytesio = BytesIO(response.content)
        print(f"DEBUG: Successfully downloaded test request template ({len(response.content)} bytes)")
        
        return template_bytesio
        
    except requests.exceptions.RequestException as e:
        print(f"ERROR: Failed to download test request template from {url}: {e}")
        raise ValueError(f"Failed to download test request template from Supabase: {e}")
    except Exception as e:
        print(f"ERROR in download_test_request_template_from_supabase: {e}")
        raise


# ---------------------------
# Template Type Config
# ---------------------------
TEMPLATE_TYPES = {
    "soil": {
        "label": "Soil",
        "url": "https://hqwgkmbjmcxpxbwccclo.supabase.co/storage/v1/object/public/templates/test-requests/ST_Test_Request.xlsx",
        "generator": "soil",
    },
    "concrete": {
        "label": "Concrete (General)",
        "url": "https://hqwgkmbjmcxpxbwccclo.supabase.co/storage/v1/object/public/templates/test-requests/ConcreteG_Test_Request.xlsx",
        "generator": "concrete",
    },
    "concrete_cube": {
        "label": "Concrete Cube",
        "url": "https://hqwgkmbjmcxpxbwccclo.supabase.co/storage/v1/object/public/templates/test-requests/ConcreteCube_Test_Request.xlsx",
        "generator": "concrete",  # Same layout as concrete
    },
    "in_situ": {
        "label": "In-Situ",
        "url": "https://hqwgkmbjmcxpxbwccclo.supabase.co/storage/v1/object/public/templates/test-requests/InSitu_Test_Request.xlsx",
        "generator": "concrete",  # Same layout as concrete
    },
    "steel": {
        "label": "Steel",
        "url": "https://hqwgkmbjmcxpxbwccclo.supabase.co/storage/v1/object/public/templates/test-requests/Steel_Test_Request.xlsx",
        "generator": "steel",  # Own layout - see SteelTestRequestExcelGenerator
    },
    "water": {
        "label": "Water",
        "url": "https://hqwgkmbjmcxpxbwccclo.supabase.co/storage/v1/object/public/templates/test-requests/Water_Test_Request.xlsx",
        "generator": "water",  # Own layout - see WaterTestRequestExcelGenerator
    },
    "aggregates": {
        "label": "Aggregates",
        "url": "https://hqwgkmbjmcxpxbwccclo.supabase.co/storage/v1/object/public/templates/test-requests/Aggregates_Test_Request.xlsx",
        "generator": "concrete",  # Same layout as concrete
    },
    # "Other" catch-all category (Admixture, Geotechnical, Grout, Hardened Concrete,
    # Lab, NDT, Rebound, Storage, Waterproofing group_names). No dedicated template
    # exists yet for this category, so it temporarily reuses the soil template/layout.
    # Revisit once a proper "Other" template is designed.
    "other": {
        "label": "Other",
        "url": "https://hqwgkmbjmcxpxbwccclo.supabase.co/storage/v1/object/public/templates/test-requests/ST_Test_Request.xlsx",
        "generator": "soil",
    },
}


# ---------------------------
# Test Request Type -> price_catalog.group_name filter map
# ---------------------------
# The "Test Request Type" selector on the frontend now has 6 options that map
# onto price_catalog.group_name values (via quotation_items.catalog_id). This
# is what powers "show only tests belonging to this group" filtering on the
# Test Request Scene's test selection table.
GROUP_FILTER_MAP = {
    "soil": ["Soil", "Aggregate"],               # "Soil - Aggregate"
    "water": ["Water"],
    "in_situ": ["In-situ", "In-Situ"],           # both casings seen in data
    "steel": ["Steel"],
    "concrete": ["Asphalt", "Blocks/Tiles", "Cement/Materials", "Concrete", "Fresh Concrete"],
    "other": ["Admixture", "Geotechnical", "Grout", "Hardened Concrete", "Lab",
              "NDT", "Rebound", "Storage", "Waterproofing"],
}


class TestRequestExcelGenerator:
    def __init__(self, template_source=None, template_url=None):
        """
        Initialize test request Excel generator.
        
        template_source can be:
        1. A string (local file path)
        2. A BytesIO object (file downloaded from Supabase)
        3. None if template_url is provided
        
        template_url: Supabase URL to download template from
        """
        self.template_source = None
        
        # If template_url is provided, download from Supabase
        if template_url:
            print(f"DEBUG: Downloading test request template from URL: {template_url}")
            self.template_source = download_test_request_template_from_supabase(template_url)
        elif template_source is None:
            # Use default Supabase URL
            print(f"DEBUG: Using default test request template from Supabase")
            self.template_source = download_test_request_template_from_supabase()
        elif isinstance(template_source, str):
            # Local file path
            self.template_source = resource_path(template_source)
            if not os.path.exists(self.template_source):
                raise FileNotFoundError(f"Template not found: {self.template_source}")
            print(f"DEBUG: Using local test request template: {self.template_source}")
        else:
            # Already a BytesIO object or similar
            self.template_source = template_source
            print(f"DEBUG: Using provided test request template source (BytesIO)")

    def generate_excel(self, test_request_data, project_data, client_data, items):
        """
        Fill the Excel template with test request data
        """
        try:
            # Load the template from BytesIO or file path
            if isinstance(self.template_source, BytesIO):
                # Reset BytesIO position if needed
                self.template_source.seek(0)
                wb = load_workbook(self.template_source)
            else:
                # It's a file path
                wb = load_workbook(self.template_source)
            
            ws = wb.active
            
            # Fill in the header information
            # Based on your specifications:
            ws['C5'] = test_request_data.get('request_no', '')  # Request No
            ws['C6'] = project_data.get('lpo_no', '')  # LPO No
            ws['C7'] = test_request_data.get('project_name', '')  # Project Name
            ws['C9'] = client_data.get('address', '') if client_data else ''  # Address
            ws['C14'] = project_data.get('location', '')  # Location

            # Walk-in vs Non-Walk-in cell mappings
            is_walk_in = project_data.get('is_walk_in', False)
            if is_walk_in:
                # Walk-in LP
                ws['C8'] = project_data.get('walk_in_client', '')   # Walk-in client name
                ws['C10'] = project_data.get('client_name', '')     # Client name (project field)
            else:
                # Non-walk-in LP
                ws['C8'] = project_data.get('contractor', '')       # Contractor
                ws['C10'] = (
                    project_data.get('client_name', '')             # project.client_name first
                    or (client_data.get('name', '') if client_data else '')  # fallback to clients.name
                )

            # Common fields for both project types
            ws['C11'] = project_data.get('consultant', '')          # Consultant
            ws['C16'] = test_request_data.get('requested_by', '')   # Requested by
            ws['F13'] = project_data.get('plot_no', '')             # Plot No
            
            ws['F5'] = test_request_data.get('created_at', '')  # Date
            ws['F6'] = datetime.now().strftime("%H:%M")  # Current Time
            ws['F7'] = test_request_data.get('project_no', '')  # Project No
            ws['F8'] = test_request_data.get('created_at', '')  # Date (again if needed)
            ws['F9'] = datetime.now().strftime("%H:%M")  # Time (again if needed)
            
            # Fill in test items starting from row 24
            start_row = 24
            current_row = start_row
            
            for index, item in enumerate(items, 1):
                # Only fill up to row 43 (20 rows max)
                if current_row > 43:
                    break
                    
                # Fill data in the specified columns
                ws[f'A{current_row}'] = index  # SI No
                ws[f'C{current_row}'] = item.get('description', '')  # Test Description
                ws[f'D{current_row}'] = item.get('test_standard', '')  # Standard
                ws[f'G{current_row}'] = item.get('quantity', 1)  # No. of Tests
                
                current_row += 1
            
            # Create a temporary file
            with tempfile.NamedTemporaryFile(suffix='.xlsx', delete=False) as tmp:
                temp_file_path = tmp.name
                wb.save(temp_file_path)
            
            return temp_file_path
            
        except Exception as e:
            raise Exception(f"Error generating Excel: {str(e)}")


class ConcreteTestRequestExcelGenerator:
    """
    Excel generator for Concrete (General), Concrete Cube, In-Situ, Steel, Water, Aggregates templates.
    All share the same cell layout — only the template file differs.
    """
    def __init__(self, template_url: str):
        print(f"DEBUG: Downloading concrete-layout template from: {template_url}")
        self.template_source = download_test_request_template_from_supabase(template_url)

    def generate_excel(self, test_request_data, project_data, client_data, items):
        """
        Fill the concrete-layout Excel template with test request data.

        Common cells (both walk-in and non-walk-in):
          C5  → request_no
          C6  → lpo_no
          C11 → project_name
          C8  → client address
          C10 → consultant
          C44 → requested_by
          C13 → plot_no + ", " + location
          H7  → created_at + " " + HH:MM
          C12 → project_no

        Walk-in specifics:
          C7  → walk_in_client
          C9  → client_name (project field)

        Non-walk-in specifics:
          C7  → contractor
          C9  → client_name (project) or client_data name

        Item table starts at row 23:
          A{row} → serial index
          B{row} → description
          D{row} → test_standard
          G{row} → sample name (description reused as sample ref)
          I{row} → quantity
        """
        try:
            self.template_source.seek(0)
            wb = load_workbook(self.template_source)
            ws = wb.active

            # ── Common header cells ──────────────────────────────────────────
            ws['C5'] = test_request_data.get('request_no', '')
            ws['C6'] = project_data.get('lpo_no', '')
            ws['C11'] = test_request_data.get('project_name', '')
            ws['C8'] = client_data.get('address', '') if client_data else ''
            ws['C10'] = project_data.get('consultant', '')
            ws['C44'] = test_request_data.get('requested_by', '')

            plot_no = project_data.get('plot_no', '')
            location = project_data.get('location', '')
            ws['C13'] = f"{plot_no}, {location}".strip(', ') if (plot_no or location) else ''

            created_at = test_request_data.get('created_at', '')
            ws['H7'] = f"{created_at} {datetime.now().strftime('%H:%M')}".strip()
            ws['C12'] = test_request_data.get('project_no', '')

            # ── Walk-in / Non-walk-in ────────────────────────────────────────
            is_walk_in = project_data.get('is_walk_in', False)
            if is_walk_in:
                ws['C7'] = project_data.get('walk_in_client', '')
                ws['C9'] = project_data.get('client_name', '')
            else:
                ws['C7'] = project_data.get('contractor', '')
                ws['C9'] = (
                    project_data.get('client_name', '')
                    or (client_data.get('name', '') if client_data else '')
                )

            # ── Test items table (starts at row 23) ─────────────────────────
            start_row = 23
            for index, item in enumerate(items, 1):
                row = start_row + index - 1
                ws[f'A{row}'] = index
                ws[f'B{row}'] = item.get('description', '')
                ws[f'D{row}'] = item.get('test_standard', '')
                ws[f'I{row}'] = item.get('quantity', 1)

            with tempfile.NamedTemporaryFile(suffix='.xlsx', delete=False) as tmp:
                temp_file_path = tmp.name
                wb.save(temp_file_path)

            return temp_file_path

        except Exception as e:
            raise Exception(f"Error generating Concrete Excel: {str(e)}")


class SteelTestRequestExcelGenerator:
    """
    Excel generator for the Steel Test Request template.
    Layout differs from both the Soil and Concrete-family templates.
    """
    def __init__(self, template_url: str):
        print(f"DEBUG: Downloading steel-layout template from: {template_url}")
        self.template_source = download_test_request_template_from_supabase(template_url)

    def generate_excel(self, test_request_data, project_data, client_data, items):
        """
        Fill the Steel-layout Excel template with test request data.

        Header cells:
          C6  → request_no
          C7  → lpo_no
          C8  → project_name
          C10 → client address
          C13 → consultant
          C38 → requested_by
          C12 → plot_no + ", " + location
          F9  → created_at (date)
          F10 → current time (HH:MM)
          F8  → project_no
          C9  → walk_in_client (walk-in) / contractor (non-walk-in)
          C11 → client_name (walk-in) / client_name or clients.name (non-walk-in)

        Item table starts at row 20:
          A{row} → serial index
          C{row} → description
          D{row} → test_standard
          G{row} → quantity
        """
        try:
            self.template_source.seek(0)
            wb = load_workbook(self.template_source)
            ws = wb.active

            # ── Header cells ──────────────────────────────────────────────
            ws['C6'] = test_request_data.get('request_no', '')
            ws['C7'] = project_data.get('lpo_no', '')
            ws['C8'] = test_request_data.get('project_name', '')
            ws['C10'] = client_data.get('address', '') if client_data else ''
            ws['C13'] = project_data.get('consultant', '')
            ws['C38'] = test_request_data.get('requested_by', '')

            plot_no = project_data.get('plot_no', '')
            location = project_data.get('location', '')
            ws['C12'] = f"{plot_no}, {location}".strip(', ') if (plot_no or location) else ''

            ws['F9'] = test_request_data.get('created_at', '')
            ws['F10'] = datetime.now().strftime("%H:%M")
            ws['F8'] = test_request_data.get('project_no', '')

            # ── Walk-in / Non-walk-in ────────────────────────────────────────
            is_walk_in = project_data.get('is_walk_in', False)
            if is_walk_in:
                ws['C9'] = project_data.get('walk_in_client', '')
                ws['C11'] = project_data.get('client_name', '')
            else:
                ws['C9'] = project_data.get('contractor', '')
                ws['C11'] = (
                    project_data.get('client_name', '')
                    or (client_data.get('name', '') if client_data else '')
                )

            # ── Test items table (starts at row 20) ──────────────────────────
            start_row = 20
            for index, item in enumerate(items, 1):
                row = start_row + index - 1
                ws[f'A{row}'] = index
                ws[f'C{row}'] = item.get('description', '')
                ws[f'D{row}'] = item.get('test_standard', '')
                ws[f'G{row}'] = item.get('quantity', 1)

            with tempfile.NamedTemporaryFile(suffix='.xlsx', delete=False) as tmp:
                temp_file_path = tmp.name
                wb.save(temp_file_path)

            return temp_file_path

        except Exception as e:
            raise Exception(f"Error generating Steel Excel: {str(e)}")


class WaterTestRequestExcelGenerator:
    """
    Excel generator for the Water Test Request template.
    Layout is its own — do not reuse the Concrete-family generator for this.

    Header cells:
      C6  → request_no
      C7  → lpo_no
      C8  → project_name
      C10 → client address
      C12 → consultant
      C43 → requested_by
      C15 → plot_no + ", " + location
      H8  → project_no
      H9  → created_date
      H10 → created_time (HH:MM)
      C9  → walk_in_client (walk-in) / contractor (non-walk-in)
      C11 → client_name (walk-in) / client_name or clients.name (non-walk-in)

    Item table starts at row 20:
      A{row} → serial index
      C{row} → description
      E{row} → test_standard
      (No quantity column on this template.)
    """
    def __init__(self, template_url: str):
        print(f"DEBUG: Downloading water-layout template from: {template_url}")
        self.template_source = download_test_request_template_from_supabase(template_url)

    def generate_excel(self, test_request_data, project_data, client_data, items):
        try:
            self.template_source.seek(0)
            wb = load_workbook(self.template_source)
            ws = wb.active

            # ── Header cells ──────────────────────────────────────────────
            ws['C6'] = test_request_data.get('request_no', '')
            ws['C7'] = project_data.get('lpo_no', '')
            ws['C8'] = test_request_data.get('project_name', '')
            ws['C10'] = client_data.get('address', '') if client_data else ''
            ws['C12'] = project_data.get('consultant', '')
            ws['C43'] = test_request_data.get('requested_by', '')

            plot_no = project_data.get('plot_no', '')
            location = project_data.get('location', '')
            ws['C15'] = f"{plot_no}, {location}".strip(', ') if (plot_no or location) else ''

            ws['H8'] = test_request_data.get('project_no', '')
            ws['H9'] = test_request_data.get('created_at', '')
            ws['H10'] = datetime.now().strftime("%H:%M")

            # ── Walk-in / Non-walk-in ────────────────────────────────────────
            is_walk_in = project_data.get('is_walk_in', False)
            if is_walk_in:
                ws['C9'] = project_data.get('walk_in_client', '')
                ws['C11'] = project_data.get('client_name', '')
            else:
                ws['C9'] = project_data.get('contractor', '')
                ws['C11'] = (
                    project_data.get('client_name', '')
                    or (client_data.get('name', '') if client_data else '')
                )

            # ── Test items table (starts at row 20) ──────────────────────────
            start_row = 20
            for index, item in enumerate(items, 1):
                row = start_row + index - 1
                ws[f'A{row}'] = index
                ws[f'C{row}'] = item.get('description', '')
                ws[f'E{row}'] = item.get('test_standard', '')

            with tempfile.NamedTemporaryFile(suffix='.xlsx', delete=False) as tmp:
                temp_file_path = tmp.name
                wb.save(temp_file_path)

            return temp_file_path

        except Exception as e:
            raise Exception(f"Error generating Water Excel: {str(e)}")


def get_excel_generator(template_type: str):
    """
    Return the correct generator instance for the given template_type key.
    Falls back to soil (default) if the key is unknown.
    """
    config = TEMPLATE_TYPES.get(template_type, TEMPLATE_TYPES["soil"])
    url = config["url"]
    generator_kind = config["generator"]

    if generator_kind == "concrete":
        return ConcreteTestRequestExcelGenerator(template_url=url)
    elif generator_kind == "steel":
        return SteelTestRequestExcelGenerator(template_url=url)
    elif generator_kind == "water":
        return WaterTestRequestExcelGenerator(template_url=url)
    else:
        # soil (default)
        return TestRequestExcelGenerator(template_url=url)


# ---------------------------
# Pydantic Models
# ---------------------------
# ---------------------------
# REQUIRED ONE-TIME DB MIGRATION
# ---------------------------
# This fix stores the selected template on the test request itself so the
# correct one can be regenerated later from "View Test Requests". Run once:
#
#   ALTER TABLE test_requests
#     ADD COLUMN template_type VARCHAR(32) NOT NULL DEFAULT 'soil';
#
class TestRequestCreate(BaseModel):
    project_id: int
    requested_by: Optional[str] = None
    template_type: Optional[str] = "soil"
    # BackData: number the GQ as if it were created on this (past) day
    backdate: Optional[_dt.date] = None
    # GQ number typed/edited on screen (pencil next to the next-in-line number). Omit = auto number.
    request_no: Optional[str] = None

class TestRequestItemAdd(BaseModel):
    quotation_item_id: int   # Index (1,2,3)
    quantity: Optional[int] = None  # Make optional

class TestRequestMultiItem(BaseModel):
    items: List[TestRequestItemAdd]

class TestRequestStatusUpdate(BaseModel):
    status: str

class ItemQuantityUpdate(BaseModel):
    quantity: int

class ItemStandardUpdate(BaseModel):
    test_standard: str   # Fully combined string, e.g. "BS 812 - S 103.1 7.2/7.3"


# ---------------------------
# Helper - Generate Test Request No (NEW FORMAT)
# --------------------------- 
def generate_request_no(cur, backdate=None):
    """
    GQ-DDMMYY-NNN for the given day (today unless `backdate` is passed).

    The next number is (highest sequence already issued for that DDMMYY) + 1,
    read from request_no itself, so a back-dated GQ continues that day's own
    series (last GQ-101126-010 -> GQ-101126-011) no matter when it is created.
    The sequence is always zero-padded to 3 digits: 001..009, 010..099, 100..999.
    """
    day = backdate or datetime.utcnow().date()
    date_str = day.strftime("%d%m%y")  # DDMMYY
    prefix = f"GQ-{date_str}-"

    # Serialise per day so two users can't be handed the same number.
    cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", ("gq:" + date_str,))
    cur.execute("SELECT request_no FROM test_requests WHERE request_no LIKE %s", (prefix + "%",))
    highest = 0
    for (no,) in cur.fetchall():
        tail = (no or "")[len(prefix):]
        if tail.isdigit():
            highest = max(highest, int(tail))

    # A GQ deleted with "GQ only" leaves its samples (GS-DDMMYY-NNN/..) behind. Never hand that
    # number out again while those samples exist; once they are gone too, the series restarts.
    cur.execute(
        "SELECT DISTINCT split_part(COALESCE(physical_sample_no, sample_no), '/', 1) "
        "FROM samples WHERE COALESCE(physical_sample_no, sample_no) LIKE %s",
        (f"GS-{date_str}-%",),
    )
    for (gs,) in cur.fetchall():
        tail = (gs or "").rsplit("-", 1)[-1]
        if tail.isdigit():
            highest = max(highest, int(tail))

    return f"{prefix}{highest + 1:03d}"


# ---------------------------
# Next-in-line GQ number (read-only preview; nothing is reserved)
# ---------------------------
@router.get("/next-number")
def preview_next_request_no(backdate: Optional[_dt.date] = None):
    conn = get_connection()
    cur = conn.cursor()
    try:
        return {"request_no": generate_request_no(cur, backdate)}
    except Exception as e:
        raise HTTPException(500, str(e))
    finally:
        conn.rollback()   # releases the advisory lock taken by generate_request_no
        cur.close()
        conn.close()


# A GQ number typed by hand must keep the GQ-DDMMYY-NNN shape (samples/GRs are derived from it)
import re as _re_gq
_GQ_NO_RE = _re_gq.compile(r"^GQ-(\d{6})-(\d{1,4})$")


def resolve_request_no(cur, typed, backdate=None):
    """Hand-typed GQ number (validated, must be free) or the next auto number."""
    typed = (typed or "").strip().upper()
    if not typed:
        return generate_request_no(cur, backdate)
    if not _GQ_NO_RE.match(typed):
        raise HTTPException(400, "GQ number must look like GQ-DDMMYY-NNN (e.g. GQ-161126-005)")
    # Typed 5 / 05 / 005 all mean the same GQ: always store the 3-digit form.
    m = _GQ_NO_RE.match(typed)
    typed = f"GQ-{m.group(1)}-{int(m.group(2)):03d}"
    cur.execute("SELECT 1 FROM test_requests WHERE request_no = %s", (typed,))
    if cur.fetchone():
        raise HTTPException(409, f"{typed} already exists. Choose a different GQ number.")
    return typed


# ---------------------------
# One-time clean-up: old GQ numbers GQ-DDMMYY-01 -> GQ-DDMMYY-001
# ---------------------------
def migrate_gq_numbers():
    """
    Pads the sequence of every existing GQ number to 3 digits (01 -> 001, 0100 -> 100).
    Safe to run any number of times: GQs already in the 3-digit form are left alone, and a GQ whose
    padded number is already taken by another GQ is skipped (and reported) instead of overwritten.
    Everything else finds a GQ by its number, so nothing else needs updating.
    """
    conn = get_connection()
    cur = conn.cursor()
    try:
        cur.execute("SELECT pg_advisory_xact_lock(hashtext('gq-number-migration'))")
        cur.execute(
            "SELECT test_request_id, request_no FROM test_requests "
            "WHERE request_no ~ %s ORDER BY test_request_id",
            (r"^GQ-[0-9]{6}-[0-9]+$",),
        )
        rows = cur.fetchall()
        taken = {no for _, no in rows}
        changed, skipped = [], []
        for tr_id, no in rows:
            _, day, seq = no.split("-")
            new_no = f"GQ-{day}-{int(seq):03d}"
            if new_no == no:
                continue
            if new_no in taken:
                skipped.append(no)
                continue
            cur.execute("UPDATE test_requests SET request_no = %s WHERE test_request_id = %s", (new_no, tr_id))
            taken.discard(no)
            taken.add(new_no)
            changed.append({"from": no, "to": new_no})
        conn.commit()
        return {"updated": len(changed), "changed": changed, "skipped_because_number_taken": skipped}
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()
        conn.close()


@router.post("/migrate-gq-numbers")
def migrate_gq_numbers_endpoint():
    """Manual trigger for the clean-up above (it also runs once automatically when the app starts)."""
    try:
        return migrate_gq_numbers()
    except Exception as e:
        raise HTTPException(500, str(e))


try:   # runs at start-up so existing GQs are fixed without any manual step
    _gq_migration = migrate_gq_numbers()
    if _gq_migration["updated"] or _gq_migration["skipped_because_number_taken"]:
        print(f"[GQ numbers] updated {_gq_migration['updated']}, "
              f"skipped (clash) {_gq_migration['skipped_because_number_taken']}")
except Exception as _e:
    print(f"[GQ numbers] start-up clean-up skipped: {_e}")


# ---------------------------
# Search Test Requests (fast, capped - used by the header search bar)
# NOTE: must stay ABOVE the "/{test_request_id}" routes.
# ---------------------------
@router.get("/search")
def search_test_requests(q: str = "", limit: int = 8):
    q = (q or "").strip()
    if not q:
        return []
    limit = max(1, min(limit, 25))
    # escape LIKE wildcards typed by the user
    pattern = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"

    conn = get_connection()
    cur = conn.cursor()
    try:
        cur.execute("""
            SELECT tr.test_request_id, tr.request_no, tr.status, p.project_name
            FROM test_requests tr
            JOIN projects p ON tr.project_id = p.project_id
            WHERE tr.request_no ILIKE %s
               OR tr.test_request_id::text = %s
            ORDER BY tr.created_at::date DESC, tr.test_request_id DESC
            LIMIT %s
        """, (pattern, q, limit))
        return [
            {"test_request_id": r[0], "request_no": r[1], "status": r[2], "project_name": r[3]}
            for r in cur.fetchall()
        ]
    except Exception as e:
        raise HTTPException(500, str(e))
    finally:
        cur.close()
        conn.close()


# ---------------------------
# Get All Test Requests
# ---------------------------
@router.get("/")
def get_all_test_requests():
    conn = get_connection()
    cur = conn.cursor()

    try:
        cur.execute("""
            SELECT 
                tr.test_request_id,
                tr.request_no,
                tr.status,
                tr.requested_by,
                tr.created_at,
                p.project_id,
                p.project_no,
                p.project_name,
                tr.template_type,
                p.plot_no,
                CASE WHEN COALESCE(p.is_walk_in, FALSE) THEN COALESCE(NULLIF(TRIM(p.walk_in_client), ''), NULLIF(TRIM(p.contractor), '')) ELSE NULLIF(TRIM(p.contractor), '') END AS contractor
            FROM test_requests tr
            JOIN projects p ON tr.project_id = p.project_id
            ORDER BY tr.created_at::date DESC, tr.test_request_id DESC
        """)

        test_requests = [
            {
                "test_request_id": row[0],
                "request_no": row[1],
                "status": row[2],
                "requested_by": row[3],
                "created_at": row[4],
                "project_id": row[5],
                "project_no": row[6],
                "project_name": row[7],
                "template_type": row[8] or "soil",
                # [Project No. - Plot No.]  (1 LP = 1 plot)
                "plot_ref": f"{row[6]}-{row[9]}" if row[9] else row[6],
                "contractor": row[10] or "",   # walk-in: walk_in_client (the Contractor on the walk-in screen)
            }
            for row in cur.fetchall()
        ]

        return test_requests

    except Exception as e:
        raise HTTPException(500, str(e))
    finally:
        cur.close()
        conn.close()


# ---------------------------
# Create Test Request - UPDATED WITH DEFAULT STATUS
# ---------------------------
@router.post("/")
def create_test_request(payload: TestRequestCreate):
    conn = get_connection()
    cur = conn.cursor()

    try:
        cur.execute(
            "SELECT project_id, lpo_verified FROM projects WHERE project_id = %s",
            (payload.project_id,)
        )
        project_row = cur.fetchone()
        if project_row is None:
            raise HTTPException(404, "Project not found")

        if not project_row[1]:
            raise HTTPException(
                400,
                "The LPO and quotation must be reviewed and verified for accuracy "
                "before Test Requests can be created for this project."
            )

        backdate = payload.backdate
        if backdate and backdate > (datetime.utcnow() + _dt.timedelta(hours=4)).date():
            raise HTTPException(400, "BackData date cannot be in the future")

        request_no = resolve_request_no(cur, payload.request_no, backdate)

        # Fall back to "soil" if an unrecognized/empty template_type slips through
        template_type = payload.template_type or "soil"
        if template_type not in TEMPLATE_TYPES:
            template_type = "soil"

        if backdate:
            # created_at carries the back-dated day (with the real time of day) so the
            # GQ sorts, prints and reports under the day it belongs to.
            created_at = _dt.datetime.combine(backdate, (datetime.utcnow() + _dt.timedelta(hours=4)).time())
            cur.execute("""
                INSERT INTO test_requests (project_id, request_no, requested_by, status, template_type, created_at)
                VALUES (%s, %s, %s, 'PENDING_SAMPLES', %s, %s)
                RETURNING test_request_id
            """, (payload.project_id, request_no, payload.requested_by, template_type, created_at))
        else:
            cur.execute("""
                INSERT INTO test_requests (project_id, request_no, requested_by, status, template_type)
                VALUES (%s, %s, %s, 'PENDING_SAMPLES', %s)
                RETURNING test_request_id
            """, (payload.project_id, request_no, payload.requested_by, template_type))

        req_id = cur.fetchone()[0]
        conn.commit()

        return {
            "message": "Test request created",
            "test_request_id": req_id,
            "request_no": request_no,
            "template_type": template_type,
            "backdate": backdate.isoformat() if backdate else None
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


# ---------------------------
# Update Test Request Status
# ---------------------------
@router.post("/{test_request_id}/status")
def update_test_request_status(test_request_id: int, payload: TestRequestStatusUpdate):
    conn = get_connection()
    cur = conn.cursor()

    try:
        # UPDATE THIS LINE: Add all statuses from frontend
        valid_statuses = [
            'PENDING_SAMPLES', 
            'SAMPLES_RECEIVED', 
            'TESTING_IN_PROGRESS',  
            'COMPLETED',           
            'CANCELLED', 
            'APPROVED'
        ]
        if payload.status not in valid_statuses:
            raise HTTPException(400, f"Invalid status. Must be one of: {valid_statuses}")

        cur.execute("SELECT test_request_id FROM test_requests WHERE test_request_id = %s", (test_request_id,))
        if cur.fetchone() is None:
            raise HTTPException(404, "Test request not found")

        cur.execute("""
            UPDATE test_requests 
            SET status = %s, updated_at = NOW()
            WHERE test_request_id = %s
        """, (payload.status, test_request_id))

        conn.commit()

        return {
            "message": f"Test request status updated to {payload.status}",
            "test_request_id": test_request_id,
            "new_status": payload.status
        }

    except Exception as e:
        conn.rollback()
        raise HTTPException(500, str(e))
    finally:
        cur.close()
        conn.close()


# ================================================================
# ADD ITEM (WITH INDEX → ACTUAL ITEM ID MAPPING) - FIXED VERSION
# ================================================================
@router.post("/{test_request_id}/items")
def add_test_item(test_request_id: int, payload: TestRequestItemAdd):
    conn = get_connection()
    cur = conn.cursor()

    try:
        # 1️⃣ Get project for this test request
        cur.execute("SELECT project_id FROM test_requests WHERE test_request_id = %s", (test_request_id,))
        row = cur.fetchone()

        if row is None:
            raise HTTPException(404, "Test request not found")

        project_id = row[0]

        # 2️⃣ Get quotation for that project
        cur.execute("SELECT quotation_id FROM projects WHERE project_id = %s", (project_id,))
        row = cur.fetchone()

        if row is None:
            raise HTTPException(404, "Project not found")

        quotation_id = row[0]

        # 3️⃣ Fetch all items for this quotation WITH THEIR QUANTITIES
        cur.execute("""
            SELECT item_id, quantity
            FROM quotation_items
            WHERE quotation_id = %s
            ORDER BY item_id
        """, (quotation_id,))

        items = cur.fetchall()  # Now each item is (item_id, quantity)

        if not items:
            raise HTTPException(404, "No quotation items found!")

        # 4️⃣ User enters INDEX — convert to REAL item_id and get quotation quantity
        user_index = payload.quotation_item_id

        if user_index < 1 or user_index > len(items):
            raise HTTPException(404, f"Invalid test index: {user_index}. Must be between 1 and {len(items)}")

        actual_item_id = items[user_index - 1][0]
        quotation_quantity = items[user_index - 1][1] or 1  # Default to 1 if null

        # 5️⃣ Use user-provided quantity OR quotation quantity
        quantity_to_use = payload.quantity if payload.quantity is not None else quotation_quantity

        # 6️⃣ Insert with the proper quantity
        cur.execute("""
            INSERT INTO test_request_items (test_request_id, quotation_item_id, quantity)
            VALUES (%s, %s, %s)
            RETURNING tri_id
        """, (test_request_id, actual_item_id, quantity_to_use))

        tri_id = cur.fetchone()[0]
        conn.commit()

        return {
            "message": "Item added",
            "tri_id": tri_id,
            "actual_item_id": actual_item_id,
            "quantity_used": quantity_to_use,
            "source": "user_input" if payload.quantity is not None else "quotation"
        }

    except Exception as e:
        conn.rollback()
        raise HTTPException(500, f"Error adding item: {str(e)}")
    finally:
        cur.close()
        conn.close()


# ================================================================
# ADD MULTIPLE ITEMS (ALSO INDEX-BASED) - FIXED VERSION
# ================================================================
@router.post("/{test_request_id}/items/bulk")
def add_multiple_items(test_request_id: int, payload: TestRequestMultiItem):
    conn = get_connection()
    cur = conn.cursor()

    try:
        # 1️⃣ Get project
        cur.execute("SELECT project_id FROM test_requests WHERE test_request_id = %s", (test_request_id,))
        row = cur.fetchone()

        if row is None:
            raise HTTPException(404, "Test request not found")

        project_id = row[0]

        # 2️⃣ Get quotation
        cur.execute("SELECT quotation_id FROM projects WHERE project_id = %s", (project_id,))
        row = cur.fetchone()

        if row is None:
            raise HTTPException(404, "Project not found")

        quotation_id = row[0]

        # 3️⃣ Get list of available item_ids WITH THEIR QUANTITIES
        cur.execute("""
            SELECT item_id, quantity
            FROM quotation_items
            WHERE quotation_id = %s
            ORDER BY item_id
        """, (quotation_id,))

        items = cur.fetchall()  # Now contains (item_id, quantity)

        if not items:
            raise HTTPException(404, "No quotation items found")

        added_items = []
        quantity_details = []

        # 4️⃣ Process each item in bulk input
        for entry in payload.items:
            if entry.quotation_item_id < 1 or entry.quotation_item_id > len(items):
                raise HTTPException(404, f"Invalid test index: {entry.quotation_item_id}")

            actual_item_id = items[entry.quotation_item_id - 1][0]
            quotation_quantity = items[entry.quotation_item_id - 1][1] or 1
            
            # Use user quantity or quotation quantity
            quantity_to_use = entry.quantity if entry.quantity is not None else quotation_quantity

            cur.execute("""
                INSERT INTO test_request_items (test_request_id, quotation_item_id, quantity)
                VALUES (%s, %s, %s)
                RETURNING tri_id
            """, (test_request_id, actual_item_id, quantity_to_use))

            tri_id = cur.fetchone()[0]
            added_items.append(tri_id)
            
            quantity_details.append({
                "tri_id": tri_id,
                "item_id": actual_item_id,
                "quantity_used": quantity_to_use,
                "source": "user_input" if entry.quantity is not None else "quotation"
            })

        conn.commit()

        return {
            "message": "Items added",
            "added_item_ids": added_items,
            "quantity_details": quantity_details
        }

    except Exception as e:
        conn.rollback()
        raise HTTPException(500, f"Error adding items: {str(e)}")
    finally:
        cur.close()
        conn.close()


# ================================================================
# COPY ALL ITEMS FROM QUOTATION WITH QUANTITIES
# ================================================================
@router.post("/{test_request_id}/items/copy-all")
def copy_all_items_from_quotation(test_request_id: int):
    """Copy all items from the project's quotation with their original quantities"""
    conn = get_connection()
    cur = conn.cursor()

    try:
        # 1️⃣ Get project
        cur.execute("SELECT project_id FROM test_requests WHERE test_request_id = %s", (test_request_id,))
        row = cur.fetchone()

        if row is None:
            raise HTTPException(404, "Test request not found")

        project_id = row[0]

        # 2️⃣ Get quotation
        cur.execute("SELECT quotation_id FROM projects WHERE project_id = %s", (project_id,))
        row = cur.fetchone()

        if row is None:
            raise HTTPException(404, "Project not found")

        quotation_id = row[0]

        # 3️⃣ Get all items from quotation with quantities
        cur.execute("""
            SELECT item_id, description, quantity, unit_rate
            FROM quotation_items
            WHERE quotation_id = %s
            ORDER BY item_id
        """, (quotation_id,))

        quotation_items = cur.fetchall()

        if not quotation_items:
            raise HTTPException(404, "No items in quotation to copy")

        # 4️⃣ Check if test request already has items
        cur.execute("SELECT COUNT(*) FROM test_request_items WHERE test_request_id = %s", (test_request_id,))
        existing_count = cur.fetchone()[0]
        
        if existing_count > 0:
            raise HTTPException(400, "Test request already has items. Please use add items individually.")

        # 5️⃣ Insert all items with their original quantities
        added_items = []
        for item in quotation_items:
            item_id, description, quantity, unit_rate = item
            
            cur.execute("""
                INSERT INTO test_request_items (test_request_id, quotation_item_id, quantity)
                VALUES (%s, %s, %s)
                RETURNING tri_id
            """, (test_request_id, item_id, quantity or 1))

            tri_id = cur.fetchone()[0]
            added_items.append({
                "tri_id": tri_id,
                "item_id": item_id,
                "description": description,
                "quantity": quantity or 1,
                "unit_rate": float(unit_rate) if unit_rate else 0.0
            })

        conn.commit()

        return {
            "message": f"Copied {len(added_items)} items from quotation with original quantities",
            "test_request_id": test_request_id,
            "items_copied": added_items,
            "total_items": len(added_items)
        }

    except Exception as e:
        conn.rollback()
        raise HTTPException(500, f"Error copying items: {str(e)}")
    finally:
        cur.close()
        conn.close()


# ---------------------------
# Get Test Request Details
# ---------------------------
@router.get("/{test_request_id}")
def get_test_request(test_request_id: int):
    conn = get_connection()
    cur = conn.cursor()

    try:
        cur.execute("""
            SELECT tr.test_request_id, tr.request_no, tr.status, tr.project_id,
                   tr.requested_by, tr.created_at,
                   p.project_no, p.project_name, tr.template_type,
                   CASE WHEN COALESCE(p.is_walk_in, FALSE) THEN COALESCE(NULLIF(TRIM(p.walk_in_client), ''), NULLIF(TRIM(p.contractor), '')) ELSE NULLIF(TRIM(p.contractor), '') END AS contractor
            FROM test_requests tr
            JOIN projects p ON tr.project_id = p.project_id
            WHERE tr.test_request_id = %s
        """, (test_request_id,))

        header = cur.fetchone()
        if not header:
            raise HTTPException(404, "Test request not found")

        # Items
        cur.execute("""
            SELECT tri.tri_id, tri.quantity,
                   qi.description, qi.test_standard, qi.unit_rate, qi.item_id
            FROM test_request_items tri
            JOIN quotation_items qi ON tri.quotation_item_id = qi.item_id
            WHERE tri.test_request_id = %s
            ORDER BY tri.tri_id
        """, (test_request_id,))

        items = []
        for r in cur.fetchall():
            unit_rate = float(r[4]) if r[4] is not None else 0.0
            quantity = r[1] if r[1] is not None else 0
            
            items.append({
                "tri_id": r[0],
                "quantity": quantity,
                "description": r[2],
                "test_standard": r[3],
                "unit_rate": unit_rate,
                "amount": unit_rate * quantity,
                "item_id": r[5]  # Include actual item_id for reference
            })

        # Samples (GS) and GRs created from this GQ, for the View modal.
        # One GS row per physical sample label (e.g. GS-101126-001/1-3); the tests that
        # share that label are listed on the row. GR status is derived: no reports row =>
        # GENERATED, else the report's own status (same rule as gr_workflow._gr_status_sql).
        cur.execute("""
            SELECT s.physical_sample_no, s.assigned_test_name, g.gr_no
            FROM samples s
            LEFT JOIN gr_reports g ON g.gr_id = s.gr_id
            WHERE s.request_id = %s
            ORDER BY s.range_start NULLS LAST, s.sample_id
        """, (test_request_id,))
        gs_map, gr_gs, gr_tests = {}, {}, {}
        for label, test_name, gr_no in cur.fetchall():
            gs = gs_map.setdefault(label, {"gs_no": label, "tests": [], "gr_no": None})
            if test_name and test_name not in gs["tests"]:
                gs["tests"].append(test_name)
            if gr_no:
                gs["gr_no"] = gr_no
                gr_gs.setdefault(gr_no, [])
                if label not in gr_gs[gr_no]:
                    gr_gs[gr_no].append(label)
                gr_tests.setdefault(gr_no, [])
                if test_name and test_name not in gr_tests[gr_no]:
                    gr_tests[gr_no].append(test_name)

        cur.execute("""
            SELECT g.gr_no,
                   COALESCE(
                       (SELECT r.status FROM reports r WHERE r.report_no = g.gr_no
                        ORDER BY r.linked_to_report_id NULLS FIRST, r.report_id LIMIT 1),
                       'GENERATED')
            FROM gr_reports g
            WHERE g.test_request_id = %s
            ORDER BY g.gr_date, g.gr_seq
        """, (test_request_id,))
        grs = [{
            "gr_no": r[0],
            "status": r[1],
            "gs_nos": gr_gs.get(r[0], []),
            "tests": gr_tests.get(r[0], []),
        } for r in cur.fetchall()]

        return {
            "test_request_id": header[0],
            "request_no": header[1],
            "status": header[2],
            "project_id": header[3],
            "requested_by": header[4],
            "created_at": header[5],
            "project_no": header[6],
            "project_name": header[7],
            "template_type": header[8] or "soil",
            "contractor": header[9] or "",
            "items": items,
            "samples": list(gs_map.values()),
            "grs": grs,
        }

    except Exception as e:
        raise HTTPException(500, str(e))
    finally:
        cur.close()
        conn.close()


# ---------------------------
# Delete a GQ  (mode = "all" | "gq_only")
# ---------------------------
def _gq_delete_scan(cur, test_request_id: int) -> dict:
    """Everything hanging off a GQ, plus the reasons a delete must be refused."""
    cur.execute("SELECT request_no, project_id FROM test_requests WHERE test_request_id = %s", (test_request_id,))
    row = cur.fetchone()
    if not row:
        raise HTTPException(404, "Test request not found")
    request_no = row[0]
    project_id = row[1]
    cur.execute("SELECT COALESCE(is_walk_in, FALSE), quotation_id FROM projects WHERE project_id = %s", (project_id,))
    prow = cur.fetchone()
    is_walk_in = bool(prow[0]) if prow else False
    quotation_id = prow[1] if prow else None

    cur.execute("SELECT sample_id FROM samples WHERE request_id = %s", (test_request_id,))
    sample_ids = [r[0] for r in cur.fetchall()]
    cur.execute("SELECT gr_id, gr_no FROM gr_reports WHERE test_request_id = %s", (test_request_id,))
    grs = cur.fetchall()
    gr_nos = [g[1] for g in grs]

    cur.execute(
        """
        SELECT r.report_id, r.report_no, r.stored_filename, COALESCE(r.is_locked, FALSE), r.status
        FROM reports r
        WHERE r.sample_id = ANY(%s) OR r.report_no = ANY(%s)
           OR r.worksheet_id IN (SELECT worksheet_id FROM worksheets WHERE sample_id = ANY(%s))
        """,
        (sample_ids, gr_nos, sample_ids),
    )
    reports = cur.fetchall()
    report_nos = list({r[1] for r in reports})

    cur.execute(
        "SELECT COUNT(*) FROM invoice_items WHERE test_request_id = %s OR sample_id = ANY(%s)",
        (test_request_id, sample_ids),
    )
    invoiced_lines = int(cur.fetchone()[0])

    linked_reports = 0
    if report_nos:
        for tbl in ("invoice_reports", "invoice_report_links", "performa_invoice_reports",
                    "tax_invoice_reports", "delivery_note_reports"):
            cur.execute(f"SELECT COUNT(*) FROM {tbl} WHERE report_no = ANY(%s)", (report_nos,))
            linked_reports += int(cur.fetchone()[0])

    locked = sum(1 for r in reports if r[3])

    blocked_gq = blocked_all = None
    if invoiced_lines:
        blocked_gq = blocked_all = (
            f"{request_no} is already on an invoice ({invoiced_lines} line(s)). "
            "Remove it from the invoice first."
        )
    elif linked_reports:
        blocked_all = (
            f"{linked_reports} report link(s) to invoices / delivery notes exist for this GQ's reports, "
            "so its reports cannot be deleted."
        )
    if not blocked_all and locked:
        blocked_all = f"{locked} report(s) are approved and locked, so they cannot be deleted."

    # A walk-in GQ's tests are taken off the LP when the GQ is deleted. That cannot be done once those
    # tests are on a Payment Advice or an invoice, because those documents still point at them.
    if is_walk_in:
        cur.execute(
            """
            SELECT COUNT(*) FROM test_request_items tri
            WHERE tri.test_request_id = %s
              AND ( EXISTS (SELECT 1 FROM walk_in_items w
                            WHERE w.quotation_item_id = tri.quotation_item_id
                              AND (COALESCE(w.invoiced, FALSE) OR COALESCE(w.pa_generated, FALSE)))
                 OR EXISTS (SELECT 1 FROM invoice_items ii WHERE ii.quotation_item_id = tri.quotation_item_id) )
            """,
            (test_request_id,),
        )
        billed = int(cur.fetchone()[0])
        if billed:
            msg = (f"{request_no} has {billed} test line(s) that are already on a Payment Advice / invoice. "
                   "Remove them from it first.")
            blocked_gq = blocked_gq or msg
            blocked_all = blocked_all or msg

    return {
        "request_no": request_no, "sample_ids": sample_ids, "gr_ids": [g[0] for g in grs], "gr_nos": gr_nos,
        "reports": reports, "blocked_gq": blocked_gq, "blocked_all": blocked_all,
        "is_walk_in": is_walk_in, "project_id": project_id, "quotation_id": quotation_id,
    }


@router.get("/{test_request_id}/delete-preview")
def delete_preview(test_request_id: int):
    conn = get_connection()
    cur = conn.cursor()
    try:
        sc = _gq_delete_scan(cur, test_request_id)
        cur.execute("SELECT COALESCE(SUM(COALESCE(quantity, 1)), 0) FROM test_request_items WHERE test_request_id = %s",
                    (test_request_id,))
        return {
            "request_no": sc["request_no"],
            "is_walk_in": sc["is_walk_in"],
            "tests": int(cur.fetchone()[0]),
            "samples": len(sc["sample_ids"]),
            "grs": len(sc["gr_nos"]),
            "reports": len({r[1] for r in sc["reports"]}),
            "blocked_gq": sc["blocked_gq"],
            "blocked_all": sc["blocked_all"],
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, str(e))
    finally:
        conn.rollback()
        cur.close()
        conn.close()


def _remove_gq_tests_from_lp(cur, project_id: int, quotation_id: int, held: list) -> int:
    """
    A walk-in GQ's tests belong to that GQ: when it is deleted they come off the LP as well, instead of
    going back to "not on a GQ yet". `held` = [(quotation_item_id, quantity this GQ held)].
    A line another GQ still uses is only reduced; a line nobody else uses is deleted. Must run after this
    GQ's own test_request_items rows are gone. Returns how many tests were removed.
    """
    from gr_workflow import sync_instances, recalc_quotation_totals

    removed = 0
    gone, shrunk = [], []
    for qi_id, qty in held:
        cur.execute("SELECT quantity FROM quotation_items WHERE item_id = %s AND quotation_id = %s FOR UPDATE",
                    (qi_id, quotation_id))
        row = cur.fetchone()
        if not row:
            continue
        old_qty = max(int(row[0] or 1), 1)
        cur.execute("SELECT COALESCE(SUM(COALESCE(quantity, 1)), 0) FROM test_request_items WHERE quotation_item_id = %s",
                    (qi_id,))
        used_elsewhere = int(cur.fetchone()[0])            # what other GQs still hold of this line
        new_qty = max(old_qty - qty, used_elsewhere)
        removed += old_qty - new_qty
        if new_qty <= 0:
            gone.append(qi_id)
        elif new_qty != old_qty:
            cur.execute("UPDATE quotation_items SET quantity = %s WHERE item_id = %s", (new_qty, qi_id))
            cur.execute("UPDATE walk_in_items SET quantity = %s WHERE quotation_item_id = %s AND project_id = %s",
                        (new_qty, qi_id, project_id))
            shrunk.append(qi_id)

    if gone:
        # kept (detached) samples must not block the delete
        cur.execute("SELECT 1 FROM samples WHERE assigned_quotation_item_id = ANY(%s) LIMIT 1", (gone,))
        if cur.fetchone():
            cur.execute("ALTER TABLE samples ALTER COLUMN assigned_quotation_item_id DROP NOT NULL")   # idempotent
            cur.execute("UPDATE samples SET assigned_quotation_item_id = NULL WHERE assigned_quotation_item_id = ANY(%s)",
                        (gone,))
        cur.execute("DELETE FROM test_instances WHERE quotation_item_id = ANY(%s)", (gone,))
        cur.execute("DELETE FROM walk_in_items WHERE quotation_item_id = ANY(%s) AND project_id = %s", (gone, project_id))
        cur.execute("DELETE FROM quotation_items WHERE item_id = ANY(%s) AND quotation_id = %s", (gone, quotation_id))

    if shrunk:
        # slots are numbered 1..quantity; close the gaps the removed slots left (two steps because of the unique key)
        cur.execute("UPDATE test_instances SET instance_no = instance_no + 1000000 WHERE quotation_item_id = ANY(%s)",
                    (shrunk,))
        cur.execute(
            """
            UPDATE test_instances t SET instance_no = r.rn
            FROM (SELECT instance_id,
                         ROW_NUMBER() OVER (PARTITION BY quotation_item_id ORDER BY instance_no) AS rn
                  FROM test_instances WHERE quotation_item_id = ANY(%s)) r
            WHERE t.instance_id = r.instance_id
            """,
            (shrunk,),
        )

    recalc_quotation_totals(cur, quotation_id)
    sync_instances(cur, quotation_id)
    return removed


@router.delete("/{test_request_id}")
def delete_test_request(test_request_id: int, mode: str = "gq_only", deleted_by: Optional[int] = None):
    """
    mode=all      -> delete the GQ and every GS (samples), GR, worksheet, result and uploaded report under it.
    mode=gq_only  -> delete just the GQ. Its samples / GRs / reports are kept (detached from the GQ).
    Walk-in LPs: the GQ's tests are removed from the LP too (they never come back as "not on a GQ yet").
    Other LPs: the tests are freed and stay on the LP, because they are part of the quotation / LPO.
    GQ numbering for that day continues from the highest number that still exists
    (delete GQ-..-001 and -002 and the next one is -001 again).
    """
    if mode not in ("all", "gq_only"):
        raise HTTPException(400, "mode must be 'all' or 'gq_only'")

    conn = get_connection()
    cur = conn.cursor()
    files_to_remove = []
    try:
        # serialise with sample/GR creation on this GQ
        cur.execute("SELECT pg_advisory_xact_lock(%s)", (test_request_id,))
        sc = _gq_delete_scan(cur, test_request_id)
        request_no = sc["request_no"]
        blocked = sc["blocked_all"] if mode == "all" else sc["blocked_gq"]
        if blocked:
            raise HTTPException(409, blocked)

        sample_ids, gr_nos = sc["sample_ids"], sc["gr_nos"]

        if mode == "all":
            report_ids = [r[0] for r in sc["reports"]]
            if report_ids:
                cur.execute("DELETE FROM report_revisions WHERE report_id = ANY(%s)", (report_ids,))
                cur.execute("DELETE FROM reports WHERE report_id = ANY(%s)", (report_ids,))
                # storage files nobody else points at any more
                names = list({r[2] for r in sc["reports"] if r[2]})
                if names:
                    cur.execute("SELECT DISTINCT stored_filename FROM reports WHERE stored_filename = ANY(%s)", (names,))
                    still_used = {r[0] for r in cur.fetchall()}
                    files_to_remove = [n for n in names if n not in still_used]
            if sample_ids:
                cur.execute("SELECT worksheet_id FROM worksheets WHERE sample_id = ANY(%s)", (sample_ids,))
                ws_ids = [r[0] for r in cur.fetchall()]
                if ws_ids:
                    cur.execute("DELETE FROM test_results WHERE worksheet_id = ANY(%s)", (ws_ids,))
                    cur.execute("DELETE FROM worksheet_uploads WHERE worksheet_id = ANY(%s)", (ws_ids,))
                    cur.execute("DELETE FROM worksheets WHERE worksheet_id = ANY(%s)", (ws_ids,))
                cur.execute("DELETE FROM samples WHERE sample_id = ANY(%s)", (sample_ids,))
            cur.execute("DELETE FROM gr_reports WHERE test_request_id = %s", (test_request_id,))
        else:
            # Keep samples + GRs, just cut them loose from the GQ being deleted.
            if sample_ids or sc["gr_ids"]:
                for tbl, col in (("samples", "request_id"), ("samples", "assigned_tri_id"),
                                 ("samples", "test_instance_id"), ("gr_reports", "test_request_id")):
                    cur.execute(f"ALTER TABLE {tbl} ALTER COLUMN {col} DROP NOT NULL")   # idempotent
                cur.execute(
                    "UPDATE samples SET request_id = NULL, assigned_tri_id = NULL, test_instance_id = NULL "
                    "WHERE request_id = %s", (test_request_id,))
                cur.execute("UPDATE gr_reports SET test_request_id = NULL WHERE test_request_id = %s", (test_request_id,))

        # ---- common: remove the GQ itself and deal with the LP's tests it held ----
        cur.execute("DELETE FROM gq_sample_batches WHERE test_request_id = %s", (test_request_id,))
        held = []
        if sc["is_walk_in"]:
            cur.execute(
                "SELECT quotation_item_id, SUM(COALESCE(quantity, 1)) FROM test_request_items "
                "WHERE test_request_id = %s AND quotation_item_id IS NOT NULL GROUP BY quotation_item_id",
                (test_request_id,))
            held = [(r[0], int(r[1])) for r in cur.fetchall()]
            cur.execute("DELETE FROM test_instances WHERE test_request_id = %s", (test_request_id,))   # slots go with the GQ
        else:
            cur.execute(
                "UPDATE test_instances SET test_request_id = NULL, tri_id = NULL, allocated_at = NULL "
                "WHERE test_request_id = %s", (test_request_id,))
        cur.execute("DELETE FROM test_request_items WHERE test_request_id = %s", (test_request_id,))
        cur.execute("DELETE FROM test_requests WHERE test_request_id = %s", (test_request_id,))
        tests_removed = 0
        if sc["is_walk_in"] and held and sc["quotation_id"]:
            tests_removed = _remove_gq_tests_from_lp(cur, sc["project_id"], sc["quotation_id"], held)

        try:
            cur.execute("SAVEPOINT audit_sp")
            cur.execute(
                "INSERT INTO audit_logs (entity_type, entity_id, action, old_data, new_data, performed_by, performed_at) "
                "VALUES ('test_request', %s, %s, %s::jsonb, NULL, %s, NOW())",
                (test_request_id, "DELETE_GQ_ALL" if mode == "all" else "DELETE_GQ_ONLY",
                 json.dumps({"request_no": request_no, "samples": len(sample_ids), "grs": gr_nos}), deleted_by),
            )
        except Exception:
            cur.execute("ROLLBACK TO SAVEPOINT audit_sp")   # auditing must never block the delete

        conn.commit()
    except HTTPException:
        conn.rollback()
        raise
    except Exception as e:
        conn.rollback()
        raise HTTPException(500, f"Could not delete {test_request_id}: {e}")
    finally:
        cur.close()
        conn.close()

    # storage clean-up is best effort and only after the DB change is safely committed
    if files_to_remove:
        try:
            from reports import supabase
            supabase.storage.from_("reports").remove(files_to_remove)
        except Exception as e:
            print(f"WARN: could not remove report files {files_to_remove}: {e}")

    msg = (f"{request_no} deleted together with its samples and reports"
           if mode == "all" else f"{request_no} deleted (samples and reports kept)")
    if tests_removed:
        msg += f"; {tests_removed} test(s) removed from the LP"
    return {"message": msg, "request_no": request_no, "mode": mode, "tests_removed": tests_removed}


@router.patch("/{test_request_id}")
def update_test_request(test_request_id: int, updated_data: dict):
    conn = get_connection()
    cursor = conn.cursor()
    
    try:
        cursor.execute("SELECT test_request_id FROM test_requests WHERE test_request_id = %s", (test_request_id,))
        if not cursor.fetchone():
            raise HTTPException(404, "Test Request not found")
        
        # ADD THIS: Handle status updates
        if "status" in updated_data:
            # Validate status
            valid_statuses = [
                'PENDING_SAMPLES', 
                'SAMPLES_RECEIVED', 
                'TESTING_IN_PROGRESS',  
                'COMPLETED',           
                'CANCELLED', 
                'APPROVED'
            ]
            if updated_data["status"] not in valid_statuses:
                raise HTTPException(400, f"Invalid status. Must be one of: {valid_statuses}")
            
            cursor.execute(
                "UPDATE test_requests SET status = %s WHERE test_request_id = %s",
                (updated_data["status"], test_request_id)
            )
        
        # Keep existing code for requested_by
        if "requested_by" in updated_data:
            cursor.execute(
                "UPDATE test_requests SET requested_by = %s WHERE test_request_id = %s",
                (updated_data["requested_by"], test_request_id)
            )
        
        if "items" in updated_data:
            # Same path as the per-line quantity edit, so the LP, invoice figures
            # and test instances can never drift apart from the GQ.
            for item in updated_data["items"]:
                _set_gq_item_quantity(cursor, test_request_id, int(item["tri_id"]), int(item["quantity"]))
        
        conn.commit()
        return {"status": "success", "message": "Test Request updated"}
        
    except HTTPException:
        conn.rollback()
        raise
    except Exception as e:
        conn.rollback()
        raise HTTPException(500, str(e))
    finally:
        cursor.close()
        conn.close()


# ---------------------------
# Get Allowed Items (Index-Based) - ENHANCED VERSION
# ---------------------------
@router.get("/{test_request_id}/items/available")
def get_available_items(test_request_id: int):
    conn = get_connection()
    cur = conn.cursor()

    try:
        cur.execute("SELECT project_id, template_type FROM test_requests WHERE test_request_id = %s", (test_request_id,))
        row = cur.fetchone()

        if row is None:
            raise HTTPException(404, "Test request not found")

        project_id = row[0]
        template_type = row[1] or "soil"

        cur.execute("SELECT quotation_id FROM projects WHERE project_id = %s", (project_id,))
        qrow = cur.fetchone()

        if qrow is None:
            raise HTTPException(404, "Project not found")

        quotation_id = qrow[0]

        # Get ALL quotation items, filtered to the group(s) matching this test
        # request's selected "Test Request Type" (e.g. Soil-Aggregate, Water,
        # In-Situ, Steel, Concrete, Other). Filtering is via price_catalog.group_name,
        # joined through quotation_items.catalog_id. Items without a catalog_id
        # (not yet backfilled) are still shown so nothing silently disappears.
        allowed_groups = GROUP_FILTER_MAP.get(template_type)

        if allowed_groups:
            cur.execute("""
                SELECT qi.item_id, qi.description, qi.test_standard, qi.quantity, qi.unit_rate, qi.amount
                FROM quotation_items qi
                LEFT JOIN price_catalog pc ON qi.catalog_id = pc.catalog_id
                WHERE qi.quotation_id = %s
                  AND (pc.group_name = ANY(%s) OR qi.catalog_id IS NULL)
                ORDER BY qi.item_id
            """, (quotation_id, allowed_groups))
        else:
            cur.execute("""
                SELECT qi.item_id, qi.description, qi.test_standard, qi.quantity, qi.unit_rate, qi.amount
                FROM quotation_items qi
                WHERE qi.quotation_id = %s
                ORDER BY qi.item_id
            """, (quotation_id,))

        all_items = cur.fetchall()
        
        # Get already used item_ids from test_request_items for this project
        cur.execute("""
            SELECT DISTINCT tri.quotation_item_id
            FROM test_request_items tri
            JOIN test_requests tr ON tri.test_request_id = tr.test_request_id
            WHERE tr.project_id = %s
        """, (project_id,))
        
        used_item_ids = [row[0] for row in cur.fetchall()]
        
        # Filter out already used items
        available_items = []
        index = 1
        for item in all_items:
            item_id = item[0]
            if item_id not in used_item_ids:
                available_items.append({
                    "index": index,
                    "item_id": item_id,
                    "description": item[1],
                    "test_standard": item[2],
                    "quotation_quantity": item[3] or 1,
                    "unit_rate": float(item[4]) if item[4] else 0.0,
                    "amount": float(item[5]) if item[5] else 0.0,
                    "is_used": False
                })
                index += 1
            else:
                # You could also include used items but mark them as used
                available_items.append({
                    "index": index,
                    "item_id": item_id,
                    "description": item[1],
                    "test_standard": item[2],
                    "quotation_quantity": item[3] or 1,
                    "unit_rate": float(item[4]) if item[4] else 0.0,
                    "amount": float(item[5]) if item[5] else 0.0,
                    "is_used": True  # Mark as already used
                })
                index += 1

        return available_items

    except Exception as e:
        raise HTTPException(500, f"Error loading available items: {str(e)}")
    finally:
        cur.close()
        conn.close()


# ---------------------------
# Assign / Edit Test Standard on a quotation item
# ---------------------------
# Used by both the "Assign Standard" flow (test_standard was NULL/blank) and
# the pencil-icon "edit" flow (test_standard already had a value). Either way
# it's the same operation: overwrite quotation_items.test_standard with the
# fully-combined standard string built by the frontend wizard. Since this
# updates the underlying quotation item, the change is reflected everywhere
# that item is read from (test request views, downloads, invoicing).
@router.patch("/items/{item_id}/standard")
def update_item_standard(item_id: int, payload: ItemStandardUpdate):
    conn = get_connection()
    cur = conn.cursor()

    try:
        standard = (payload.test_standard or "").strip()
        if not standard:
            raise HTTPException(400, "test_standard cannot be empty")

        cur.execute("""
            UPDATE quotation_items
            SET test_standard = %s
            WHERE item_id = %s
            RETURNING item_id, description, test_standard, catalog_id, item_code
        """, (standard, item_id))

        row = cur.fetchone()
        if row is None:
            raise HTTPException(404, "Quotation item not found")

        # Walk-in lines keep their own copy; keep it in step (the GQ views read it first)
        cur.execute("UPDATE walk_in_items SET test_standard = %s WHERE quotation_item_id = %s", (standard, item_id))

        # Remember the standard in the price catalogue so the next time this test is added it is already there.
        # Linked row first; otherwise only an unambiguous match on code + name.
        catalog_id = row[3]
        if catalog_id is None and row[4]:
            cur.execute("""
                SELECT catalog_id FROM price_catalog
                WHERE active = TRUE AND code = %s AND LOWER(TRIM(description)) = LOWER(TRIM(%s))
            """, (row[4], row[1]))
            hits = cur.fetchall()
            if len(hits) == 1:
                catalog_id = hits[0][0]
        if catalog_id is not None:
            cur.execute("UPDATE price_catalog SET test_standard = %s WHERE catalog_id = %s", (standard, catalog_id))

        conn.commit()

        return {
            "item_id": row[0],
            "description": row[1],
            "test_standard": row[2],
            "catalog_id": catalog_id,
        }

    except HTTPException:
        conn.rollback()
        raise
    except Exception as e:
        conn.rollback()
        raise HTTPException(500, f"Error updating test standard: {str(e)}")
    finally:
        cur.close()
        conn.close()


# ---------------------------
# Admin: backfill quotation_items.catalog_id
# ---------------------------
# One-time-ish data-linking helper, exposed as endpoints instead of a CLI
# script so it can be run from the browser/Postman. Requires the migration
# (catalog_id column + FK on quotation_items) to already be applied.
#
# Matching strategy per quotation_item with catalog_id IS NULL:
#   1. Exact match on TRIM(LOWER(description)) AND TRIM(LOWER(test_standard))
#      against a single price_catalog row -> confident match.
#   2. Exact match on TRIM(LOWER(description)) only, and exactly ONE
#      price_catalog row has that description -> confident match.
#   3. Otherwise -> reported under "needs_review", never guessed.
#
# NOTE: these are unauthenticated, same as every other endpoint in this
# router. Since /apply performs a bulk UPDATE, don't expose this router
# publicly without adding auth first.
def _normalize(s):
    return (s or "").strip().lower()


def _compute_catalog_id_matches(cur):
    cur.execute("""
        SELECT catalog_id, description, test_standard
        FROM price_catalog
        WHERE active IS DISTINCT FROM false
    """)
    catalog_rows = cur.fetchall()

    exact_lookup = {}
    desc_only_lookup = {}
    for catalog_id, description, test_standard in catalog_rows:
        exact_lookup.setdefault((_normalize(description), _normalize(test_standard)), []).append(catalog_id)
        desc_only_lookup.setdefault(_normalize(description), []).append(catalog_id)

    cur.execute("""
        SELECT item_id, description, test_standard
        FROM quotation_items
        WHERE catalog_id IS NULL
        ORDER BY item_id
    """)
    unmatched_items = cur.fetchall()

    matches = []       # (item_id, catalog_id, reason)
    needs_review = []  # (item_id, description, test_standard, reason)

    for item_id, description, test_standard in unmatched_items:
        exact_candidates = exact_lookup.get((_normalize(description), _normalize(test_standard)), [])
        if len(exact_candidates) == 1:
            matches.append((item_id, exact_candidates[0], "exact description+standard"))
            continue

        desc_candidates = desc_only_lookup.get(_normalize(description), [])
        if len(desc_candidates) == 1:
            matches.append((item_id, desc_candidates[0], "unique description match"))
            continue

        if len(exact_candidates) > 1 or len(desc_candidates) > 1:
            needs_review.append((item_id, description, test_standard, "ambiguous — multiple price_catalog rows match"))
        else:
            needs_review.append((item_id, description, test_standard, "no matching price_catalog row found"))

    return matches, needs_review


@router.get("/admin/backfill-catalog-ids/preview")
def preview_backfill_catalog_ids():
    """Dry run — reports what would be linked, writes nothing."""
    conn = get_connection()
    cur = conn.cursor()
    try:
        matches, needs_review = _compute_catalog_id_matches(cur)
        return {
            "total_missing_catalog_id": len(matches) + len(needs_review),
            "confident_matches": len(matches),
            "needs_review_count": len(needs_review),
            "needs_review": [
                {"item_id": item_id, "description": description, "test_standard": test_standard, "reason": reason}
                for item_id, description, test_standard, reason in needs_review
            ],
        }
    except Exception as e:
        raise HTTPException(500, f"Error previewing backfill: {str(e)}")
    finally:
        cur.close()
        conn.close()


@router.post("/admin/backfill-catalog-ids/apply")
def apply_backfill_catalog_ids():
    """Writes catalog_id for every confident match found by the preview logic."""
    conn = get_connection()
    cur = conn.cursor()
    try:
        matches, needs_review = _compute_catalog_id_matches(cur)

        for item_id, catalog_id, reason in matches:
            cur.execute(
                "UPDATE quotation_items SET catalog_id = %s WHERE item_id = %s",
                (catalog_id, item_id)
            )
        conn.commit()

        return {
            "applied": len(matches),
            "needs_review_count": len(needs_review),
            "needs_review": [
                {"item_id": item_id, "description": description, "test_standard": test_standard, "reason": reason}
                for item_id, description, test_standard, reason in needs_review
            ],
        }
    except Exception as e:
        conn.rollback()
        raise HTTPException(500, f"Error applying backfill: {str(e)}")
    finally:
        cur.close()
        conn.close()


# ================================================================
# GET TEST REPORTS FOR PROJECT (For Invoice Generation)
# ================================================================
@router.get("/project/{project_id}")
def get_test_reports_for_project(project_id: int):
    """Get all test reports for a specific project - used for invoice generation"""
    conn = get_connection()
    cur = conn.cursor()
    
    try:
        cur.execute("SELECT project_id FROM projects WHERE project_id = %s", (project_id,))
        if not cur.fetchone():
            raise HTTPException(404, "Project not found")
        
        cur.execute("""
            SELECT 
                tr.test_request_id,
                tr.request_no,
                tr.status,
                tr.created_at,
                tr.requested_by,
                COUNT(DISTINCT s.sample_id) as sample_count,
                COUNT(DISTINCT tri.tri_id) as test_count,
                COALESCE(SUM(qi.unit_rate * tri.quantity), 0) as total_amount
            FROM test_requests tr
            LEFT JOIN test_request_items tri ON tr.test_request_id = tri.test_request_id
            LEFT JOIN quotation_items qi ON tri.quotation_item_id = qi.item_id
            LEFT JOIN samples s ON tr.test_request_id = s.request_id
            WHERE tr.project_id = %s
            GROUP BY tr.test_request_id, tr.request_no, tr.status, tr.created_at, tr.requested_by
            ORDER BY tr.created_at DESC
        """, (project_id,))
        
        test_requests = []
        for row in cur.fetchall():
            test_requests.append({
                "test_request_id": row[0],
                "request_no": row[1],
                "status": row[2],
                "created_at": str(row[3]),
                "requested_by": row[4],
                "sample_count": row[5],
                "test_count": row[6],
                "total_amount": float(row[7]) if row[7] else 0.0
            })
        
        invoice_items = []
        if test_requests:
            cur.execute("""
                SELECT 
                    tr.request_no,
                    qi.description,
                    qi.test_standard,
                    qi.unit_rate,
                    tri.quantity,
                    (qi.unit_rate * tri.quantity) as amount,
                    tr.created_at
                FROM test_request_items tri
                JOIN quotation_items qi ON tri.quotation_item_id = qi.item_id
                JOIN test_requests tr ON tri.test_request_id = tr.test_request_id
                WHERE tr.project_id = %s
                ORDER BY tr.request_no, qi.description
            """, (project_id,))
            
            for idx, row in enumerate(cur.fetchall(), 1):
                invoice_items.append({
                    "index": idx,
                    "report_no": row[0],
                    "description": row[1],
                    "test_standard": row[2],
                    "unit_rate": float(row[3]) if row[3] else 0.0,
                    "quantity": row[4],
                    "amount": float(row[5]) if row[5] else 0.0,
                    "report_date": str(row[6])
                })
        
        return {
            "project_id": project_id,
            "test_requests": test_requests,
            "invoice_items": invoice_items,
            "total_test_requests": len(test_requests),
            "total_tests": sum(tr["test_count"] for tr in test_requests),
            "total_amount": sum(tr["total_amount"] for tr in test_requests)
        }
        
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to fetch test reports: {str(e)}")
    finally:
        cur.close()
        conn.close()


@router.get("/template-types")
def get_template_types():
    """Return the list of available test request template types."""
    return [
        {"key": key, "label": val["label"]}
        for key, val in TEMPLATE_TYPES.items()
    ]


@router.get("/{test_request_id}/download-doc")
def download_test_request_doc(test_request_id: int, template_type: Optional[str] = None):
    """Download test request as Excel document (replaces Word).

    If template_type isn't explicitly passed in the query string, the template
    that was selected when this specific test request was created is used
    (falls back to "soil" only if nothing was ever stored for it).
    """
    conn = get_connection()
    cur = conn.cursor()
    
    try:
        # Fetch test request details
        cur.execute("""
            SELECT tr.test_request_id, tr.request_no, tr.status, tr.project_id,
                   tr.requested_by, tr.created_at,
                   p.project_no, p.project_name, p.location, p.lpo_no,
                   p.client_id, p.lpo_date,
                   p.is_walk_in, p.walk_in_client, p.contractor,
                   p.client_name, p.consultant, p.plot_no,
                   tr.template_type
            FROM test_requests tr
            JOIN projects p ON tr.project_id = p.project_id
            WHERE tr.test_request_id = %s
        """, (test_request_id,))
        
        header = cur.fetchone()
        if not header:
            raise HTTPException(404, "Test request not found")

        # Use the explicit query param if given, otherwise fall back to the
        # template_type that was stored for this test request at creation time.
        if not template_type:
            template_type = header[18] or "soil"
        
        # Fetch client details
        client_id = header[10]  # client_id from projects
        client_data = {}
        if client_id:
            cur.execute("""
                SELECT name, contact_person, email, phone, address
                FROM clients
                WHERE client_id = %s
            """, (client_id,))
            client_row = cur.fetchone()
            if client_row:
                client_data = {
                    "name": client_row[0],
                    "contact_person": client_row[1],
                    "email": client_row[2],
                    "phone": client_row[3],
                    "address": client_row[4]
                }
        
        # Fetch items
        cur.execute("""
            SELECT tri.tri_id, tri.quantity,
                   qi.description, qi.test_standard, qi.unit_rate, qi.item_id
            FROM test_request_items tri
            JOIN quotation_items qi ON tri.quotation_item_id = qi.item_id
            WHERE tri.test_request_id = %s
            ORDER BY tri.tri_id
        """, (test_request_id,))
        
        items = []
        for r in cur.fetchall():
            items.append({
                "tri_id": r[0],
                "quantity": r[1] if r[1] is not None else 1,
                "description": r[2],
                "test_standard": r[3],
                "unit_rate": float(r[4]) if r[4] else 0.0,
                "item_id": r[5]
            })
        
        # Prepare data for Excel
        test_request_data = {
            "test_request_id": header[0],
            "request_no": header[1],
            "status": header[2],
            "project_id": header[3],
            "requested_by": header[4],
            "created_at": header[5].strftime("%d-%m-%Y") if header[5] else datetime.now().strftime("%d-%m-%Y"),
            "project_no": header[6],
            "project_name": header[7]
        }
        
        project_data = {
            "project_no": header[6],
            "project_name": header[7],
            "location": header[8],
            "lpo_no": header[9],
            "client_id": header[10],
            "lpo_date": header[11].strftime("%d-%m-%Y") if header[11] else "",
            "is_walk_in": header[12] or False,
            "walk_in_client": header[13] or "",
            "contractor": header[14] or "",
            "client_name": header[15] or "",
            "consultant": header[16] or "",
            "plot_no": header[17] or "",
        }

        # Generate Excel file using the selected template type
        excel_generator = get_excel_generator(template_type)
        temp_file = excel_generator.generate_excel(test_request_data, project_data, client_data, items)
        
        # Create filename with request number
        filename = f"Test_Request_{header[1]}.xlsx"
        
        # Return file response
        return FileResponse(
            path=temp_file,
            filename=filename,
            media_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
        )
        
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, f"Error generating Excel document: {str(e)}")
    finally:
        cur.close()
        conn.close()


@router.get("/projects/remaining-tests")
def get_projects_with_remaining_tests():
    """Get all projects with count of remaining unused tests (single query — no per-project round trips)"""
    conn = get_connection()
    cur = conn.cursor()

    try:
        # Active projects whose LPO + quotation have been reviewed/verified.
        # Projects still pending verification are intentionally excluded here so
        # they can't be used to raise Test Requests until confirmed accurate.
        #
        # A test counts as "used" only once ALL of its quantity is on some GQ.
        # The per-item allocated quantity is pre-aggregated once (`u`) instead of
        # running one COUNT query per project, which is what made this slow.
        cur.execute("""
            SELECT p.project_id, p.project_no, p.project_name, p.status,
                   COUNT(qi.item_id) AS total_tests,
                   COUNT(qi.item_id) FILTER (
                       WHERE GREATEST(COALESCE(qi.quantity, 1), 1) > COALESCE(u.used_qty, 0)
                   ) AS remaining_tests,
                   COALESCE(p.is_walk_in, FALSE), p.plot_no
            FROM projects p
            JOIN quotations q ON p.quotation_id = q.quotation_id
            LEFT JOIN quotation_items qi ON q.quotation_id = qi.quotation_id
            LEFT JOIN (
                SELECT tri.quotation_item_id, tr.project_id,
                       SUM(COALESCE(tri.quantity, 1)) AS used_qty
                FROM test_request_items tri
                JOIN test_requests tr ON tr.test_request_id = tri.test_request_id
                GROUP BY tri.quotation_item_id, tr.project_id
            ) u ON u.quotation_item_id = qi.item_id AND u.project_id = p.project_id
            WHERE p.status = 'ACTIVE' AND p.lpo_verified = TRUE
            GROUP BY p.project_id, p.project_no, p.project_name, p.status,
                     p.is_walk_in, p.plot_no
            ORDER BY p.project_id DESC
        """)

        result = []
        for row in cur.fetchall():
            total_tests, remaining_tests = row[4], row[5]
            result.append({
                "project_id": row[0],
                "project_no": row[1],
                "project_name": row[2],
                "status": row[3],
                "total_tests": total_tests,
                "used_tests": total_tests - remaining_tests,
                "remaining_tests": remaining_tests,
                "has_remaining_tests": remaining_tests > 0,
                # walk-in LPs are always listed: their tests are added on the Create Test Request screen
                "is_walk_in": bool(row[6]),
                "plot_no": row[7],
            })

        return result

    except Exception as e:
        raise HTTPException(500, f"Error fetching projects with remaining tests: {str(e)}")
    finally:
        cur.close()
        conn.close()


# Add to tests.py after the existing endpoints
def _set_gq_item_quantity(cur, test_request_id: int, tri_id: int, new_qty: int):
    """
    Single place that changes a GQ line quantity. It keeps these in step:
      GQ line (test_request_items) -> LP line (quotation_items) -> LP totals
      -> test instances (slots). Invoice figures read from the same rows.
    Raises HTTPException (caller rolls back). Returns the LP totals, or None if unchanged.
    """
    from gr_workflow import assert_sole_holder, rebalance_tri, recalc_quotation_totals, mirror_quotation_to_walkin

    if new_qty <= 0:
        raise HTTPException(400, "Quantity must be greater than zero")

    cur.execute("""
        SELECT tri.quotation_item_id, tri.quantity, tr.status, p.quotation_id
        FROM test_request_items tri
        JOIN test_requests tr ON tr.test_request_id = tri.test_request_id
        JOIN projects p ON p.project_id = tr.project_id
        WHERE tri.tri_id = %s AND tri.test_request_id = %s
    """, (tri_id, test_request_id))
    row = cur.fetchone()
    if not row:
        raise HTTPException(404, "Test request item not found")
    quotation_item_id, old_qty, status, quotation_id = row

    if old_qty == new_qty:
        return None
    if status not in ("PENDING_SAMPLES", "SAMPLES_RECEIVED"):
        raise HTTPException(400, f"Cannot modify items in {status} status")

    # The LP quantity is rewritten below: only safe if no other GQ holds this test.
    assert_sole_holder(cur, tri_id)

    cur.execute("UPDATE test_request_items SET quantity = %s WHERE tri_id = %s", (new_qty, tri_id))

    total = None
    if quotation_id is not None:
        cur.execute("""
            UPDATE quotation_items SET quantity = %s
            WHERE item_id = %s AND quotation_id = %s
        """, (new_qty, quotation_item_id, quotation_id))
        recalc_quotation_totals(cur, quotation_id)
        mirror_quotation_to_walkin(cur, quotation_id)   # keep walk_in_items (Walk-In screen/invoice) equal
        cur.execute(
            "SELECT total_amount, vat, grand_total FROM quotations WHERE quotation_id = %s",
            (quotation_id,),
        )
        total = cur.fetchone()

    # Claim / release the matching slots (raises 400 if some already have samples)
    rebalance_tri(cur, tri_id)
    return total


def _qty_response(tri_id: int, new_qty: int, totals):
    return {
        "message": "Quantity updated and synced to quotation" if totals else "Quantity unchanged or no quotation linked",
        "tri_id": tri_id,
        "new_quantity": new_qty,
        "quotation_updated": bool(totals),
        "totals": {
            "total_amount": float(totals[0]),
            "vat": float(totals[1]),
            "grand_total": float(totals[2]),
        } if totals else None,
    }


@router.put("/{test_request_id}/items/by-tri/{tri_id}/quantity")
def update_test_item_quantity_by_tri(test_request_id: int, tri_id: int, payload: ItemQuantityUpdate):
    """Edit a GQ line's quantity by its stable tri_id (preferred over the positional route)."""
    conn = get_connection()
    cur = conn.cursor()
    try:
        totals = _set_gq_item_quantity(cur, test_request_id, tri_id, payload.quantity)
        conn.commit()
        return _qty_response(tri_id, payload.quantity, totals)
    except HTTPException:
        conn.rollback()
        raise
    except Exception as e:
        conn.rollback()
        raise HTTPException(500, f"Error updating quantity: {str(e)}")
    finally:
        cur.close()
        conn.close()


@router.put("/{test_request_id}/items/{item_index}/quantity")
def update_test_item_quantity(test_request_id: int, item_index: int, payload: ItemQuantityUpdate):
    """Legacy positional route (kept for existing callers). Prefer /items/by-tri/{tri_id}/quantity."""
    conn = get_connection()
    cur = conn.cursor()
    try:
        cur.execute("""
            SELECT tri_id FROM test_request_items
            WHERE test_request_id = %s ORDER BY tri_id OFFSET %s LIMIT 1
        """, (test_request_id, item_index))
        item = cur.fetchone()
        if not item:
            raise HTTPException(404, "Test request item not found")
        totals = _set_gq_item_quantity(cur, test_request_id, item[0], payload.quantity)
        conn.commit()
        return _qty_response(item[0], payload.quantity, totals)
    except HTTPException:
        conn.rollback()
        raise
    except Exception as e:
        conn.rollback()
        raise HTTPException(500, f"Error updating quantity: {str(e)}")
    finally:
        cur.close()
        conn.close()