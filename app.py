import streamlit as st
import pandas as pd
import re
import io
import pytesseract
from pdf2image import convert_from_bytes

st.set_page_config(page_title="Selfridges PO (PSM6 Fix)", layout="wide")
st.title("Selfridges PO Converter (Layout Fix)")
st.info("Applying 'Single Block' extraction mode to fix column misalignment.")

def fix_ocr_numbers(text):
    """OCR often reads a zero as Q or O inside numbers, e.g. "1QQML" for "100ML".
    Once a number has started, any following Q/O is turned into 0.
    "OZ" (ounces) is left alone, so "12OZ" stays "12OZ"."""
    text = (text or "").upper()
    return re.sub(r"\d(?:[0-9Q]|O(?!Z))*",
                  lambda m: m.group(0).replace("Q", "0").replace("O", "0"),
                  text)

def tidy_description(text):
    """Readable name: OCR zeros fixed, trimmed, single spaces between words, upper case."""
    return re.sub(r"\s+", " ", fix_ocr_numbers(text)).strip()

def name_key(text):
    """Lookup key: upper case, letters and digits only (all spaces/punctuation removed),
    so OCR spacing differences ("WHOLE  MILK", "WHOLEMILK", "WHO LE MILK") all match."""
    return re.sub(r"[^A-Z0-9]", "", fix_ocr_numbers(text))

TEXT_COLUMNS = ["Vendor Product Number", "Description", "Name Key", "EAN No"]

def build_excel(df):
    """Excel file with codes stored as text, so EANs never show as 5.06502E+12
    or lose a leading zero. Quantities and costs are stored as real numbers."""
    out = df.copy()
    for col in TEXT_COLUMNS:
        if col in out.columns:
            out[col] = out[col].fillna("").astype(str)
    for col in ["Qty", "Unit Cost", "Line Cost"]:
        if col in out.columns:
            out[col] = pd.to_numeric(out[col].astype(str).str.replace(",", ""), errors="coerce")

    buffer = io.BytesIO()
    with pd.ExcelWriter(buffer, engine="openpyxl") as writer:
        out.to_excel(writer, index=False, sheet_name="PO Lines")
        ws = writer.sheets["PO Lines"]
        for idx, col in enumerate(out.columns, start=1):
            letter = ws.cell(row=1, column=idx).column_letter
            if col in TEXT_COLUMNS:
                for cell in ws[letter][1:]:
                    cell.number_format = "@"
            elif col in ["Unit Cost", "Line Cost"]:
                for cell in ws[letter][1:]:
                    cell.number_format = "0.00"
            width = max([len(str(col))] + [len(str(v)) for v in out[col].tolist()]) + 2
            ws.column_dimensions[letter].width = min(width, 60)
        ws.freeze_panes = "A2"
    return buffer.getvalue()

uploaded_file = st.file_uploader("Upload Selfridges PO PDF", type="pdf")

if uploaded_file is not None:
    try:
        # 1. Convert PDF to Images (300 DPI for clarity)
        images = convert_from_bytes(uploaded_file.read(), dpi=300)
        
        all_text_content = ""
        
        # 2. Configure OCR to force Left-to-Right reading
        # --psm 6 assumes a single uniform block of text. 
        # This stops it from reading columns top-to-bottom.
        custom_config = r'--psm 6'
        
        for i, image in enumerate(images):
            # Convert to grayscale
            gray_image = image.convert('L')
            
            # Extract with the specific config
            page_text = pytesseract.image_to_string(gray_image, config=custom_config)
            all_text_content += page_text + "\n"

        # Show the user the fixed layout
        with st.expander("Check Raw Text (Should now be aligned Left-to-Right)"):
            st.text(all_text_content)

        # 3. Parse the data
        extracted_data = []
        lines = all_text_content.split('\n')
        
        for i, line in enumerate(lines):
            clean_line = line.strip()
            if not clean_line: continue

            # Fix OCR common errors
            line_fixed = clean_line.replace('l', '1').replace('O', '0').replace('o', '0')

            # Look for the Line Item pattern:
            # Starts with a Line Number (1-3 digits) -> Space -> SKU -> ... -> Two Prices at end
            
            # Regex Explanation:
            # ^(\d{1,3})       = Start with 1-3 digits (Line Num)
            # \s+              = Space
            # ([A-Z0-9-]+)     = SKU (Letters, numbers, dashes)
            # .*               = Anything in middle (Qty, etc)
            # (\d+\.\d{2})     = Unit Cost (18.44)
            # \s+              = Space
            # (\d{1,3}(?:,\d{3})*\.\d{2})$ = Line Cost (442.56)
            
            match = re.search(r"^(\d{1,3})\s+([A-Z0-9-]+).*\s+(\d+\.\d{2})\s+(\d{1,3}(?:,\d{3})*\.\d{2})$", line_fixed)
            
            if match:
                line_num = match.group(1)
                # Take the SKU from the original text: the l/O swap above is only
                # meant for the numbers and would turn e.g. "L-WHOLE" into "L-WH0LE".
                sku = clean_line[match.start(2):match.end(2)].upper()
                unit_cost = match.group(3)
                line_cost = match.group(4)
                
                # Qty is the number right before the unit cost in the middle section
                # We grab the text between SKU and Unit Cost
                # "L-WH...   EA 1 24   18.44"
                middle_section = line_fixed[match.end(2):match.start(3)]
                
                # Find the last number in that middle section
                qty_candidates = re.findall(r"\d+", middle_section)
                qty = qty_candidates[-1] if qty_candidates else ""

                # ----------------------------------------
                # FIND DESCRIPTION & EAN (Look at next 5 lines)
                # ----------------------------------------
                description = ""
                ean = ""
                
                next_lines = lines[i+1 : i+6]
                for nl in next_lines:
                    nl_clean = nl.strip()
                    if not nl_clean: continue
                    
                    # Stop if we hit the next line item (starts with Line Number 8, 9, 10...)
                    if re.match(r"^\d+\s+[A-Z]", nl_clean):
                        break

                    # EAN Finder (OCR sometimes puts spaces inside the barcode)
                    ean_match = None
                    for cand in re.findall(r"\d[\d ]{10,18}\d", nl_clean):
                        digits = cand.replace(" ", "")
                        if 12 <= len(digits) <= 14:
                            ean_match = digits
                            break
                    if not ean_match:
                        # Fall back to the original rule (an unbroken 12-14 digit run)
                        plain = re.search(r"(?<!\d)(\d{12,14})(?!\d)", nl_clean)
                        if plain: ean_match = plain.group(1)
                    if ean_match:
                        if not ean: ean = ean_match
                    
                    # Description Finder
                    # It's usually the line that isn't the EAN and isn't a page header
                    elif "EAN" not in nl_clean and "PAGE" not in nl_clean and "CONTINUATION" not in nl_clean:
                        # Avoid capturing garbage like "UN PKSZ QTY" header
                        if "VENDOR PRODUCT" not in nl_clean and not description:
                             description = nl_clean

                extracted_data.append({
                    "Line": line_num,
                    "Vendor Product Number": sku,
                    "Description": tidy_description(description),
                    "Name Key": name_key(description),
                    "EAN No": ean,
                    "Qty": qty,
                    "Unit Cost": unit_cost,
                    "Line Cost": line_cost
                })

        if extracted_data:
            df = pd.DataFrame(extracted_data)
            
            # Sort numerically by Line
            df['Line'] = pd.to_numeric(df['Line'], errors='coerce')
            df = df.sort_values('Line')

            st.success(f"Success! Found {len(df)} items.")
            st.dataframe(df)
            
            csv = df.to_csv(index=False).encode('utf-8')
            col_csv, col_xlsx = st.columns(2)
            with col_csv:
                st.download_button("Download CSV", csv, "Selfridges_PO_Fixed.csv", "text/csv")
            with col_xlsx:
                st.download_button(
                    "Download Excel",
                    build_excel(df),
                    "Selfridges_PO_Fixed.xlsx",
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                )
        else:
            st.error("No items found.")
            with st.expander("Debug Text"):
                st.text(all_text_content)
                
    except Exception as e:
        st.error(f"Error: {str(e)}")
