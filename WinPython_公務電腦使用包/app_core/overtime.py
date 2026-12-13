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
    public_leave: dict = field(default_factory=dict)
    notices: dict = field(default_factory=dict)
    duty_hours: int | float | None = None
    overtime_hours: int | float | None = None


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


def rest_days(p, rule):
    duty = rule["member"] if p.role == "隊員" else rule["officer"]
    gaps, capacity, notes = {}, {}, {}
    for d, cell in enumerate(p.top, 1):
        if rotation_rest_error(cell):
            notes[d] = "登打錯誤：輪休日不可登記休息，不列入遞補"
            continue
        # Confirmed training and an hourly leave ending in overnight rest are special duty days.
        refs = p.notices.get(d,[])
        if refs and all(r.get("state")=="符合" for r in refs) and not re.search(r"休\s*0",cell):
            continue
        if (re.fullmatch(r"(?:△|補)8\s*休12",cell) and
                any(kind in ("請休","補休") and t.replace("–","-")=="12-20" for kind,t,*_ in p.details.get(d,[]))
                and any(kind=="休息" and t.replace("–","-")=="20-08" for kind,t,*_ in p.details.get(d,[]))):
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
            capacity[d] = max(0, min(val, plan) - duty)
        if plan is None:
            notes[d] = "無 Excel 原排"
        elif plan != val:
            notes[d] = f"原排{plan}，實登{val}"
    return gaps, capacity, notes


def audit(p, rule):
    gaps, capacity, notes = rest_days(p, rule)
    used, given = Counter(), Counter()
    lines = []
    for src, dest, h, reason in p.moves:
        used[src] += h
        given[dest] += h
        if (not 1 <= src < dest <= len(p.top) or h <= 0 or used[src] > gaps.get(src, 0)
                or given[dest] > capacity.get(dest, 0)):
            return "遞補無效，請核對原日、補回日與時數", []
        lines.append(f"{src:02}日休息時間因{reason or '原因待補'}延誤，補於{dest:02}日（{h}小時）")
    spare = {d: n - given[d] for d, n in capacity.items()}
    extra = rule["extra"]
    if given and extra and max(spare.values(), default=0) < extra:
        return "遞補無效，須保留每月固定加休或補齊排班證據", []
    missing = sum(gaps.values()) - sum(used.values())
    summary = [f"待補 {missing} 小時" if missing else ("已補足" if gaps else "未見一般班缺額")]
    errors = [str(day) for day, cell in enumerate(p.top, 1) if rotation_rest_error(cell)]
    if errors:
        summary.append("登打錯誤，" + "、".join(errors) + " 日輪休含休息")
    count = sum("⊙" in c for c in p.top)
    q = rule["monthly"]
    summary.append(f"⊙ 月輪休 {count}／{q} 天" + (" 待核" if count != q else ""))
    if extra and max(spare.values(), default=0) < extra:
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
                   (not extra or h > extra or any(x != k and a >= extra for x, a in spare.items()))]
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
