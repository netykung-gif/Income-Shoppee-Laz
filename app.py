import streamlit as st
import pandas as pd
import pdfplumber
import re
import io

# ---------------------------------------------------------------------------
# ฟอนต์ในไฟล์ PDF ของ Shopee บางไฟล์เข้ารหัสวรรณยุกต์/การันต์ไทยบางตัวไว้ใน
# Private Use Area (PUA) แทน Unicode ปกติ ทำให้จับคำในหัวตารางไม่เจอ
# ต้องแปลงกลับก่อนเสมอ
# ---------------------------------------------------------------------------
PUA_MAP = {
    "\uf70a": "\u0e48",  # ่ ไม้เอก
    "\uf70b": "\u0e49",  # ้ ไม้โท
    "\uf70e": "\u0e4c",  # ์ การันต์
}

# วรรณยุกต์/สระบน ที่บางครั้งถูกดึงมาผิดลำดับ (เช่น "ซ้ือ" แทน "ซื้อ")
# ตัดออกตอนเทียบคำหัวตาราง เพื่อไม่ให้ลำดับตัวอักษรที่คลาดเคลื่อนทำให้จับคำไม่เจอ
DIACRITICS = re.compile("[\u0e34-\u0e3a\u0e47-\u0e4e]")


def fix_thai(s):
    if not s:
        return s
    for bad, good in PUA_MAP.items():
        s = s.replace(bad, good)
    # บางฟอนต์แยก "ำ" (สระอำ) เป็นนิคหิต (ํ) + สระอา (า) สองตัวอักษร
    # ต้องรวมกลับเป็น "ำ" ตัวเดียว ไม่เช่นนั้นจะจับคำเช่น "ชำระ" ไม่เจอ
    s = s.replace("\u0e4d\u0e32", "\u0e33")
    return s


def skeleton(s):
    """ทำให้ข้อความไทยเทียบกันได้ง่าย: แก้ฟอนต์ + ตัดช่องว่าง + ตัดวรรณยุกต์"""
    s = fix_thai(s) or ""
    s = re.sub(r"\s+", "", s)
    s = DIACRITICS.sub("", s)
    return s


def parse_num(s):
    """แปลงข้อความตัวเลข (รวมเลขติดลบที่ใช้เครื่องหมาย − ของ Shopee) เป็น float"""
    if s is None:
        return None
    s = fix_thai(s).replace("−", "-").replace(",", "").strip()
    if s == "":
        return None
    try:
        return float(s)
    except ValueError:
        return None


def find_column_indices(header_cells):
    """หา index ของคอลัมน์ที่ต้องการ โดยจับคำในหัวตาราง (ไม่ยึดตำแหน่งตายตัว)
    เพราะรายงานแต่ละเดือนอาจมี/ไม่มีบางคอลัมน์ (เช่น "ค่าจัดส่งสินค้าที่ออกโดย Shopee")"""
    idx = {}
    for i, cell in enumerate(header_cells):
        t = skeleton(cell)
        if skeleton("ราคาสินค้า") in t:
            idx["price"] = i
        elif skeleton("คืนให้ผู้ซื้อ") in t:
            idx["refund"] = i
        elif skeleton("ชำระโดยผู้ซื้อ") in t and skeleton("จัดส่ง") in t:
            idx["ship_paid_by_buyer"] = i
    return idx


def parse_summary_totals(page_text):
    """ดึงยอดสรุปจากตาราง 'สรุปจำนวนเงินที่โอนแล้ว' ในหน้าแรก
    ใช้เป็นค่าอ้างอิงเพื่อตรวจสอบว่าดึงข้อมูลรายวันมาครบ/ถูกต้องหรือไม่"""
    text = fix_thai(page_text) or ""
    totals = {}
    patterns = {
        "price": r"ราคาสินค้า\s*([\-\u2212\d,]+)",
        "refund": r"จำนวนเงินที่ทำการคืนให้ผู้ซื้อ\s*([\-\u2212\d,]+)",
        "ship_paid_by_buyer": r"ค่าจัดส่งที่ชำระโดยผู้ซื้อ\s*([\-\u2212\d,]+)",
    }
    for key, pat in patterns.items():
        m = re.search(pat, text)
        if m:
            totals[key] = parse_num(m.group(1))
    return totals


def _assign_column(x0, x1, col_bounds):
    """หา index คอลัมน์จากตำแหน่ง x ของคำ โดยเทียบจุดกึ่งกลางคำกับขอบเขตคอลัมน์"""
    xc = (x0 + x1) / 2
    for i, (cx0, cx1) in enumerate(col_bounds):
        if cx0 <= xc < cx1:
            return i
    return None


def _extract_rows_from_table(page, table):
    """
    สร้างแถวข้อมูลจริงจากตาราง โดยอ่านตำแหน่ง x,y ของคำแต่ละคำบนหน้ากระดาษ
    (ไม่ใช่แค่ข้อความที่ pdfplumber รวมมาให้) เพราะบางค่าตัดขึ้นบรรทัดใหม่กลางคำ
    (เช่น "14,052" กลายเป็น "14," + "052") แต่บางแถวในหน้าเดียวกันไม่ตัด
    (เช่น "1,484" พอดีไม่ต้องตัด) การนับจำนวนชิ้นแล้วหารเฉลี่ยจึงใช้ไม่ได้เสมอไป
    ต้องอิงตำแหน่งจริงว่าแต่ละคำอยู่ "แถวไหน" (โดยดูว่าคอลัมน์วันที่ขึ้นต้นด้วย
    ปี-เดือนหรือไม่ = แถวใหม่) และ "คอลัมน์ไหน" (จากตำแหน่ง x เทียบกับขอบเขตคอลัมน์)

    คืนค่า: (list ของ dict {col_index: ข้อความเต็มของคอลัมน์นั้นในแถวนี้}, คำเตือน)
    """
    warnings = []
    header_row = table.rows[0] if table.rows else None
    # หาแถวที่มีเส้นแบ่งคอลัมน์จริง (แถวหัวตาราง หรือแถวข้อมูล ใช้ขอบเขตเดียวกันทั้งตาราง)
    col_bounds = None
    for row in table.rows:
        if row.cells and all(c is not None for c in row.cells) and len(row.cells) >= 8:
            col_bounds = [(c[0], c[2]) for c in row.cells]
            break
    if not col_bounds:
        return [], warnings

    top = table.bbox[1]
    bottom = table.bbox[3]
    words = page.extract_words(use_text_flow=False, keep_blank_chars=False)
    words = [w for w in words if top - 1 <= w["top"] <= bottom + 1]
    words.sort(key=lambda w: (round(w["top"], 1), w["x0"]))

    # จัดกลุ่มคำเป็น "บรรทัดจริง" ตามตำแหน่งแนวตั้ง (top ใกล้กันถือว่าเป็นบรรทัดเดียวกัน)
    lines = []
    current_line = []
    current_top = None
    for w in words:
        if current_top is None or abs(w["top"] - current_top) <= 2.5:
            current_line.append(w)
            current_top = w["top"] if current_top is None else current_top
        else:
            lines.append(current_line)
            current_line = [w]
            current_top = w["top"]
    if current_line:
        lines.append(current_line)

    NUMERIC_OK = re.compile(r"^[0-9,.\-\u2212]+$")

    rows = []
    pending = None  # dict {col_index: text} กำลังสร้างแถวปัจจุบัน

    for line in lines:
        line_cols = {}
        for w in line:
            ci = _assign_column(w["x0"], w["x1"], col_bounds)
            if ci is None:
                continue
            line_cols[ci] = line_cols.get(ci, "") + w["text"]

        date_frag = fix_thai(line_cols.get(0, ""))
        is_new_row = bool(re.match(r"^\d{4}-\d{2}", date_frag))

        if is_new_row:
            if pending is not None:
                rows.append(pending)
            pending = dict(line_cols)
            continue

        # ไม่ใช่จุดเริ่มแถวใหม่ -> เป็นได้แค่ (ก) ส่วนต่อของตัวเลข/วันที่ที่ตัดบรรทัด
        # หรือ (ข) บรรทัดอื่นที่ไม่ใช่ข้อมูล (หัวข้อ/ยอดรวม) ซึ่งมีตัวอักษรปน
        all_numeric = all(NUMERIC_OK.match(fix_thai(v)) for v in line_cols.values() if v)
        if all_numeric and pending is not None:
            for ci, text in line_cols.items():
                pending[ci] = pending.get(ci, "") + text
        else:
            # แถวหัวข้อ/ยอดรวม -> ปิดแถวที่ค้างอยู่ (ถ้ามี) แล้วข้ามบรรทัดนี้ไป
            if pending is not None:
                rows.append(pending)
                pending = None

    if pending is not None:
        rows.append(pending)

    return rows, warnings


def get_shopee_data(file):
    """
    ดึงข้อมูลรายวันจากรายงานการเงิน Shopee (PDF)

    ใช้ pdfplumber อ่านทั้งโครงสร้างตาราง (เส้นตาราง กำหนดขอบเขตคอลัมน์) และตำแหน่ง
    x,y ของคำแต่ละคำบนหน้ากระดาษ (ไม่ใช่แค่นับจำนวนบรรทัดแล้วหารเฉลี่ย) เพราะ:
      1) ตัวเลข/วันที่บางค่าถูกตัดขึ้นบรรทัดใหม่กลางคำเมื่อคอลัมน์แคบ
      2) การตัดบรรทัดไม่ได้เกิดสม่ำเสมอทุกแถวในหน้าเดียวกันเสมอไป (บางแถวตัด บางแถวไม่ตัด)
         จึงต้องอิงตำแหน่งจริงของคำแต่ละคำ ไม่ใช่การเดาสัดส่วน
      3) จำนวนคอลัมน์ในรายงานแต่ละเดือน/ร้านไม่เท่ากันเสมอไป จึงหาคอลัมน์ที่ต้องการ
         จากชื่อหัวตาราง ไม่ใช่ตำแหน่งคงที่

    คืนค่า (DataFrame, list ของข้อความเตือน)
    """
    data = []
    warnings = []
    col_idx = None
    summary_totals = {}

    with pdfplumber.open(file) as pdf:
        for page_num, page in enumerate(pdf.pages, start=1):
            if page_num == 1:
                try:
                    summary_totals = parse_summary_totals(page.extract_text())
                except Exception:
                    pass

            try:
                tables = page.find_tables()
            except Exception as e:
                warnings.append(f"หน้า {page_num}: อ่านตารางไม่ได้ ({e})")
                continue

            for t in tables:
                try:
                    table_data = t.extract()
                except Exception:
                    continue
                if not table_data or len(table_data[0] if table_data else []) < 8:
                    continue

                # หาแถวหัวตาราง (ต้องมีอย่างน้อย "ราคาสินค้า") เพื่อระบุคอลัมน์ที่ต้องการ
                # หมายเหตุ: บางรายงานไม่มีคอลัมน์ "จำนวนเงินที่ทำการคืนให้ผู้ซื้อ" เลย
                # (ร้านไม่มียอดคืนเงินในช่วงนั้น) จึงไม่บังคับว่าต้องเจอครบทุกคอลัมน์
                header_row_i = None
                for ri, row in enumerate(table_data):
                    joined = skeleton("".join(c or "" for c in row))
                    if skeleton("ราคาสินค้า") in joined:
                        header_row_i = ri
                        break
                if header_row_i is not None:
                    new_col_idx = find_column_indices(table_data[header_row_i])
                    if "price" in new_col_idx:
                        col_idx = new_col_idx

                if not col_idx:
                    continue

                row_dicts, w2 = _extract_rows_from_table(page, t)
                warnings.extend(f"หน้า {page_num}: {w}" for w in w2)

                for row_cols in row_dicts:
                    date_text = fix_thai(row_cols.get(0, "")).replace(" ", "")
                    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_text):
                        continue  # ไม่ใช่แถวข้อมูลจริง (เช่นแถวยอดรวม) ข้ามไป
                    entry = {"วันที่โอนเงิน": date_text}
                    for key, out_col in [
                        ("price", "ราคาสินค้า"),
                        ("refund", "ยอดคืนเงิน"),
                        ("ship_paid_by_buyer", "เงินสนับสนุน"),
                    ]:
                        ci = col_idx.get(key)
                        if ci is None:
                            # คอลัมน์นี้ไม่มีในรายงานฉบับนี้เลย (เช่น ไม่มียอดคืนเงินทั้งเดือน) ถือเป็น 0
                            entry[out_col] = 0.0
                            continue
                        val = row_cols.get(ci)
                        if val is None or val == "":
                            warnings.append(
                                f"หน้า {page_num}: แถว {date_text} ไม่พบค่าคอลัมน์ '{key}'"
                            )
                        entry[out_col] = parse_num(val)
                    data.append(entry)

            page.flush_cache()  # ป้องกันหน่วยความจำสะสมเมื่อไฟล์มีหลายหน้า

    df = pd.DataFrame(data)

    # ตรวจสอบผลรวมกับยอดสรุปในตัวรายงานเอง เพื่อความปลอดภัย (ไม่ให้ข้อมูลผิดเงียบๆ)
    if not df.empty and summary_totals:
        check_map = {
            "price": "ราคาสินค้า",
            "refund": "ยอดคืนเงิน",
            "ship_paid_by_buyer": "เงินสนับสนุน",
        }
        for key, col in check_map.items():
            expected = summary_totals.get(key)
            if expected is None or col not in df:
                continue
            actual = df[col].sum(skipna=True)
            if abs(actual - expected) > 1:  # ยอมรับความคลาดเคลื่อนจากการปัดเศษเล็กน้อย
                warnings.append(
                    f"ผลรวมคอลัมน์ '{col}' = {actual:,.0f} แต่ยอดสรุปในรายงานระบุ {expected:,.0f} "
                    f"(ต่างกัน {actual - expected:,.0f}) — กรุณาตรวจสอบข้อมูลก่อนใช้งาน"
                )

    return df, warnings


def get_lazada_data(file):
    """
    ดึงข้อมูลรายวันจากรายงานการเงิน Lazada (PDF)

    ไฟล์ Lazada ไม่มีปัญหาข้อความตัดขึ้นบรรทัดใหม่กลางคำแบบ Shopee — แต่ละแถวข้อมูล
    เป็น 1 บรรทัดสมบูรณ์ในรูปแบบ "วันที่ ยอดรายการขาย ค่าธรรมเนียมฯ ... จำนวนเงิน"
    จึงอ่านด้วย extract_text() ทีละบรรทัดแล้วจับด้วย regex ได้โดยตรง โดยดึงเฉพาะ
    วันที่ และ "ยอดรายการขาย" (ตัวเลขค่าแรกหลังวันที่) ตามที่ต้องการ

    คืนค่า (DataFrame, list ของข้อความเตือน)
    """
    rows = []
    warnings = []
    expected_total = None

    with pdfplumber.open(file) as pdf:
        for page in pdf.pages:
            text = fix_thai(page.extract_text() or "")

            # ดึงยอดรวม "ยอดรายการขาย" จากแถวท้ายตาราง (รวมจำนวนเงิน ...) ไว้ตรวจสอบ
            m = re.search(r"รวมจำนวนเงิน\s+([\d,]+\.\d{2})", text)
            if m:
                expected_total = parse_num(m.group(1))

            for line in text.split("\n"):
                line = line.strip()
                m = re.match(r"^(\d{2}/\d{2}/\d{4})\s+(.+)$", line)
                if not m:
                    continue
                date_str, rest = m.groups()
                nums = re.findall(r"-?[\d,]+\.\d{2}", rest)
                if not nums:
                    continue
                # แปลงวันที่ dd/mm/yyyy (พ.ศ. ปฏิทินสากลตามที่ระบุในรายงาน) เป็น yyyy-mm-dd
                d, mth, y = date_str.split("/")
                iso_date = f"{y}-{mth}-{d}"
                rows.append({
                    "วันที่ทำรายการ": iso_date,
                    "ยอดรายการขาย": parse_num(nums[0]),
                })

            page.flush_cache()  # ป้องกันหน่วยความจำสะสมเมื่อไฟล์มีหลายหน้า

    df = pd.DataFrame(rows)

    if not df.empty and expected_total is not None:
        actual = df["ยอดรายการขาย"].sum(skipna=True)
        if abs(actual - expected_total) > 1:
            warnings.append(
                f"ผลรวมคอลัมน์ 'ยอดรายการขาย' = {actual:,.2f} แต่ยอดสรุปในรายงานระบุ "
                f"{expected_total:,.2f} (ต่างกัน {actual - expected_total:,.2f}) — กรุณาตรวจสอบข้อมูลก่อนใช้งาน"
            )

    return df, warnings


def _is_line_item_table_header(header_row):
    """เช็คว่าตารางนี้ใช่ตาราง 'รายการค่าใช้จ่าย' หรือไม่ โดยดูจากหัวตาราง
    ต้องมีทั้งคอลัมน์รายการ (รายการ/Description) และคอลัมน์จำนวนเงิน (จำนวนเงิน/Amount)"""
    joined = " ".join((c or "") for c in header_row)
    has_desc = ("รายการ" in joined) or ("Description" in joined)
    has_amount = ("จำนวนเงิน" in joined) or ("Amount" in joined)
    return has_desc and has_amount


def _extract_line_items(data_rows):
    """แยกแถว 'รายการจริง' ออกจากแถวว่าง/แถวสรุปท้ายตาราง (เช่น 'มูลค่าก่อนภาษีมูลค่าเพิ่ม',
    'Total', '7% (VAT)') โดยอาศัยกฎที่ใช้ได้ทั้งใบ Shopee (5 คอลัมน์) และ Lazada (3 คอลัมน์)
    โดยไม่ต้องเขียนแยกกัน: แถวรายการจริงจะขึ้นต้นด้วยเลขลำดับ (ลำดับ/No.) เสมอ ส่วนแถวว่าง
    และแถวสรุปจะไม่ขึ้นต้นด้วยตัวเลข จากนั้นดึง "รายการ" จากเซลล์ข้อความตัวแรกที่ไม่ว่าง
    ถัดจากลำดับ และ "จำนวนเงิน" จากเซลล์ตัวเลขที่อยู่ขวาสุดของแถว (คอลัมน์สุดท้ายเสมอ
    ไม่ว่าตารางจะมีกี่คอลัมน์)"""
    items = []
    for row in data_rows:
        if not row:
            continue
        cells = [c.strip() if isinstance(c, str) else c for c in row]
        first = cells[0]
        if not first or not str(first).strip().isdigit():
            continue  # ไม่ใช่แถวรายการ (แถวว่าง หรือแถวสรุปที่คอลัมน์แรกเป็นข้อความ/None)
        desc = None
        for c in cells[1:-1]:
            if c and str(c).strip():
                desc = str(c).strip()
                break
        if desc is None:
            continue
        amount = None
        for c in reversed(cells[1:]):
            if c and str(c).strip():
                amount = parse_num(str(c).strip())
                break
        if amount is None:
            continue
        items.append({"ลำดับรายการ": str(first).strip(), "รายการ": desc, "จำนวนเงิน": amount})
    return items


def get_expense_line_items(page):
    """หาตาราง 'รายการค่าใช้จ่าย' ในหน้า PDF แล้วดึงรายการย่อยทุกแถวออกมา
    คืนค่า list ว่างถ้าไม่พบตารางแบบนี้ในหน้านั้น (เช่น เอกสารที่ไม่มีตารางรายการ)"""
    try:
        tables = page.find_tables()
    except Exception:
        return []
    for t in tables:
        try:
            rows = t.extract()
        except Exception:
            continue
        if not rows:
            continue
        if _is_line_item_table_header(rows[0]):
            return _extract_line_items(rows[1:])
    return []


def get_lazada_expenses_data(files):
    """
    ดึงข้อมูลจากใบเสร็จ/ใบกำกับภาษี/Credit Note ค่าใช้จ่ายของ Lazada (ไฟล์ PDF หลายหน้า
    แต่ละหน้า = 1 เอกสาร) ดัดแปลงจากสคริปต์ 'Lazada Expenses PDF File read.py' เดิม
    ให้ทำงานกับไฟล์ที่อัปโหลดผ่านเว็บได้ (จากเดิมที่อ่านจากพาธไฟล์ในเครื่อง)

    ดึงรายการย่อยในตาราง 'Code/Descriptions' ของแต่ละใบด้วย (ไม่ใช่แค่ยอดรวม) เพราะแต่ละใบ
    มีรายการไม่เท่ากัน (เช่น Payment Fee, Premium Package, Commission ฯลฯ) จึงคืนค่าเป็น
    ตารางแบบยาว (1 แถว = 1 รายการย่อยของ 1 ใบ) แทนที่จะยัดทุกรายการเป็นคอลัมน์คงที่

    คืนค่า DataFrame คอลัมน์: ไฟล์, Page, Company, Document Type, Document No., Date,
    ลำดับรายการ, รายการ, จำนวนเงิน, ยอดรวมใบ (รวม VAT)
    """
    data_list = []
    for file in files:
        try:
            with pdfplumber.open(file) as pdf:
                for idx, page in enumerate(pdf.pages):
                    text = page.extract_text()
                    if not text:
                        continue
                    lines = [line.strip() for line in text.split("\n") if line.strip()]

                    company_name = "Lazada"
                    doc_type = "Unknown Type"
                    doc_no = "Unknown"
                    doc_date = "Unknown"
                    total_amount = "Unknown"

                    if "Lazada Express" in text or "ลาซาด้า เอ็กซ์เพรส" in text:
                        company_name = "Lazada Express"

                    if "CREDIT NOTE" in text:
                        doc_type = "Credit Note"
                    elif "Shipping Fee Receipt" in text:
                        doc_type = "Shipping Fee"
                    elif "TAX INVOICE" in text:
                        doc_type = "Tax Invoice"

                    for line in lines:
                        if "Credit Note:" in line:
                            m = re.search(r"Credit Note:\s*([A-Za-z0-9\-]+)", line, re.IGNORECASE)
                            if m:
                                doc_no = m.group(1)
                        elif "Invoice No.:" in line:
                            m = re.search(r"Invoice No\.:\s*([A-Za-z0-9\-]+)", line, re.IGNORECASE)
                            if m:
                                doc_no = m.group(1)

                        if "Invoice Date:" in line:
                            m = re.search(r"Invoice Date:\s*([\d\-]+)", line, re.IGNORECASE)
                            if m:
                                doc_date = m.group(1)
                        elif "Date:" in line and "Digitally" not in line:
                            m = re.search(r"Date:\s*([\d\-]+)", line, re.IGNORECASE)
                            if m:
                                doc_date = m.group(1)

                        if "Total (Including Tax)" in line:
                            m = re.search(r"([\d,]+\.\d{2})", line)
                            if m:
                                total_amount = m.group(1)
                        elif "Net Total Shipping Fee" in line:
                            m = re.search(r"([\d,]+\.\d{2})", line)
                            if m:
                                total_amount = m.group(1)

                    if total_amount == "Unknown":
                        all_amounts = []
                        for line in lines:
                            found = re.findall(r"([\d,]+\.\d{2})", line)
                            if found and "7%" not in line and "3%" not in line and "1%" not in line:
                                all_amounts.extend(found)
                        if all_amounts:
                            total_amount = all_amounts[-1]

                    total_amount = parse_num(total_amount) if total_amount != "Unknown" else None

                    items = get_expense_line_items(page)
                    if not items:
                        # ไม่พบตารางรายการ (เช่น รูปแบบเอกสารที่ไม่มีตาราง) -> ใช้ยอดรวมทั้งใบแทน
                        # เพื่อไม่ให้เอกสารนี้หายไปจากรายงานเงียบๆ
                        items = [{
                            "ลำดับรายการ": "",
                            "รายการ": "ไม่สามารถแยกรายการได้ (ใช้ยอดรวมทั้งใบแทน)",
                            "จำนวนเงิน": total_amount,
                        }]

                    for item in items:
                        data_list.append({
                            "ไฟล์": getattr(file, "name", ""),
                            "Page": idx + 1,
                            "Company": company_name,
                            "Document Type": doc_type,
                            "Document No.": doc_no,
                            "Date": doc_date,
                            "ลำดับรายการ": item["ลำดับรายการ"],
                            "รายการ": item["รายการ"],
                            "จำนวนเงิน": item["จำนวนเงิน"],
                            "ยอดรวมใบ (รวม VAT)": total_amount,
                        })

                    page.flush_cache()  # ป้องกันหน่วยความจำสะสมเมื่อไฟล์มีหลายหน้า
        except Exception as e:
            data_list.append({
                "ไฟล์": getattr(file, "name", ""),
                "Page": None,
                "Company": "Lazada",
                "Document Type": f"อ่านไฟล์นี้ไม่สำเร็จ: {e}",
                "Document No.": "Unknown",
                "Date": "Unknown",
                "ลำดับรายการ": "",
                "รายการ": "",
                "จำนวนเงิน": None,
                "ยอดรวมใบ (รวม VAT)": None,
            })

    return pd.DataFrame(data_list)


def get_shopee_expenses_data(files):
    """
    ดึงข้อมูลจากใบเสร็จ/ใบกำกับภาษีค่าใช้จ่ายของ Shopee/SPX Express (ไฟล์ PDF หลายหน้า
    แต่ละหน้า = 1 เอกสาร) ดัดแปลงจากสคริปต์ 'Shoppee Expenses PDF File read.py' เดิม
    ให้ทำงานกับไฟล์ที่อัปโหลดผ่านเว็บได้ (จากเดิมที่อ่านจากพาธไฟล์ในเครื่อง)

    ดึงรายการย่อยในตาราง 'รายการ/Description' ของแต่ละใบด้วย (ไม่ใช่แค่ยอดรวม) เพราะแต่ละใบ
    มีรายการไม่เท่ากัน (เช่น Commission fee, Transaction fee ฯลฯ) จึงคืนค่าเป็นตารางแบบยาว
    (1 แถว = 1 รายการย่อยของ 1 ใบ) แทนที่จะยัดทุกรายการเป็นคอลัมน์คงที่

    คืนค่า DataFrame คอลัมน์: ไฟล์, Page, Company, Document Type, Document No., Date,
    ลำดับรายการ, รายการ, จำนวนเงิน, ยอดรวมใบ (รวม VAT)
    """
    data_list = []
    for file in files:
        try:
            with pdfplumber.open(file) as pdf:
                for idx, page in enumerate(pdf.pages):
                    text = page.extract_text()
                    if not text:
                        continue
                    lines = [line.strip() for line in text.split("\n") if line.strip()]

                    shopee = "Shopee" in text or "Receipt/Tax Invoice" in text
                    spx = "SPX Express" in text or ("Receipt" in text and not shopee)

                    total_amount = "Unknown"
                    doc_no = "Unknown"
                    doc_date = "Unknown"

                    for i, line in enumerate(lines):
                        if ("เลขที่" in line or "No." in line) and re.search(r"[A-Z]{3,}", line):
                            top_match = re.search(r"([A-Z0-9\-]{10,})", line)
                            if top_match:
                                top_no = top_match.group(1)
                                bottom_no = ""
                                if i + 1 < len(lines):
                                    next_line = lines[i + 1]
                                    bottom_match = re.search(r"([0-9]{4,}\-[0-9]{4,})", next_line)
                                    if not bottom_match:
                                        bottom_match = re.search(r"([0-9\-]{6,15})", next_line)
                                    if bottom_match:
                                        bottom_no = bottom_match.group(1)
                                doc_no = f"{top_no} / {bottom_no}" if bottom_no else top_no

                        if "วันที่" in line or "Date" in line:
                            m = re.search(r"(\d{2}/\d{2}/\d{4})", line)
                            if m:
                                doc_date = m.group(1)

                    shopee_match = re.search(r"Included VAT\)?\s*([\d,]+\.\d{2})", text, re.IGNORECASE)
                    if not shopee_match:
                        shopee_match = re.search(
                            r"Total Value of Services \(Included VAT\)\s*([\d,]+\.\d{2})", text, re.IGNORECASE
                        )

                    spx_match = re.search(r"Total amount\s*([\d,]+\.\d{2})", text, re.IGNORECASE)
                    if not spx_match:
                        spx_match = re.search(
                            r"จำนวนเงินรวม/\s*Total\s*amount\s*([\d,]+\.\d{2})", text, re.IGNORECASE
                        )

                    if shopee:
                        company_name = "Shopee"
                        doc_type = "Tax Invoice"
                        if shopee_match:
                            total_amount = shopee_match.group(1)
                    elif spx:
                        company_name = "SPX Express"
                        doc_type = "Shipping Fee"
                        if spx_match:
                            total_amount = spx_match.group(1)
                    else:
                        company_name = "Unknown"
                        doc_type = "Unknown Type"
                        total_match = re.search(r"(?:Total|รวม)\s*([\d,]+\.\d{2})", text, re.IGNORECASE)
                        if total_match:
                            total_amount = total_match.group(1)

                    total_amount = parse_num(total_amount) if total_amount != "Unknown" else None

                    items = get_expense_line_items(page)
                    if not items:
                        # ไม่พบตารางรายการ (เช่น รูปแบบเอกสารที่ไม่มีตาราง) -> ใช้ยอดรวมทั้งใบแทน
                        # เพื่อไม่ให้เอกสารนี้หายไปจากรายงานเงียบๆ
                        items = [{
                            "ลำดับรายการ": "",
                            "รายการ": "ไม่สามารถแยกรายการได้ (ใช้ยอดรวมทั้งใบแทน)",
                            "จำนวนเงิน": total_amount,
                        }]

                    for item in items:
                        data_list.append({
                            "ไฟล์": getattr(file, "name", ""),
                            "Page": idx + 1,
                            "Company": company_name,
                            "Document Type": doc_type,
                            "Document No.": doc_no,
                            "Date": doc_date,
                            "ลำดับรายการ": item["ลำดับรายการ"],
                            "รายการ": item["รายการ"],
                            "จำนวนเงิน": item["จำนวนเงิน"],
                            "ยอดรวมใบ (รวม VAT)": total_amount,
                        })

                    page.flush_cache()  # ป้องกันหน่วยความจำสะสมเมื่อไฟล์มีหลายหน้า
        except Exception as e:
            data_list.append({
                "ไฟล์": getattr(file, "name", ""),
                "Page": None,
                "Company": "Shopee/SPX",
                "Document Type": f"อ่านไฟล์นี้ไม่สำเร็จ: {e}",
                "Document No.": "Unknown",
                "Date": "Unknown",
                "ลำดับรายการ": "",
                "รายการ": "",
                "จำนวนเงิน": None,
                "ยอดรวมใบ (รวม VAT)": None,
            })

    return pd.DataFrame(data_list)


_TTK_AMOUNT_RE = re.compile(r"^-?฿?-?[\d,]+\.\d{2}$")
_TTK_SUMMARY_WORDS = {"discount", "subtotal", "original", "correct", "different", "total"}


def _ttk_to_float(s):
    """แปลงข้อความเงินแบบ TikTok เช่น '฿8,999.53' หรือ '-฿0.00' เป็น float"""
    return parse_num(s.replace("฿", ""))


def _ttk_cluster_by_top(items, tol=2.5):
    """จัดกลุ่มคำ/ตัวเลขที่อยู่ระดับความสูง (top) ใกล้กันให้เป็นบรรทัดเดียวกัน"""
    groups = []
    for it in sorted(items, key=lambda w: (w["top"], w["x0"])):
        if groups and abs(it["top"] - groups[-1][0]["top"]) <= tol:
            groups[-1].append(it)
        else:
            groups.append([it])
    return groups


def _ttk_find_total(words):
    """หายอดรวมทั้งใบ (Total amount) จากพิกัดคำ
    ใบ TikTok พิมพ์ตัวเลขสูงกว่าชื่อรายการประมาณ 4 จุด extract_text() จึงมักแยกเป็นคนละบรรทัด
    และตัวเลขยอดรวมไปอยู่ 'ก่อน' คำว่า Total amount ทำให้ regex ที่มองหาตัวเลข 'หลัง' ข้อความไม่เจอ
    จึงจับคู่ด้วยตำแหน่ง (y ใกล้กัน และอยู่ทางขวาของป้าย) แทน"""
    for i in range(len(words) - 1):
        w, nxt = words[i], words[i + 1]
        if w["text"].lower() != "total" or not nxt["text"].lower().startswith("amount"):
            continue  # ข้าม 'Total VAT 7%' ฯลฯ  (ใช้ startswith เพราะบางใบเป็น 'amount（including')
        if abs(nxt["top"] - w["top"]) > 3:
            continue
        best = None
        for a in words:
            if _TTK_AMOUNT_RE.match(a["text"]) and a["x0"] >= nxt["x1"]:
                d = abs(a["top"] - w["top"])
                if d <= 8 and (best is None or d < best[0]):
                    best = (d, a)
        if best:
            return _ttk_to_float(best[1]["text"])
    return None


def _ttk_header_kind(text):
    t = text.lower()
    if "excluding" in t:
        return "ex"
    if "including" in t:
        return "inc"
    if "tax" in t:
        return "vat"
    if "note" in t:
        return "note"
    if "description" in t:
        return "desc"
    if "amount" in t:
        return "inc"  # ใบที่มีคอลัมน์เดียว (เช่น ค่าขนส่ง: 'Amount in THB') ถือเป็นจำนวนเงินของรายการ
    return None


def get_tiktok_line_items(page, words):
    """ดึงรายการย่อยในตารางของใบ TikTok ด้วยพิกัดคำ (ไม่ใช่ find_tables().extract())
    เพราะตารางของ TikTok มีเส้นเฉพาะแถวหัวตาราง ส่วนเนื้อหาไม่มีเส้น และชื่อรายการ/ตัวเลข
    ถูกพิมพ์สูงต่ำไม่เท่ากัน (ต่างกัน ~4 จุด) จึงต้องจับคู่ด้วยตำแหน่งแนวตั้งที่ใกล้ที่สุด

    ขอบเขตคอลัมน์และชื่อคอลัมน์อ่านจากแถวหัวตาราง จึงรองรับทั้งใบ 3 ตัวเลข (ก่อน VAT / VAT / รวม VAT)
    และใบค่าขนส่งที่มีตัวเลขคอลัมน์เดียว คืน list ว่างถ้าหาตารางไม่เจอ"""
    try:
        tables = page.find_tables()
    except Exception:
        return []
    table = None
    for t in tables:
        try:
            first = t.extract()[0]
        except Exception:
            continue
        if first and any("Description" in (c or "") for c in first):
            table = t
            break
    if table is None:
        return []

    hdr = table.rows[0]
    hx0, htop, hx1, hbottom = hdr.bbox
    cols = []  # (x0, x1, kind)
    for cell in hdr.cells:
        if not cell:
            continue
        cx0, ctop, cx1, cbottom = cell
        txt = " ".join(
            w["text"] for w in sorted(words, key=lambda w: (w["top"], w["x0"]))
            if cx0 <= (w["x0"] + w["x1"]) / 2 <= cx1 and htop <= w["top"] <= hbottom
        )
        cols.append((cx0, cx1, _ttk_header_kind(txt)))
    desc_cols = [c for c in cols if c[2] == "desc"]
    if not desc_cols:
        return []
    label_x_max = desc_cols[0][1]

    # แถวสรุปท้ายตาราง (Discount/Subtotal/Total...) อยู่ฝั่งขวา ใช้เป็นเส้นหยุดการอ่านรายการ
    stops = [
        w["top"] for w in words
        if w["top"] > hbottom and w["x0"] >= label_x_max and w["text"].lower() in _TTK_SUMMARY_WORDS
    ]
    stop_top = min(stops) if stops else page.height

    body = [w for w in words if hbottom < w["top"] < stop_top]
    label_lines = []
    for g in _ttk_cluster_by_top([w for w in body if w["x0"] < label_x_max]):
        g = sorted(g, key=lambda w: w["x0"])
        label_lines.append({
            "top": g[0]["top"], "x0": g[0]["x0"], "text": " ".join(w["text"] for w in g), "used": False,
        })

    amount_words = [w for w in body if w["x0"] >= label_x_max and _TTK_AMOUNT_RE.match(w["text"])]
    note_words = [w for w in body if w["x0"] >= label_x_max and not _TTK_AMOUNT_RE.match(w["text"])]

    items = []
    for g in _ttk_cluster_by_top(amount_words):
        row_top = g[0]["top"]
        cand = [l for l in label_lines if not l["used"] and abs(l["top"] - row_top) <= 10]
        if not cand:
            continue
        label = min(cand, key=lambda l: abs(l["top"] - row_top))
        label["used"] = True
        vals = {}
        for w in g:
            mid = (w["x0"] + w["x1"]) / 2
            for cx0, cx1, kind in cols:
                if kind in ("ex", "vat", "inc") and cx0 <= mid <= cx1:
                    vals[kind] = _ttk_to_float(w["text"])
        note_col = next((c for c in cols if c[2] == "note"), None)
        note = ""
        if note_col:
            note = " ".join(
                w["text"] for w in sorted(note_words, key=lambda w: w["x0"])
                if note_col[0] <= (w["x0"] + w["x1"]) / 2 <= note_col[1] and abs(w["top"] - row_top) <= 8
            ).strip(" /")
        items.append({"label": label, "note": note, "vals": vals})

    result = []
    for n, it in enumerate(sorted(items, key=lambda i: i["label"]["top"]), start=1):
        lab = it["label"]
        # หมวด = บรรทัดหัวข้อที่ไม่มีตัวเลข อยู่เหนือรายการ และเยื้องซ้ายกว่ารายการ (เช่น Platform Service Fee)
        heads = [l for l in label_lines if not l["used"] and l["top"] < lab["top"] and l["x0"] < lab["x0"] - 1]
        result.append({
            "ลำดับรายการ": n,
            "หมวด": heads[-1]["text"] if heads else "",
            "รายการ": lab["text"],
            "หมายเหตุ": it["note"],
            "ก่อน VAT": it["vals"].get("ex"),
            "VAT": it["vals"].get("vat"),
            "จำนวนเงิน": it["vals"].get("inc"),
        })
    return result


def get_tiktok_expenses_data(files):
    """
    ดึงข้อมูลจากใบเสร็จ/ใบกำกับภาษีค่าใช้จ่ายฝั่ง TikTok Shop (ไฟล์ PDF หลายหน้า
    แต่ละหน้า = 1 เอกสาร) เอกสารมีหลายรูปแบบย่อย เช่น ค่าขนส่ง (Thai Happy Logistics),
    ค่าธรรมเนียม Affiliate (TikTok Pte. Ltd.), ค่าคอมมิชชั่นครีเอเตอร์ (Creator name)
    จึงต้องดึง "เวนเดอร์" (ชื่อที่อยู่มุมซ้ายบนของเอกสาร) แยกออกมาต่างหาก เพราะแต่ละ
    เอกสารเป็นคนละนิติบุคคล/บุคคลกัน

    ดึงรายการย่อยในตารางของแต่ละใบด้วย คืนค่าเป็นตารางแบบยาว (1 แถว = 1 รายการย่อยของ 1 ใบ)

    คืนค่า DataFrame คอลัมน์: ไฟล์, Page, Company, Vendor, Document Type, Document No., Date,
    ลำดับรายการ, หมวด, รายการ, หมายเหตุ, ก่อน VAT, VAT, จำนวนเงิน, ยอดรวมใบ (รวม VAT), ตรวจยอด
    """
    data_list = []
    for file in files:
        try:
            with pdfplumber.open(file) as pdf:
                for idx, page in enumerate(pdf.pages):
                    text = fix_thai(page.extract_text() or "")
                    if not text:
                        continue

                    # --- เวนเดอร์ (ชื่อมุมซ้ายบนของเอกสาร) ---
                    vendor = "Unknown"
                    m = re.search(r"Creator name:\s*(.+)", text)
                    if m:
                        vendor = m.group(1).strip()
                    else:
                        m = re.search(r"^(.*(?:Ltd\.|Co\., Ltd\.|Pte\. Ltd\.).*)$", text, re.MULTILINE)
                        if m:
                            vendor = m.group(1).strip()

                    # --- ประเภทเอกสาร ---
                    if "Creator commission" in text:
                        doc_type = "Creator Commission"
                    elif "Logistics fee" in text or "Logistics" in text:
                        doc_type = "Logistics Fee"
                    elif "Affiliate Service Fee" in text or "Affiliate commission" in text:
                        doc_type = "Affiliate Service Fee"
                    elif "CREDIT NOTE" in text:
                        doc_type = "Credit Note"
                    elif "TAX INVOICE" in text or "Tax Invoice" in text:
                        doc_type = "Tax Invoice"
                    else:
                        doc_type = "Unknown Type"

                    # --- เลขที่เอกสาร (รองรับทั้ง : ปกติ และ ： แบบเต็มความกว้าง, ไม่สนตัวพิมพ์เล็ก-ใหญ่) ---
                    m = re.search(
                        r"(?:Receipt number|Invoice number|Receipt Number|Credit note number)\s*[:：]\s*([A-Za-z0-9]+)",
                        text,
                        re.IGNORECASE,
                    )
                    doc_no = m.group(1) if m else "Unknown"

                    # --- วันที่เอกสาร ---
                    m = re.search(
                        r"(?:Receipt date|Invoice date|Receipt Date|Credit note date)\s*[:：]\s*([A-Za-z]+\s+\d{1,2},\s*\d{4})",
                        text,
                        re.IGNORECASE,
                    )
                    doc_date = m.group(1) if m else "Unknown"

                    # --- ยอดเงินรวม: ใช้พิกัดคำเป็นหลัก (ดู _ttk_find_total) ถ้าไม่เจอค่อย fallback ไป regex เดิม ---
                    words = page.extract_words()
                    total_amount = _ttk_find_total(words)
                    if total_amount is None:
                        m = re.search(r"Total Amount\D*?([\d,]+\.\d{2})", text, re.IGNORECASE)
                        total_amount = parse_num(m.group(1)) if m else None

                    items = get_tiktok_line_items(page, words)
                    if not items:
                        # ไม่พบตารางรายการ (เช่น รูปแบบเอกสารที่ยังไม่เคยเจอ) -> ใช้ยอดรวมทั้งใบแทน
                        items = [{
                            "ลำดับรายการ": "", "หมวด": "",
                            "รายการ": "ไม่สามารถแยกรายการได้ (ใช้ยอดรวมทั้งใบแทน)",
                            "หมายเหตุ": "", "ก่อน VAT": None, "VAT": None, "จำนวนเงิน": total_amount,
                        }]
                        check = ""
                    else:
                        # ตรวจว่าผลรวมรายการย่อย = ยอดรวมทั้งใบ (กันกรณีอ่านตำแหน่งผิด/ตกหล่น)
                        s = sum(i["จำนวนเงิน"] for i in items if i["จำนวนเงิน"] is not None)
                        check = "" if total_amount is None else ("ตรง" if abs(s - total_amount) < 0.01 else "ไม่ตรง")

                    for item in items:
                        data_list.append({
                            "ไฟล์": getattr(file, "name", ""),
                            "Page": idx + 1,
                            "Company": "TikTok Shop",
                            "Vendor": vendor,
                            "Document Type": doc_type,
                            "Document No.": doc_no,
                            "Date": doc_date,
                            **item,
                            "ยอดรวมใบ (รวม VAT)": total_amount,
                            "ตรวจยอด": check,
                        })

                    page.flush_cache()  # ป้องกันหน่วยความจำสะสมเมื่อไฟล์มีหลายหน้า
        except Exception as e:
            data_list.append({
                "ไฟล์": getattr(file, "name", ""),
                "Page": None,
                "Company": "TikTok Shop",
                "Document Type": f"อ่านไฟล์นี้ไม่สำเร็จ: {e}",
                "Document No.": "Unknown",
                "Date": "Unknown",
                "ลำดับรายการ": "", "หมวด": "", "รายการ": "", "หมายเหตุ": "",
                "ก่อน VAT": None, "VAT": None, "จำนวนเงิน": None,
                "ยอดรวมใบ (รวม VAT)": None, "ตรวจยอด": "",
            })

    return pd.DataFrame(data_list)


# ---------------------------------------------------------------------------
# หน้าตาเว็บ
# ---------------------------------------------------------------------------
st.set_page_config(page_title="สรุปรายได้/ค่าใช้จ่าย", page_icon="📊", layout="wide")

st.title("📊 E-Commerce Summarize")


def render_shopee_income():
    st.write("อัปโหลดไฟล์ PDF รายงาน Shopee เพื่อคำนวณยอดสุทธิ")
    uploaded_file = st.file_uploader("เลือกไฟล์ PDF ของ Shopee", type=["pdf"], key="shopee_uploader")
    if uploaded_file is None:
        return
    with st.spinner("กำลังอ่านไฟล์..."):
        df, warnings = get_shopee_data(uploaded_file)
    if df.empty:
        st.error(
            "ไม่สามารถดึงข้อมูลจากไฟล์นี้ได้ กรุณาตรวจสอบว่าเป็นไฟล์รายงานการเงิน Shopee "
            "ที่มีตาราง 'รายละเอียดการโอนเงิน' หรือไม่"
        )
        return
    df["ยอดสุทธิ"] = (df["ราคาสินค้า"] - df["ยอดคืนเงิน"].abs()) + df["เงินสนับสนุน"]
    for w in warnings:
        st.warning(w)
    if not warnings:
        st.success(f"ดึงข้อมูลสำเร็จ {len(df)} แถว และผลรวมตรงกับยอดสรุปในรายงาน ✅")
    st.write("ตัวอย่างข้อมูลที่ดึงได้:")
    st.dataframe(df)
    output = io.BytesIO()
    with pd.ExcelWriter(output, engine="xlsxwriter") as writer:
        df.to_excel(writer, index=False, sheet_name="Shopee")
    st.download_button(
        label="📥 ดาวน์โหลดไฟล์ Excel", data=output.getvalue(),
        file_name="สรุปรายได้_Shopee.xlsx", mime="application/vnd.ms-excel", key="shopee_download",
    )


def render_lazada_income():
    st.write("อัปโหลดไฟล์ PDF รายงาน Lazada เพื่อดึงวันที่และยอดรายการขาย")
    uploaded_file_lzd = st.file_uploader("เลือกไฟล์ PDF ของ Lazada", type=["pdf"], key="lazada_uploader")
    if uploaded_file_lzd is None:
        return
    with st.spinner("กำลังอ่านไฟล์..."):
        df_lzd, warnings_lzd = get_lazada_data(uploaded_file_lzd)
    if df_lzd.empty:
        st.error(
            "ไม่สามารถดึงข้อมูลจากไฟล์นี้ได้ กรุณาตรวจสอบว่าเป็นไฟล์รายงานการเงิน Lazada "
            "ที่มีตาราง 'รายละเอียดธุรกรรม' หรือไม่"
        )
        return
    for w in warnings_lzd:
        st.warning(w)
    if not warnings_lzd:
        st.success(f"ดึงข้อมูลสำเร็จ {len(df_lzd)} แถว และผลรวมตรงกับยอดสรุปในรายงาน ✅")
    st.write("ตัวอย่างข้อมูลที่ดึงได้:")
    st.dataframe(df_lzd)
    output_lzd = io.BytesIO()
    with pd.ExcelWriter(output_lzd, engine="xlsxwriter") as writer:
        df_lzd.to_excel(writer, index=False, sheet_name="Lazada")
    st.download_button(
        label="📥 ดาวน์โหลดไฟล์ Excel", data=output_lzd.getvalue(),
        file_name="สรุปรายได้_Lazada.xlsx", mime="application/vnd.ms-excel", key="lazada_download",
    )


def render_lazada_expense():
    st.write("อัปโหลดไฟล์ PDF ใบเสร็จ/ใบกำกับภาษี/Credit Note ค่าใช้จ่ายของ Lazada (อัปโหลดได้หลายไฟล์ แต่ละหน้าถือเป็น 1 เอกสาร)")
    files_lzd_exp = st.file_uploader(
        "เลือกไฟล์ PDF ค่าใช้จ่าย Lazada", type=["pdf"], accept_multiple_files=True, key="lzd_exp_uploader"
    )
    if not files_lzd_exp:
        return
    with st.spinner("กำลังอ่านไฟล์..."):
        df_lzd_exp = get_lazada_expenses_data(files_lzd_exp)
    if df_lzd_exp.empty:
        st.error("ไม่สามารถดึงข้อมูลจากไฟล์ที่อัปโหลดได้")
        return
    st.success(f"ดึงข้อมูลสำเร็จ {len(df_lzd_exp)} รายการ")
    st.write("ตัวอย่างข้อมูลที่ดึงได้:")
    st.dataframe(df_lzd_exp)
    output_lzd_exp = io.BytesIO()
    with pd.ExcelWriter(output_lzd_exp, engine="xlsxwriter") as writer:
        df_lzd_exp.to_excel(writer, index=False, sheet_name="Lazada Expenses")
    st.download_button(
        label="📥 ดาวน์โหลดไฟล์ Excel", data=output_lzd_exp.getvalue(),
        file_name="ค่าใช้จ่าย_Lazada.xlsx", mime="application/vnd.ms-excel", key="lzd_exp_download",
    )


def render_shopee_expense():
    st.write("อัปโหลดไฟล์ PDF ใบเสร็จ/ใบกำกับภาษีค่าใช้จ่ายของ Shopee/SPX Express (อัปโหลดได้หลายไฟล์ แต่ละหน้าถือเป็น 1 เอกสาร)")
    files_shp_exp = st.file_uploader(
        "เลือกไฟล์ PDF ค่าใช้จ่าย Shopee/SPX", type=["pdf"], accept_multiple_files=True, key="shp_exp_uploader"
    )
    if not files_shp_exp:
        return
    with st.spinner("กำลังอ่านไฟล์..."):
        df_shp_exp = get_shopee_expenses_data(files_shp_exp)
    if df_shp_exp.empty:
        st.error("ไม่สามารถดึงข้อมูลจากไฟล์ที่อัปโหลดได้")
        return
    st.success(f"ดึงข้อมูลสำเร็จ {len(df_shp_exp)} รายการ")
    st.write("ตัวอย่างข้อมูลที่ดึงได้:")
    st.dataframe(df_shp_exp)
    output_shp_exp = io.BytesIO()
    with pd.ExcelWriter(output_shp_exp, engine="xlsxwriter") as writer:
        df_shp_exp.to_excel(writer, index=False, sheet_name="Shopee_SPX Expenses")
    st.download_button(
        label="📥 ดาวน์โหลดไฟล์ Excel", data=output_shp_exp.getvalue(),
        file_name="ค่าใช้จ่าย_Shopee_SPX.xlsx", mime="application/vnd.ms-excel", key="shp_exp_download",
    )


def render_tiktok_expense():
    st.write(
        "อัปโหลดไฟล์ PDF ใบเสร็จ/ใบกำกับภาษีค่าใช้จ่ายฝั่ง TikTok Shop "
        "(ค่าขนส่ง / ค่าธรรมเนียม Affiliate / ค่าคอมมิชชั่นครีเอเตอร์ ฯลฯ — อัปโหลดได้หลายไฟล์ แต่ละหน้าถือเป็น 1 เอกสาร)"
    )
    files_ttk_exp = st.file_uploader(
        "เลือกไฟล์ PDF ค่าใช้จ่าย TikTok", type=["pdf"], accept_multiple_files=True, key="ttk_exp_uploader"
    )
    if not files_ttk_exp:
        return
    with st.spinner("กำลังอ่านไฟล์..."):
        df_ttk_exp = get_tiktok_expenses_data(files_ttk_exp)
    if df_ttk_exp.empty:
        st.error("ไม่สามารถดึงข้อมูลจากไฟล์ที่อัปโหลดได้")
        return
    st.success(f"ดึงข้อมูลสำเร็จ {len(df_ttk_exp)} รายการ")
    st.write("ตัวอย่างข้อมูลที่ดึงได้:")
    st.dataframe(df_ttk_exp)
    output_ttk_exp = io.BytesIO()
    with pd.ExcelWriter(output_ttk_exp, engine="xlsxwriter") as writer:
        df_ttk_exp.to_excel(writer, index=False, sheet_name="TikTok Expenses")
    st.download_button(
        label="📥 ดาวน์โหลดไฟล์ Excel", data=output_ttk_exp.getvalue(),
        file_name="ค่าใช้จ่าย_TikTok.xlsx", mime="application/vnd.ms-excel", key="ttk_exp_download",
    )


# --- แผงเลือกแพลตฟอร์ม: ปุ่ม Streamlit จริง (คลิกได้ชัวร์ 100%) แต่งสีตามธีมแบรนด์ + ยกตัวตอน hover ---
PLATFORMS = {
    "shopee": {"label": "🛍️ Shopee", "color": "#EE4D2D", "tint": "#FDEEEA"},
    "lazada": {"label": "❤️ Lazada", "color": "#1B1F8A", "tint": "#ECEDF7"},
    "tiktok": {"label": "🎵 TikTok", "color": "#111111", "tint": "#FBEAF0"},
}
PLATFORM_KEYS = list(PLATFORMS.keys())

if "platform" not in st.session_state:
    st.session_state.platform = "shopee"
current_platform = st.session_state.platform

theme_css = "<style>"
theme_css += (
    "div[data-testid='stHorizontalBlock'] button{height:88px; border-radius:12px; "
    "font-size:15px; font-weight:600; color:#222 !important; border-width:0 0 3px 0 !important; "
    "border-style:solid !important; transition:transform .15s ease, box-shadow .15s ease;}"
    "div[data-testid='stHorizontalBlock'] button:hover{transform:translateY(-3px); "
    "box-shadow:0 8px 16px rgba(0,0,0,.12);}"
)
for i, key in enumerate(PLATFORM_KEYS, start=1):
    p = PLATFORMS[key]
    active = key == current_platform
    border = p["color"] if active else "transparent"
    theme_css += (
        f"div[data-testid='stHorizontalBlock'] > div:nth-of-type({i}) button{{"
        f"background:{p['tint']} !important; border-color:{border} !important;}}"
    )
theme_css += "</style>"
st.markdown(theme_css, unsafe_allow_html=True)

col_ratio = [2 if k == current_platform else 1 for k in PLATFORM_KEYS]
cols = st.columns(col_ratio)
for col, key in zip(cols, PLATFORM_KEYS):
    with col:
        if st.button(PLATFORMS[key]["label"], key=f"platform_btn_{key}", use_container_width=True):
            st.session_state.platform = key
            st.rerun()


def section_toggle(key_prefix, options):
    state_key = f"{key_prefix}_section"
    if state_key not in st.session_state:
        st.session_state[state_key] = options[0]
    btn_cols = st.columns(len(options))
    for c, opt in zip(btn_cols, options):
        with c:
            btn_type = "primary" if opt == st.session_state[state_key] else "secondary"
            if st.button(opt, key=f"{key_prefix}_btn_{opt}", use_container_width=True, type=btn_type):
                st.session_state[state_key] = opt
                st.rerun()
    return st.session_state[state_key]


if current_platform == "shopee":
    section = section_toggle("shopee", ["รายรับ", "ค่าใช้จ่าย (Shopee/SPX)"])
    _ = render_shopee_income() if section == "รายรับ" else render_shopee_expense()
elif current_platform == "lazada":
    section = section_toggle("lazada", ["รายรับ", "ค่าใช้จ่าย"])
    _ = render_lazada_income() if section == "รายรับ" else render_lazada_expense()
else:
    _ = render_tiktok_expense()
