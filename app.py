
import re, io, os, tempfile
from typing import List, Dict, Optional, Tuple

import streamlit as st
import pandas as pd
import pdfplumber
from dateutil import parser as dateparser

# OCR libs
import pytesseract
from pdf2image import convert_from_bytes
from PIL import Image

st.set_page_config(page_title="Lab PDF → CSV (OCR, v4.2)", layout="wide")
st.title("🧪 Lab PDF → CSV Extractor — OCR (v4.2)")
st.caption("Tuned for Thyrocare + Redcliffe. Fixes: ESR line, lipid mis-mapping (Non-HDL/LDL/VLDL), absolute vs %, ranges-as-rows, RDWI & Mentzer, Vitamin D 25-OH, eAG, ratios, eGFR.")

# ----------- Sidebar options -----------
st.sidebar.header("Options")
OCR_ENABLED = st.sidebar.toggle("Enable OCR (auto on garbled pages)", value=True)
OCR_DPI = st.sidebar.slider("OCR DPI", 250, 500, 375, 25)
USE_DEFAULT_MAPPING = st.sidebar.toggle("Use built‑in translation sheet", value=True)

user_map_df = None
if not USE_DEFAULT_MAPPING:
    up = st.sidebar.file_uploader("Upload translation CSV", type=["csv"], key="map")
    if up is not None:
        try:
            user_map_df = pd.read_csv(up)
            st.sidebar.success(f"Loaded mapping: {len(user_map_df)} rows")
        except Exception as e:
            st.sidebar.error(f"Failed to read CSV: {e}")

default_map = pd.read_csv("default_mapping.csv")
mapping_df = user_map_df if user_map_df is not None else default_map

# ---------- Upload PDFs ----------
uploaded = st.file_uploader("Upload one or more PDF lab reports", type=["pdf"], accept_multiple_files=True)
run = st.button("▶️ Run extraction", type="primary")

# ---------- Helpers ----------
UNITS = [
    "%","g/dL","gm/dL","mg/dL","µg/dL","ng/mL","pg/mL","µIU/mL","IU/mL","IU/L","U/L","mm/hr","mL/min/1.73 m2","ml/min/1.73 sq m",
    "x10^3/µL","10^3/µL","x10^6/µL","10^6/µL","10^9/L","fL","fl","µg/dl","µg/mL","mmol/L","Ratio"
]
UNIT_RE = r"(?:%|g/dL|gm/dL|mg/dL|µg/dL|ng/mL|pg/mL|µIU/mL|IU/mL|IU/L|U/L|mm/hr|mL/min/1\.73 m2|ml/min/1\.73 sq m|x?\s?10\^?[369]\/?µ?L|10\^?[369]\/?µ?L|10\^9\/L|fL|fl|mmol\/L|Ratio)"

SKIP_STARTERS = [
    "interpretation", "note", "comments", "reference", "references", "risk", "goal of therapy", "status fasting", "normal", 
    "impaired fasting", "diabetes", "age", "trimester", "optimal", "borderline high", "high risk", "very high", "low risk"
]

LAB_HEADERS = [
    # Redcliffe header
    r"Test Description\s+Value\(s\)\s+Unit\(s\)\s+Reference Range",
    # Thyrocare headers
    r"TEST NAME\s+VALUE\s+UNITS", r"TEST NAME\s+UNITS\s+VALUE", r"TEST NAME\s+UNITSVALUETECHNOLOGY", r"TEST NAME\s+VALUE UNITS"
]

def looks_like_header(line: str) -> bool:
    l = " ".join(line.split())
    for h in LAB_HEADERS:
        if re.search(h, l, re.I):
            return True
    return False

def page_is_garbled(text: str) -> bool:
    if not text: return True
    keep = sum(ch.isalnum() or ch in " .,:;/%()[]+-<>^_/\\\n" for ch in text)
    return (keep / max(len(text),1)) < 0.65

def detect_lab(full_text: str) -> str:
    if re.search(r"Thyrocare", full_text, re.I): return "Thyrocare"
    if re.search(r"Healthians|Smart Report", full_text, re.I): return "Healthians"
    if re.search(r"Redcliffe|Answer Genomics|Redcliffe Lifetech", full_text, re.I): return "Answer Genomics / Redcliffe"
    return "Unknown"

def normalize_sex(s: Optional[str]) -> Optional[str]:
    if not s: return None
    s2 = s.strip().lower()
    if s2.startswith("m"): return "Male"
    if s2.startswith("f"): return "Female"
    return s.strip()

def parse_date_any(s: Optional[str]) -> Optional[str]:
    if not s: return None
    try:
        dt = dateparser.parse(s, dayfirst=True, fuzzy=True)
        return dt.strftime("%Y-%m-%d")
    except Exception:
        return None

def extract_patient_header(text: str) -> Dict[str, Optional[str]]:
    name = age = gender = report_date = None
    m = re.search(r"\n([A-Z][^\n]*?)\((\d{1,3})\s*Y\s*\/\s*([MF])\)", text, re.I)
    if m:
        name = re.sub(r"\s+"," ", m.group(1)).strip(" :")
        age = m.group(2)
        gender = "Male" if m.group(3).upper()=="M" else "Female"
    if not name:
        m = re.search(r"Patient\s+NAME\s*:\s*(.+)", text, re.I)
        if m:
            nm = m.group(1).splitlines()[0].strip()
            name = re.sub(r"^(Mr|Ms|Mrs|Miss)\s+","", nm, flags=re.I)
    if not age or not gender:
        m2 = re.search(r"DOB\s*\/\s*Age\s*\/\s*Gender\s*:\s*(\d{1,3})\s*Y\s*\/\s*(Male|Female)", text, re.I)
        if m2:
            age = m2.group(1); gender = m2.group(2).title()
    if not name:
        m = re.search(r"\bName\s*[:\-]\s*([^\n]+)", text, re.I)
        if m: name = m.group(1).strip()
    if not age:
        m = re.search(r"\bAge\s*[:\-]\s*(\d{1,3})", text, re.I)
        if m: age = m.group(1).strip()
    if not gender:
        m = re.search(r"\b(Gender|Sex)\s*[:\-]\s*(Male|Female|M|F)\b", text, re.I)
        if m: gender = normalize_sex(m.group(2))
    for pat in [r"Report\s*Date\s*[:\-]\s*([^\n]+)", r"Report\s*Generated\s*On\s*[:\-]\s*([^\n]+)", r"Reported\s*On\s*[:\-]\s*([^\n]+)", r"Date\s*[:\-]\s*([0-9]{1,2}\s*[A-Za-z]{3}\s*\d{4})"]:
        m = re.search(pat, text, re.I)
        if m:
            report_date = parse_date_any(m.group(1))
            if report_date: break
    if name: name = re.sub(r"\s+"," ", name).strip().title()
    return {"patient_name": name, "age": age, "gender": gender, "report_date": report_date}

# ---------- Mapping (exact, normalized) ----------
def norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (s or "").lower())

def build_mapping(df: pd.DataFrame) -> Dict[str, str]:
    d = {}
    for _, row in df.iterrows():
        raw = norm(str(row.get("raw_test_name","")))
        can = str(row.get("canonical_test_name","")).strip()
        if raw:
            d[raw] = can
    return d

def apply_mapping(raw_name: str, m: Dict[str,str]) -> str:
    key = norm(raw_name)
    if key in m: return m[key]
    return raw_name

mapping_index = build_mapping(mapping_df)

# ---------- Parsing ----------
VALUE_LINE = re.compile(
    rf"^(?P<test>.+?)\s+(?P<value>-?\d+(?:[.,]\d+)?)\s+(?P<unit>{UNIT_RE})(?:\s+(?P<ref>.*))?$",
    re.M
)
# Thyrocare unit-first rows: UNIT  VALUE  REF  TEST
UNIT_FIRST = re.compile(
    rf"^(?P<unit>{UNIT_RE})\s+(?P<value>-?\d+(?:[.,]\d+)?)\s*(?P<ref>(?:<?\s*-?\d+(?:[.,]\d+)?\s*(?:to|–|-|—)\s*-?\d+(?:[.,]\d+)?|[<>]=?\s*-?\d+(?:[.,]\d+)?))?\s*(?P<test>.+?)\s*$",
    re.M
)
# Single-line without unit (ratios like SGOT/SGPT, Apo B/A1, RDWI, Mentzer)
TEST_VALUE_ONLY = re.compile(
    r"^(?P<test>.+?)\s+(?P<value>-?\d+(?:[.,]\d+)?)\s*(?P<unit>Ratio)?\s*(?P<ref>(?:-|\d.*\d.*\d.*)?)\s*$",
    re.M
)

def line_is_commentary(s: str) -> bool:
    ls = s.strip().lower()
    if not ls: return True
    if any(ls.startswith(k) for k in SKIP_STARTERS): return True
    if ls.endswith(":") and any(k in ls for k in ["interpretation","note","comment","reference","risk"]): return True
    # Typical bullets/headers
    if re.match(r"^\d+\.\s", ls): return True
    if re.match(r"^[•\-–]\s", ls): return True
    # Age/Trimester/Risk tables
    if any(k in ls for k in ["years", "trimester", "risk category", "low risk", "moderate risk", "very high", "borderline high"]): return True
    return False

def split_lines_scoped(text: str) -> List[str]:
    raw_lines = [l.rstrip() for l in text.splitlines()]
    lines = []
    in_table = False
    for ln in raw_lines:
        if looks_like_header(ln):
            in_table = True
            continue
        if in_table and line_is_commentary(ln):
            # likely leaving table when hitting Interpretation/Note/blank
            if ln.strip() == "" or ln.strip().endswith(":"):
                in_table = False
            continue
        if in_table and ln.strip():
            lines.append(ln)
    # Fallback: if we did not detect headers at all, use all lines but filter commentary
    if not lines:
        for ln in raw_lines:
            if not line_is_commentary(ln):
                lines.append(ln)
    # Merge broken two-line records: a test line followed by "value unit ref"
    merged = []
    i = 0
    val_line = re.compile(rf"^\s*(?P<value>-?\d+(?:[.,]\d+)?)\s+(?P<unit>{UNIT_RE})\s*(?P<ref>.*)$", re.I)
    while i < len(lines):
        cur = lines[i]
        if i+1 < len(lines):
            m = val_line.match(lines[i+1])
            # only merge if current line looks like a test label (letters, maybe punctuation) and next starts with number+unit
            if m and re.search(r"[A-Za-z]", cur) and not re.search(r"\b\d{1,2}\s*(years|yr)\b", cur, re.I):
                merged.append(cur + "  " + lines[i+1])
                i += 2
                continue
        merged.append(cur)
        i += 1
    return merged

def parse_lines(lines: List[str]) -> List[Dict[str,str]]:
    out = []
    for ln in lines:
        l = " ".join(ln.split())
        # Skip lines that begin with unit but clearly a header-ish stub
        if l.lower().startswith(("value ", "units ", "unit ", "method", "technology")):
            continue

        # Try test-first (Redcliffe)
        m = VALUE_LINE.match(l)
        if m:
            test = m.group("test").strip()
            # Guard: avoid capturing "Vitamin D 25 - Hydroxy" number "25" as value
            # This regex only matches when the numeric we captured is followed by a unit, which is true here.
            out.append({
                "raw_test_name": test,
                "value": m.group("value").replace(",", ""),
                "unit": (m.group("unit") or "").replace("μ","µ"),
                "ref": m.group("ref") or ""
            })
            continue

        # Try unit-first (Thyrocare)
        m2 = UNIT_FIRST.match(l)
        if m2:
            test = m2.group("test").strip(": ").strip()
            if not any(k in test.lower() for k in ["method", "technology", "calculated parameters"]):
                out.append({
                    "raw_test_name": test,
                    "value": m2.group("value").replace(",", ""),
                    "unit": (m2.group("unit") or "").replace("μ","µ"),
                    "ref": m2.group("ref") or ""
                })
                continue

        # Special handling for RDWI / Mentzer Index lines (often column-shifted)
        if re.search(r"mentzer|rdwi", l, re.I):
            m3 = re.search(r"(-?\d+(?:[.,]\d+)?)", l)
            if m3:
                out.append({
                    "raw_test_name": re.sub(r".*?(mentzer|rdwi).*", lambda s: s.group(0), l, flags=re.I),
                    "value": m3.group(1).replace(",", ""),
                    "unit": "",
                    "ref": ""
                })
                continue

        # Ratios & single-line values without explicit units (e.g., SGOT/SGPT Ratio 0.79 - -)
        if re.search(r"ratio", l, re.I):
            m4 = re.search(r"(.*?ratio.*?)\s+(-?\d+(?:[.,]\d+)?)\s*(?:-|$)", l, re.I)
            if m4:
                out.append({
                    "raw_test_name": m4.group(1).strip(),
                    "value": m4.group(2).replace(",", ""),
                    "unit": "Ratio",
                    "ref": ""
                })
                continue

    # Filter out obvious non-tests: risk/age rows that slipped through
    final = []
    BAD_TOKENS = ["years", "trimester", "diabetes", "normal", "impaired", "risk", "optimal", "borderline", "high", "low"]
    for r in out:
        t = r["raw_test_name"].lower()
        if any(t.startswith(x) for x in ["age", "1st trimester", "2nd trimester", "3rd trimester"]):
            continue
        if any((" " + x + " ") in t for x in [" age ", " trimester "]):
            continue
        # Remove rows that are clearly section titles
        if len(t) < 3 or t in ["-", "—"]:
            continue
        final.append(r)
    return final

def read_text_or_ocr(pdf_bytes: bytes, ocr_enabled=True, ocr_dpi=375) -> str:
    # Try pdfplumber first
    page_texts = []
    try:
        with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
            for p in pdf.pages:
                try:
                    page_texts.append(p.extract_text() or "")
                except Exception:
                    page_texts.append("")
    except Exception:
        pass

    if not ocr_enabled and page_texts:
        return "\n".join(page_texts)

    need_ocr = (not page_texts) or any(page_is_garbled(t) for t in page_texts)
    if ocr_enabled and need_ocr:
        try:
            images = convert_from_bytes(pdf_bytes, dpi=ocr_dpi)
            ocr_texts = []
            for img in images:
                try:
                    ocr_texts.append(pytesseract.image_to_string(img, config="--psm 6"))
                except Exception:
                    ocr_texts.append("")
            return "\n".join(ocr_texts)
        except Exception:
            pass

    return "\n".join(page_texts) if page_texts else ""

def parse_pdf(pdf_bytes: bytes) -> Tuple[Dict[str, Optional[str]], List[Dict[str,str]], str]:
    full_text = read_text_or_ocr(pdf_bytes, ocr_enabled=OCR_ENABLED, ocr_dpi=OCR_DPI)
    meta = extract_patient_header(full_text)
    meta["lab_name"] = detect_lab(full_text)
    lines = split_lines_scoped(full_text)
    rows = parse_lines(lines)
    return meta, rows, full_text

# ---------- Run ----------
if run:
    if not uploaded:
        st.warning("Please upload at least one PDF."); st.stop()

    all_rows = []
    for up in uploaded:
        meta, rows, full_text = parse_pdf(up.read())

        if not rows:
            all_rows.append({
                "filename": up.name, **meta,
                "raw_test_name": None, "test_name": None, "value": None, "unit": None,
                "ref_low": None, "ref_high": None, "ref_interval_text": None
            })
        else:
            for r in rows:
                # Map to canonical names safely
                canonical = apply_mapping(r["raw_test_name"], mapping_index)

                # Parse numeric ref intervals
                ref_text = r.get("ref","") or ""
                low = high = None
                m = re.search(r"(-?\d+(?:[.,]\d+)?)\s*(?:to|–|-|—)\s*(-?\d+(?:[.,]\d+)?)", ref_text)
                if m:
                    try: low = float(m.group(1).replace(",","")); high = float(m.group(2).replace(",",""))
                    except: pass
                else:
                    m = re.search(r"<=?\s*(-?\d+(?:[.,]\d+)?)", ref_text)
                    if m:
                        try: high = float(m.group(1).replace(",",""))
                        except: pass
                    m = re.search(r">=?\s*(-?\d+(?:[.,]\d+)?)", ref_text)
                    if m:
                        try: low = float(m.group(1).replace(",",""))
                        except: pass

                # Build row
                all_rows.append({
                    "filename": up.name, **meta,
                    "raw_test_name": r["raw_test_name"],
                    "test_name": canonical,
                    "value": r["value"],
                    "unit": r["unit"],
                    "ref_low": low, "ref_high": high, "ref_interval_text": ref_text
                })

    df = pd.DataFrame(all_rows, columns=[
        "filename","patient_name","age","gender","report_date","lab_name",
        "raw_test_name","test_name","value","unit","ref_low","ref_high","ref_interval_text"
    ])

    st.success(f"Parsed {len(df)} rows from {len(uploaded)} PDF(s).")
    st.dataframe(df.head(100), use_container_width=True)
    st.download_button("💾 Download CSV", data=df.to_csv(index=False, encoding="utf-8-sig").encode("utf-8-sig"),
                       file_name="lab_results_master.csv", mime="text/csv")
