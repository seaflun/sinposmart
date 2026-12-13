import unittest
from pathlib import Path
import sys
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "WinPython_公務電腦使用包"))
from app_core import team_monthly as team
import rest_time_automation as rt


class TestTeam(unittest.TestCase):
    def test_receive_book(self):
        import hashlib, base64
        from qt_app.overtime_dialog import receive_book
        raw = b"mock workbook"
        digest = hashlib.sha256(raw).hexdigest()
        def send(data):
            offset = data["offset"]
            return dict(chunk=base64.b64encode(raw[offset:offset+5]).decode(), size=len(raw), digest=digest)
        task = dict(job="j", lease="l")
        self.assertEqual(receive_book(send, task), raw)
        with self.assertRaises(ValueError):
            receive_book(lambda data: dict(send(data),digest="x"), task)

    def test_rotation_cleanup_only_exact_rest(self):
        row = rt.RestPopupRow(rt.RestEntry(1,1,8,1,8),0,Mock())
        stop = (("小時假","停休","1","10","12","2","交班","通過"),)
        def match(text, rows, protected=stop):
            return team.candidate(2,"甲",("隊員",[text],["停2"]),1,rows,protected)
        self.assertIsNotNone(match("⊙ 休0 停2",[row]))
        for text in ("休0停2","○休2停2","○休0","○停2","○休0停2公1"):
            self.assertIsNone(match(text,[row]))
        self.assertIsNone(match("○休0停2",[row,row]))
        self.assertIsNone(match("○休0停2",[row],()))
        row.delete_button.click.assert_not_called()

    def test_cleanup_readback_and_no_retry(self):
        from contextlib import ExitStack
        pair = ("隊員",["○ 休0 停2"],["停2"])
        after = ("隊員",["○停2"],["停2"])
        stop = (("小時假","停休","1","10","12","2","交班","通過"),)
        for case in ("changed","ok","lost_stop","still_present","lost_lower"):
            row = rt.RestPopupRow(rt.RestEntry(1,1,8,1,8),0,Mock())
            item = team.candidate(2,"甲",pair,1,[row],stop)
            with ExitStack() as stack:
                for name in ("select_base_month","close_current_popup","wait_for_alert_if_any"):
                    stack.enter_context(patch.object(rt,name))
                final = ("隊員",["○停2"],[""]) if case=="lost_lower" else after
                stack.enter_context(patch.object(team,"page_rows",side_effect=[{"甲":pair},{"甲":final}]))
                stack.enter_context(patch.object(team,"popup",side_effect=[[row],[row] if case=="still_present" else []]))
                stack.enter_context(patch.object(team,"protected_rows",side_effect=[
                    () if case=="changed" else stop, () if case=="lost_stop" else stop]))
                args = (Mock(),"main",115,12,item,Mock(),Mock())
                if case in ("ok","changed"):
                    self.assertEqual(team.remove_one(*args),case=="ok")
                else:
                    self.assertRaises(ValueError,team.remove_one,*args)
                self.assertEqual(row.delete_button.click.call_count,int(case!="changed"))

    def test_initial_only_blank_and_grade(self):
        for year, kind, hours in [(115, "幹部", 2), (116, "幹部", 4), (116, "A班", 2)]:
            self.assertEqual(team.provisional(year, kind, 1).hours, hours)
        self.assertEqual(team.decide("", "", "△", (), (), None, False), "leave")
        self.assertEqual(team.decide("休0", "", "△", (), (), None, False), "skip")
        self.assertEqual(team.decide("", "補", "△", (), (), None, False), "skip")

    def test_manual_exact_excel(self):
        old = team.provisional(115, "A班", 2)
        slots = (rt.RestEntry(2,2,22,3,0),rt.RestEntry(2,3,6,3,8))
        actual = ((old,2,True),)
        self.assertEqual(team.manual_action("休2","",slots,actual,None,False),"manual")
        for top,lower,saved,blocked in [("休0","",None,False),("休2","公",None,False),("休2","",old,False),
                ("休2","",None,True),("○休2","",None,False)]:
            self.assertEqual(team.manual_action(top,lower,slots,actual,saved,blocked),"keep")
        self.assertEqual(team.manual_action("休2","",slots,actual*2,None,False),"keep")

    def test_replace_only_unchanged_provisional(self):
        entry = team.provisional(115, "A班", 1)
        current = ((entry, 2, True),)
        new = (rt.RestEntry(1, 1, 12, 1, 14),)
        self.assertEqual(team.decide("休2", "", "", new, current, entry, True), "replace")
        for top, lower, actual, saved in [("休0", "", current, entry), ("休2", "", current, None),
                ("休2", "公", current, entry), ("休2", "", ((entry, 1, True),), entry),
                ("休2", "", ((entry, 2, False),), entry), ("休2", "", current * 2, entry)]:
            self.assertEqual(team.decide(top, lower, "", new, actual, saved, True), "skip")
        self.assertEqual(team.decide("", "", "", new, (), None, True), "skip")
        self.assertEqual(team.decide("休2", "", "", (), current, entry, True), "keep")

    def test_preview_recheck_and_partial_failure(self):
        from contextlib import ExitStack
        from tempfile import TemporaryDirectory
        driver = Mock()
        plan = (2, "甲", "A班", {1:"△", 2:""}, {2:[team.provisional(115, "A班", 2)]})
        pair = ("隊員", ["", ""], ["", ""])
        with TemporaryDirectory() as temp, ExitStack() as stack:
            def stub(name, value=None):
                return stack.enter_context(patch.object(team, name, return_value=value))
            stub("source", ([plan], []))
            stub("login")
            stub("background_driver", driver)
            stub("popup", [])
            page = stub("page_rows", {"甲":pair})
            write = stub("save_person")
            for name in ("open_duty_base_table", "select_base_month", "close_current_popup"):
                stack.enter_context(patch.object(rt, name))

            def run(approved):
                return team.run_team(("demo","mock"), None, 115, 11, False, approved,
                                     lambda *_:None, lambda:None, Path(temp)/"test.db")
            preview, text = run(None)
            self.assertIn("共 2 人日", text)
            write.assert_not_called()
            page.return_value = {"甲":("隊員", ["", "休0"], ["", ""])}
            self.assertIn("跳過", run(preview)[1])
            write.assert_not_called()
            page.return_value = {"甲":pair}
            write.side_effect = TimeoutError
            self.assertIn("勿重送", run(preview)[1])
            write.assert_called_once()

    def test_manual_selected_days_only(self):
        from qt_app import overtime_dialog as q
        from types import SimpleNamespace
        candidates = {(2,"甲"):(SimpleNamespace(label=lambda:"01"),SimpleNamespace(label=lambda:"02"))}
        task=dict(action="preview",mode="manual",leader="乙",month="115-12",job="select",lease="a",nasBook=True,protected={"甲":[3]})
        replies=[]
        with patch.object(q,"receive_book",return_value=b"book"), patch.object(team,"run_team",return_value=(candidates,"ok")) as run:
            q.run_web_team(replies.append,task,{"乙":("x","y")},lambda:False)
            options = list(replies[-1]["choices"])
            q.run_web_team(replies.append,dict(task,action="confirm",selected=[options[1]]),{"乙":("x","y")},lambda:False)
            self.assertEqual(run.call_args.args[5],{(2,"甲"):(candidates[2,"甲"][1],)})
            self.assertEqual(run.call_args.kwargs["protected"],{"甲":[3]})

    def test_verified_receipt_and_correction(self):
        import sqlite3
        from contextlib import ExitStack, closing
        driver = Mock()
        first = team.provisional(115, "幹部", 1)
        new = rt.RestEntry(1, 1, 14, 1, 18)
        row = rt.RestPopupRow(first, 2, Mock())
        final = rt.RestPopupRow(new, 4, None)
        plan = (1, "甲", "幹部", {1:""}, {1:[first]})
        with closing(sqlite3.connect(":memory:")) as db, ExitStack() as stack:
            db.execute("CREATE TABLE provisional(id TEXT PRIMARY KEY,hours INTEGER)")
            for name in ("close_current_popup", "select_base_month", "wait_for_alert_if_any"):
                stack.enter_context(patch.object(rt, name))
            insert = stack.enter_context(patch.object(rt, "fill_and_insert_entry"))
            stack.enter_context(patch.object(rt, "wait_for_rest_popup", side_effect=[[row], [], [final]]))
            stack.enter_context(patch.object(team, "popup", side_effect=[[], [row], [row], [final]]))
            stack.enter_context(patch.object(team, "page_rows", side_effect=[
                {"甲":("小隊長", [""], [""])}, {"甲":("小隊長", ["休2"], [""])}]))
            change = team.Change(1, "insert", "", (first,), (), "", "")
            team.save_person(driver, db, 115, 12, plan, [change], lambda:None)
            self.assertEqual(team.saved_entries(db, 115, 12, "甲", 1), {1:first})
            change = team.Change(1, "replace", "", (new,), (row.key,), "休2", "")
            team.save_person(driver, db, 115, 12, plan, [change], lambda:None)
            row.delete_button.click.assert_called_once()
            self.assertEqual(insert.call_count, 2)
            self.assertEqual(team.saved_entries(db, 115, 12, "甲", 1), {})

    def test_google_all_people_and_intern(self):
        from tempfile import TemporaryDirectory
        from openpyxl import Workbook
        book = Workbook()
        sheet = book.active
        sheet.title = "輪休基準表"
        sheet["D2"], sheet["E2"], sheet["G2"] = 115, 11, 30
        sheet.append(["番號","姓名","班表欄位"])
        sheet.append([2,"甲","A班"])
        sheet.append([7,"乙","實習生"])
        sheet.append([8,"丙","B班"])
        text = "115年11月份\n,,2,7\n,,甲,乙\n" + "\n".join(
            f"{d},," + ("月" if d==1 else "") + "," for d in range(1,31))
        with TemporaryDirectory() as folder, patch.object(rt, "download_monthly_base_csv", return_value=text):
            path = Path(folder)/"test.xlsx"
            book.save(path)
            plans, skipped = team.source(path,115,11,False)
        self.assertEqual(len(plans), 1)
        self.assertEqual(len(skipped), 2)
        self.assertEqual(plans[0][3][1],"⊙")
        self.assertEqual(len(plans[0][4]),29)

    def test_only_web_review_can_authorize_once(self):
        from qt_app.overtime_dialog import execute_one
        task = dict(action="preview", leader="甲", job="test", lease="a", month="115-12", mode="initial")
        sent = []
        def send(payload):
            sent.append(payload)
            return {"task":task}
        def run():
            execute_one(send, {"甲":("demo","example")}, None, None, lambda:False)
        with patch("qt_app.overtime_dialog.fixed_workbook",return_value=Path("demo")), \
                patch.object(team,"run_team",return_value=({"甲":[1]},"差異")) as job:
            run()
            self.assertTrue(sent[-1]["ready"])
            self.assertIsNone(job.call_args.args[5])
            task.update(action="confirm",lease="b")
            run()
            self.assertEqual(job.call_args.args[5], {"甲":[1]})
            run()
            self.assertEqual(job.call_count,2)
            self.assertFalse(sent[-1]["ready"])
            task["job"]="another"
            run()
            self.assertEqual(job.call_count,2)
            self.assertNotIn("example",str(sent))
