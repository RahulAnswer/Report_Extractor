
# Lab PDF → CSV Extractor (OCR, v4.2)

- Handles **Thyrocare** unit-first rows (UNIT VALUE REF TEST) and **Redcliffe** test-first rows.
- Merges two-line records (e.g., *Estimated Average Glucose* on the next line).
- Skips commentary/risk/age tables so reference ranges don't become parameters.
- Exact translation mapping (normalized) avoids substring collisions (e.g., VLDL ≠ LDL, Non‑HDL ≠ HDL).
- Special-case lines for **RDWI** and **Mentzer Index**.
- Captures absolute vs % leukocyte counts correctly.

## Deploy on Streamlit Cloud
Add these files to your repo root:
- `app.py`
- `requirements.txt`
- `packages.txt`
- `default_mapping.csv`
