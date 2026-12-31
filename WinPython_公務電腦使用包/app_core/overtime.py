"""唯讀超勤核對。日號從 1 起算，保留兩列原文。"""
from collections import Counter
from dataclasses import dataclass, field
import re


@dataclass
class Person:
    name: str
    role: str
    top: list
    lower: list
    number: str = ""
    plan: dict = field(default_factory=dict)
    details: dict = field(default_factory=dict)
    stats: dict = field(default_factory=dict)
    approvals: dict = field(default_factory=dict)
    moves: list = field(default_factory=list)
    warnings: list = field(default_factory=list)
    workdays: int | None = None
    rest_total: int | None = None
    rest_changes: list = field(default_factory=list)
    rest_sheet: list = field(default_factory=list)
    hourly_leave: dict = field(default_factory=dict)
    duty_slots: dict = field(default_factory=dict)
    public_leave: dict = field(default_factory=dict)
    notices: dict = field(default_factory=dict)
    duty_hours: int | float | None = None
    overtime_hours: int | float | None = None
    basic_hours: int | None = None
    attendance_checked: dict = field(default_factory=dict)


def rest_time_fields(fields):
    """Separate the optional trailing memo without shifting empty time cells."""
    # Preserve ambiguous extra numbers or dates for the strict parser to reject.
    if len(fields) in (5,7) and re.search(r"[A-Za-z\u3400-\u9fff]", fields[-1]):
        if not re.fullmatch(r"[0-9\s年月日號時點小分秒./:：-]+", fields[-1]):
            return fields[:-1]
    return fields


def defaults(year):
    new = year >= 116
    return dict(member=2, officer=4 if new else 2, extra=0 if new else 2,
                monthly=3 if new else 2)


def hours(text, symbol):
    return sum(int(n) for n in re.findall(symbol + r"(\d+)", text))


def classify(total, stats, approvals):
    if approvals:
        if sum(h for h, _ in approvals) != total or any(
                h <= 0 or use not in ("補休", "超勤加班費") for h, use in approvals):
            return "核准單時數或用途待核"
        return "本人核准 " + "、".join(f"{use}{h}小時" for h, use in approvals)
    if len(stats) != 1 or stats[0][0] != total or not total:
        return "統計缺列或不符，待查本人單"
    paid = stats[0][1]
    if paid not in (0, total):
        return "部分報支或異常，待查本人單"
    return "統計暫列 " + ("超勤加班費" if paid else "補休") + f"{total}小時"


def rotation_rest_error(cell):
    return bool(re.search("[○⊙]", cell) and re.search(r"休\s*\d+", cell))


def hourly_kind(top, lower):
    match = re.match(r"\s*(補|△|請)\s*[1-9]\d*", top) or re.match(r"\s*(補|△|請)\s*[1-9]\d*", lower)
    if match:
        return "補" if match[1]=="補" else "△"


def departure(p, d):
    top, lower = p.top[d-1], p.lower[d-1]
    match = re.fullmatch(r"\s*([補△請])(\d+)\s*休(\d+)\s*", top)
    if not match or not int(match[3]):
        code="".join(top.split()).replace("請","△")
        if not re.fullmatch(r"(?:[補△休]\d+)+",code) or "休" not in code or not re.search("[補△]",code):
            return None
        # A mixed hourly day must never supply ordinary repayment capacity.
        return "小時假核准時段待核"
    kind, n, rest = match[1], int(match[2]), int(match[3])
    start, end = 32-rest-n, 32-rest
    if not 8 < start < end < 32:
        return "小時假與休息時數待核"
    label = "補" if kind=="補" else "[△請]"
    if not re.fullmatch(fr"(?:{label}\d*\s*)+", lower.strip()):
        return "小時假假別待核"
    amounts = [int(h) for h in re.findall(r"\d+",lower)]
    if amounts and sum(amounts)!=n:
        return "小時假差勤時數不符"
    if p.hourly_leave.get(d):
        durations = []
        cursor = start
        for span in p.hourly_leave[d]:
            pair = re.fullmatch(r"(\d\d)-(\d\d)",span)
            if not pair or int(pair[1])!=cursor%24:
                return "小時假核准時段不符"
            durations.append((int(pair[2])-cursor)%24)
            cursor += durations[-1]
        if cursor!=end or (len(amounts)>1 and sorted(amounts)!=sorted(durations)):
            return "小時假核准時段不符"
    details = [(k,t.replace("–","-").replace(":00",""),str(h)) for k,t,h,*_ in p.details.get(d,[])]
    need = [("補休" if kind=="補" else "請休",f"{start%24:02}-{end%24:02}",str(n)),
            ("休息",f"{end%24:02}-08",str(rest))]
    if sorted(details)!=sorted(need):
        return "小時假與登打明細待核"
    if p.duty_slots.get(d)!=list(range(8,start)) or p.plan.get(d):
        return "小時假與 Excel 服勤時段待核"
    return ""


def rest_days(p, rule):
    duty = rule["member"] if p.role == "隊員" else rule["officer"]
    gaps, capacity, notes = {}, {}, {}
    for d, cell in enumerate(p.top, 1):
        whole = cell.strip().removeprefix("連").replace("\ufe0f","")
        if whole in ("補","△","公","消","喪","❤") and whole==p.lower[d-1].strip().replace("\ufe0f",""):
            continue
        if rotation_rest_error(cell):
            notes[d] = "登打錯誤：輪休日不可登記休息，不列入遞補"
            continue
        # Confirmed training and an hourly leave ending in overnight rest are special duty days.
        refs = p.notices.get(d,[])
        if refs and all(r.get("state")=="符合" for r in refs) and not re.search(r"休\s*0",cell):
            continue
        check = departure(p,d)
        if check is not None:
            if check:
                notes[d] = check
            continue
        plan = p.plan.get(d)
        val = hours(cell, "休")
        simple = re.fullmatch(r"(?:休\d+\s*)+", cell)
        if not simple:
            if "休0" in cell:
                gaps[d] = duty
                notes[d] = "混合假別含休0，缺額待核"
            elif plan or "休" in cell or not cell.strip():
                notes[d] = "空白或混合假別，待核"
            continue
        expected = duty
        if val < expected:
            gaps[d] = expected - val
        elif "休0" in cell:
            notes[d] = "含取消時段，須核對原排"
        if val > duty and plan is not None:
            # A prior month's repayment must never fund another transfer.
            carried = sum(len(r[1]) for r in p.rest_changes if r[0]==d and r[2]=="return")
            capacity[d] = max(0, min(val, plan-carried) - duty)
        if plan is None:
            notes[d] = "無 Excel 原排"
        elif plan != val:
            notes[d] = f"原排{plan}，實登{val}"
    return gaps, capacity, notes


def sheet_credit(p):
    """Bound manual exceptions to paired, confirmed same-month sheet hours."""
    credit = Counter()
    if any(w.startswith("休息異動表") for w in p.warnings):
        return credit
    paid = [r for r in p.rest_changes if r[2]=="paid"]
    for src, amount, why, dest in p.rest_sheet:
        if not dest or dest<=src:
            continue
        for day, span, kind, reason, start, end in p.rest_changes:
            if day!=src or kind!="missed" or reason!=why or not end or len(span)!=amount:
                continue
            match = next((r for r in paid if r[0]==dest and len(r[1])==amount
                          and r[3:]==[why,start,end]),None)
            if match:
                paid.remove(match)
                credit[src,dest] += amount
                break
    # A saved net transfer consumes both matching sheet entries just once.
    counts=Counter(r[0] for r in p.rest_changes)
    for src,dest,h,_ in p.moves:
        if counts[src]!=1 or counts[dest]!=1:
            continue
        for a,via in list(credit):
            if (a==src and src<via<dest and counts[via]==2
                    and credit[src,via]==credit[via,dest]==h
                    and not any(via in move[:2] for move in p.moves)):
                del credit[src,via],credit[via,dest]
                credit[src,dest]=h
                break
    return credit


def audit(p, rule):
    gaps, capacity, notes = rest_days(p, rule)
    used, given = Counter(), Counter()
    lines = []
    manual = Counter()
    for src, dest, h, reason in p.moves:
        manual[src,dest] += h
        used[src] += h
        given[dest] += h
        if (not 1 <= src < dest <= len(p.top) or h <= 0 or used[src] > gaps.get(src, 0)
                or given[dest] > capacity.get(dest, 0)):
            return "遞補無效，請核對原日、補回日與時數", []
        lines.append(f"{src:02}日休息時間因{reason or '原因待補'}延誤，補於{dest:02}日（{h}小時）")
    spare = {d: n - given[d] for d, n in capacity.items()}
    extra = rule["extra"]
    if given and extra and sum(spare.values()) < extra and (manual - sheet_credit(p)):
        return "遞補無效，須保留每月固定加休或補齊排班證據", []
    missing = sum(gaps.values()) - sum(used.values())
    summary = [f"待補 {missing} 小時" if missing else ("已補足" if gaps else "未見一般班缺額")]
    errors = [str(day) for day, cell in enumerate(p.top, 1) if rotation_rest_error(cell)]
    if errors:
        summary.append("登打錯誤，" + "、".join(errors) + " 日輪休含休息")
    count = sum("⊙" in c for c in p.top)
    q = rule["monthly"]
    summary.append(f"⊙ 月輪休 {count}／{q} 天" + (" 待核" if count != q else ""))
    if extra and (p.workdays is None or given) and sum(spare.values()) < extra:
        summary.append("固定加休待核")
    if p.role not in ("隊員", "分隊長", "小隊長", "副分隊長", "副小隊長"):
        summary.append("職稱待核，暫按幹部")
    if p.rest_total is not None and p.rest_total != sum(hours(c, "休") for c in p.top):
        summary.append("休息總時數不符")
    base = rule["member"] if p.role == "隊員" else rule["officer"]
    if p.workdays is not None:
        expected = p.workdays * base + (extra if p.workdays else 0)
        actual = sum(hours(c, "休") for c in p.top if not rotation_rest_error(c))
        summary.append(f"網站上班{p.workdays}日，一般班試算應休{expected}／實登{actual}小時")
        if errors:
            summary[-1] = summary[-1].replace("實登", "可計")
        if actual < expected:
            summary.append("總時數不足，請核對假別")
    if not p.plan:
        summary.append("無原排，未驗證遞補，請確認值班台當月勤務表")
    for d, gap in gaps.items():
        if used[d] == gap:
            continue
        options = [str(k) for k, h in spare.items() if k > d and h and
                   sum(spare.values()) > extra]
        lines.append(f"{d:02}日尚缺{gap-used[d]}小時，候選日 " + ("、".join(options) or "無"))
    if len(notes) > len(errors):
        summary.append("排班差異或特殊日請核對")
    return "　".join(summary), lines


def stop_hours(p, day):
    return hours(p.lower[day-1], "停") or hours(p.top[day-1], "停")


def pending_days(p):
    pending = set()
    for day in range(1, len(p.top)+1):
        total = stop_hours(p, day)
        stats = p.stats.get(day, [])
        approved = [a[:2] for a in p.approvals.get(day, [])]
        if not total and not stats and "停" not in p.top[day-1] + p.lower[day-1]:
            continue
        detail = [str(h) for kind, _, h, _ in p.details.get(day, []) if kind == "停休"]
        if detail and not approved and (not all(h.isdigit() for h in detail) or sum(map(int,detail)) != total):
            pending.add(day)
        if "待" in classify(total, stats, approved) or (
                not approved and hours(p.top[day-1], "停") != hours(p.lower[day-1], "停")):
            pending.add(day)
    return pending


# 勤務基準表「日」選單。連休前綴及時數可以與其他時段同列。
def known_leave(cell):
    return not cell.strip() or bool(re.fullmatch(r"(?:連?(?:差假|[○⊙△補停病事公外榮喪產婚特差出●生家娩流陪前休其□安勤延路❤原器災疫消]\ufe0f?)\d*\s*)+", cell.strip()))


def stop_reason(reason):
    text = (reason or "").strip()
    rescue = "救護" in text
    fire = "火警" in text or "火災" in text
    if re.search("訓練|講習|演練|宣導|課程|授課", text):
        return text
    if rescue and fire:
        return "事由待核（" + text + "）"
    if rescue or fire:
        return "救護出勤" if rescue else "火警出勤"
    return text or "事由待補"


def reports(p, month, rule):
    summary, transfers = audit(p, rule)
    leave, stops, other = [], [], []
    for day, (upper, lower) in enumerate(zip(p.top, p.lower), 1):
        label = f"{month:02}/{day:02}"
        details = p.details.get(day, [])
        seen = set()
        for kind, period, h, reason in details:
            if kind in ("休息", "輪休", "月輪休", "停休"):
                continue
            public = "公假" in kind
            seen.add(public)
            (leave if public else other).append(f"{label} {kind}{h}（{period}） {reason or ('事由待補' if public else '')}")
        if True not in seen and re.search("[公●□路]", upper + lower):
            leave.append(f"{label} 公假類 {lower or upper}，事由待補")
        if False not in seen and not known_leave(lower or upper):
            other.append(f"{label} {lower or upper}，假別或事由待核")
        if "停" not in upper + lower and day not in p.stats and day not in p.approvals:
            continue
        amount = stop_hours(p, day)
        entries = [(period, reason) for kind, period, _, reason in details if kind == "停休"]
        if p.approvals.get(day):
            entries = [(a[2], a[3]) for a in p.approvals[day]]
        info = "、".join(f"{period} {stop_reason(reason)}" for period, reason in entries)
        stats = p.stats.get(day, [])
        use = classify(amount, stats, [a[:2] for a in p.approvals.get(day, [])])
        raw = "、".join(f"{h}報支{paid if paid is not None else '未明'}" for h, paid in stats) or "未見列"
        diff = " 上下列不符" if hours(upper, "停") != hours(lower, "停") else ""
        if p.approvals.get(day) and stats:
            paid = sum(a[0] for a in p.approvals[day] if a[1] == "超勤加班費")
            if len(stats) != 1 or tuple(stats[0]) != (amount, paid):
                diff += " 統計與本人用途不符"
        stops.append(f"{label} 停休{amount or '待核'}小時 {info or '時段事由待補'}（{use}，統計{raw}）{diff}")
    if not p.stats and stops and not any("統計查詢" in w for w in p.warnings):
        summary += "　統計整人未見，確認查詢狀態"
    prefix = f"{p.number}番 {p.name}" if p.number else p.name
    notes = sorted(leave + stops + [f"{month:02}/" + x for x in transfers if "補於" in x])
    return ("\n".join(f"{prefix}　{x}" for x in notes),
            "\n".join([prefix + "　" + summary, *p.warnings, "公假", *leave, "其他差假", *other,
                       "停休", *stops, "休息遞補", *transfers]),
            "\n".join(f"{prefix}　{x}" for x in stops))


# Monthly filing uses the two read-only government exports, never the editable roster.
def _duty_values(content):
    from io import BytesIO
    from zipfile import ZipFile
    from xml.etree import ElementTree as ET
    with ZipFile(BytesIO(content)) as archive:
        if archive.getinfo("content.xml").file_size > 12000000:
            raise ValueError("oversized duty file")
        xml = ET.fromstring(archive.read("content.xml"))
    table = xml.find(".//{*}table")
    if table is None:
        raise ValueError("missing table")
    def repeat(element, axis):
        key = "{urn:oasis:names:tc:opendocument:xmlns:table:1.0}number-"+axis+"-repeated"
        return min(256, int(element.get(key, "1")))
    rows = []
    for tr in table.findall(".//{*}table-row"):
        cells = []
        for cell in tr:
            if cell.tag.split("}")[-1] not in ("table-cell", "covered-table-cell"):
                continue
            lines = ["".join(p.itertext()) for p in cell.findall("{*}p")]
            value = "\n".join(lines).strip()
            cells.extend([value] * repeat(cell,"columns"))
        while cells and not cells[-1]:
            cells.pop()
        rows.extend([cells] * repeat(tr,"rows"))
        if len(rows)>512:
            break
    return rows


def _file_layout(sheet, widths, end, *, landscape=False, titles=None):
    from openpyxl.utils import get_column_letter
    from openpyxl.worksheet.page import PageMargins
    from openpyxl.worksheet.properties import PageSetupProperties
    sheet.column_dimensions.clear()
    for col, width in enumerate(widths, 1):
        sheet.column_dimensions[get_column_letter(col)].width = width
    sheet.print_area = f"A1:{get_column_letter(len(widths))}{end}"
    if titles:
        sheet.print_title_rows = titles
    sheet.sheet_properties.pageSetUpPr = PageSetupProperties(fitToPage=True)
    sheet.page_setup.paperSize = sheet.PAPERSIZE_A3 if landscape else sheet.PAPERSIZE_A4
    sheet.page_setup.orientation = "landscape" if landscape else "portrait"
    sheet.page_setup.scale = None
    sheet.page_setup.fitToWidth, sheet.page_setup.fitToHeight = 1, 2
    sheet.print_options.horizontalCentered = True
    sheet.page_margins = PageMargins(left=.32,right=.32,top=.42,bottom=.42,header=.16,footer=.16)


def _duty_workbook(rows, count, days):
    from openpyxl import Workbook
    from openpyxl.styles import Font, Alignment, Border, Side
    book = Workbook()
    sheet = book.active
    sheet.title = "Sheet1"
    book._fonts[0] = Font(name="Liberation Sans", size=10)
    last = 6+count
    edge = Side(style="thin")
    border = Border(top=edge,left=edge,right=edge,bottom=edge)
    font = Font(name="標楷體",size=12)
    width = days+7
    for i, values in enumerate(rows[:last+3],1):
        for j in range(1,width+1):
            value = values[j-1] if j<=len(values) else ""
            if i>last and not value:
                continue
            cell = sheet.cell(i,j)
            if value:
                cell.value = value
                if 7<=i<=last and j==1 and value.isdigit():
                    cell.value = int(value)
                else:
                    cell.data_type = "s"
            cell.font = font
            align = "center"
            if 2<=i<=4:
                if j==width-7:
                    align = "right"
                elif j==width-4:
                    align = "left"
            cell.alignment = Alignment(horizontal=align,vertical="center",wrap_text=True)
            if i<=last:
                cell.border = border
        if i<=6:
            height = [26,20,20,24,24,38][i-1]
        elif i<=last:
            height = 17*max(2,max(v.count("\n")+1 for v in values))+6
        else:
            height = [12,23,37][i-last-1]
        sheet.row_dimensions[i].height = height
    sheet.merge_cells(start_row=1,start_column=1,end_row=1,end_column=width)
    for i in (2,3,4):
        for start,end in [(3 if i==4 else 1,width-8),(width-7,width-5),(width-4,width)]:
            if any(rows[i-1][start:end]):
                raise ValueError("unexpected heading")
            sheet.merge_cells(start_row=i,start_column=start,end_row=i,end_column=end)
    for col, value in enumerate(rows[last+2],1):
        if value:
            sheet.merge_cells(start_row=last+3,start_column=col,end_row=last+3,end_column=min(width,col+2))
    _file_layout(sheet,[6,10,11,9,9]+[6.35]*days+[9,9],last+3,landscape=True,titles="1:6")
    return book


def _notes_workbook(people, notes):
    from openpyxl import Workbook
    from openpyxl.styles import Font, Alignment
    book = Workbook()
    sheet = book.active
    sheet.title = "工作表1"
    font = Font(name="新細明體",size=11)
    book._fonts[0] = font
    def lines(value, width):
        return sum(max(1,(sum(2 if ord(c)>255 else 1 for c in s)+width-1)//width) for s in value.split("\n"))
    row = 0
    if len(notes)!=len(people):
        raise ValueError("notes")
    for person, group in zip(people,notes):
        if not group:
            raise ValueError("notes")
        if row:
            row += 1
            sheet.row_dimensions[row].height = 9
        for n,(day,text) in enumerate(group):
            row += 1
            for j,v in enumerate(("" if n else person["name"],day,text),1):
                cell = sheet.cell(row,j)
                cell.value, cell.data_type = v, "s"
                cell.font = font
                cell.alignment = Alignment(vertical="center",wrap_text=True)
            height = max(lines(day,19),lines(text,58))*17+3
            if height>405:
                raise ValueError("note too long")
            sheet.row_dimensions[row].height = height
    _file_layout(sheet,[12,22,66],row)
    return book


def month_files(period, people, notes, ods, xlsx):
    import calendar
    from io import BytesIO
    from openpyxl import load_workbook
    year, month = map(int, period.split("-"))
    days = calendar.monthrange(year+1911,month)[1]
    count = len(people)
    rows = _duty_values(ods)
    stats = load_workbook(BytesIO(xlsx), keep_links=False)
    sheet = stats.worksheets[0]
    compact = lambda value: "".join(str(value).split())
    if (not count or len({p["name"] for p in people})!=count or
            compact(rows[0][0])!="桃園市政府消防局新坡分隊勤務基準表" or
            rows[3][1] not in (f"{year}/{month:02}",f"{year}/{month}") or
            compact(sheet["A1"].value) not in {f"桃園市政府消防局新坡分隊{year}年{m}月超勤統計表"
                                               for m in (str(month),f"{month:02}")} or
            any(c.data_type in ("e","f") for s in stats for r in s for c in r)):
        raise ValueError("month or unit")
    if (rows[4][5:5+days] != [str(n) for n in range(1,days+1)]
            or rows[5][-2:]!=["超勤時數","實際服勤"] or len(rows[5])!=days+7
            or any(rows[6+count:8+count]) or "單位主管" not in "".join(rows[8+count])
            or any(len(r)>days+7 for r in rows[:9+count]) or any(rows[9+count:])
            or sheet.cell(count+3,1).value!="總計" or sheet.max_row!=count+5 or sheet.max_column!=14):
        raise ValueError("layout")
    # The website lists duty numbers, while the two official forms use payroll order.
    by_name = {p["name"]:p for p in people}
    for i in range(count):
        line = rows[i+6]
        stat = [c.value for c in sheet[i+3]]
        p = by_name.pop(line[2], None)
        if (not p or stat[2]!=p["name"] or
                [compact(v) for v in line[5:-2]] != [compact(v) for v in p["top"]] or
                [int(v) for v in (line[3],line[4],line[-2],line[-1])] !=
                [p[k] for k in ("workdays","rest_total","overtime_hours","duty_hours")] or
                int(stat[3])!=p["workdays"] or int(stat[5])!=p["overtime_hours"] or
                int(stat[6])+int(stat[7])!=int(stat[5])):
            raise ValueError("duty mismatch")
    for j in (6,7,8,13):
        if sum(int(sheet.cell(i,j).value) for i in range(3,count+3))!=int(sheet.cell(count+3,j).value):
            raise ValueError("total mismatch")
    _file_layout(sheet,[4.4,6.9,6.9,7,9,7,5.1,5.1,9,5.8,5.1,7,7,5.1],count+5,titles="1:2")
    for i,h in enumerate([29,56]+[61]*count+[38,40,40],1):
        sheet.row_dimensions[i].height = h
    result = {}
    for kind, book in (("勤務基準表",_duty_workbook(rows,count,days)), ("超勤統計表",stats),
                       ("備註",_notes_workbook(people,notes))):
        buf = BytesIO()
        book.save(buf)
        check = load_workbook(BytesIO(buf.getvalue()),read_only=True)
        try:
            if check.active.max_row!=book.active.max_row or check.active.max_column!=book.active.max_column:
                raise ValueError("incomplete file")
        finally:
            check.close()
        result[kind] = buf.getvalue()
    return result


def publish_month(root, period, files, job):
    from hashlib import sha256
    if (not re.fullmatch(r"1\d\d-(0[1-9]|1[0-2])",period) or not re.fullmatch("[a-f0-9]{32}",job)
            or set(files)!={"勤務基準表","超勤統計表","備註"} or not all(files.values())):
        raise ValueError("invalid month export")
    year, month = period.split("-")
    parent = root / (year+"年")
    parent.mkdir(exist_ok=True,parents=True)
    target = parent/month
    import os
    prefix = year+month
    kinds = ("勤務基準表","超勤統計表","備註")
    # Include legacy .ods/.xls and incomplete sets, but not trial subfolders.
    pattern = re.compile(prefix+r"(?:勤務基準表|超勤統計表|備註)(?:-(\d+))?\.(?:ods|xlsx?)",re.I)
    last = 0
    if target.exists():
        for path in target.iterdir():
            match = pattern.fullmatch(path.name)
            if match and path.is_file():
                last=max(last,int(match.group(1) or 1))
    sequence = last+1
    suffix = "" if sequence==1 else f"-{sequence}"
    # A single independent Worker owns this month lease. Never replace a file,
    # including when an operator adds one while the three files are staged.
    from tempfile import TemporaryDirectory
    with TemporaryDirectory(dir=parent,prefix=".結案暫存-"+job[:10]+"-") as folder:
        from pathlib import Path
        stage=Path(folder)
        hashes=[]
        names=[]
        for kind in kinds:
            name=prefix+kind+suffix+".xlsx"
            names.append(name)
            with (stage/name).open("xb") as stream:
                stream.write(files[kind])
            digest=sha256(files[kind]).hexdigest()
            if sha256((stage/name).read_bytes()).hexdigest()!=digest:
                raise OSError("NAS readback")
            hashes.append(digest)
        target.mkdir(exist_ok=True)
        if any((target/name).exists() for name in names):
            raise FileExistsError("month already exists")
        for name in names:
            if os.name=="nt":
                (stage/name).rename(target/name)  # Windows rename fails on collision.
            else:
                (target/name).hardlink_to(stage/name)
        for name,digest in zip(names,hashes):
            if sha256((target/name).read_bytes()).hexdigest()!=digest:
                raise OSError("NAS readback")
    return dict(sequence=sequence,hashes=hashes)
