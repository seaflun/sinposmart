from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "WinPython_公務電腦使用包"))
from app_core.overtime import audit, defaults, Person, classify


class TestOvertime(unittest.TestCase):
    def test_close_directory_is_versioned_and_rejects_partial_publication(self):
        from app_core.overtime import publish_month
        import tempfile
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            with self.assertRaises(ValueError):
                publish_month(root, "115-12", {}, "a"*32)
            self.assertFalse(list(root.iterdir()))
            files={k:k.encode() for k in ("勤務基準表","超勤統計表","備註")}
            for i in range(1,4):
                self.assertEqual(publish_month(root,"115-12",files,str(i)*32)["sequence"],i)
            self.assertEqual(len(list((root/"115年"/"12").glob("*.xlsx"))),9)
            self.assertEqual((root/"115年"/"12"/"11512勤務基準表-3.xlsx").read_bytes(),files["勤務基準表"])

    def test_exact_rest_respects_live_detail_and_target(self):
        from app_core import team_monthly as t
        rt=t.rt
        pair=("隊員",["休3"],[""],1,3)
        plan=(23,"甲","A班",{1:""},{1:[rt.build_entry(1,17,19,31)]})
        review=dict(role="隊員",top="休3",lower="",hours=[17,18],original=[17,18],day=1,exact=True,
                    beforeHours=[16,17,18],old=3)
        def check(h):
            rows=[rt.RestPopupRow(rt.build_entry(1,h,h+3,31),3,None,True)]
            return t.calendar_change(plan,pair,rows,review)
        self.assertEqual(check(16).entries[0].start_hour,17)
        self.assertIsNone(check(15))
        review.update(changes=[[1,[18],"paid","出勤","2026-12-22","2026-12-28"],
                               [1,[16],"missed","出勤","2026-12-28",""]],original=[16,17,18],exact=False)
        plan[4][1]=[rt.build_entry(1,16,19,31)]
        self.assertEqual(check(16).entries[0].hours,2)

        review["changes"][1][-1]="2026-12-30"
        review["original"]=[17,18]
        plan[4][1]=[rt.build_entry(1,17,19,31)]
        self.assertEqual(check(16).entries[0].start_hour,17)
        self.assertIsNone(check(15))

    def test_recheck_unchanged_days_of_chain(self):
        from app_core import team_monthly as t
        rt=t.rt
        pair=("隊員",["休1","休3"],["",""])
        item={"linkedHours":[[1,[11]]]}
        def check(hour):
            row=rt.RestPopupRow(rt.build_entry(1,hour,hour+1,31),1,None,True)
            return t.linked_hours_match(pair,[row],item)
        self.assertTrue(check(11))
        self.assertFalse(check(10))
        pair[2][0]="請8"
        self.assertFalse(check(11))

    def test_updated_sheet_chain(self):
        from app_core.overtime_browser import read_changes
        from unittest.mock import patch
        import openpyxl
        def query(plan,span="16-17"):
            book=openpyxl.Workbook()
            sheet=book.active
            sheet.title="115年"
            sheet.append(["姓名","未休日期","未休時段","時數","原因","補回日期","補回時段"])
            sheet.append(["甲","12/28",span,1,"火警","12/30","12-13"])
            sheet.append(["甲","12/22","10-11",1,"救護","12/28","18-19"])
            p=Person("甲","隊員",[""]*31,[""]*31)
            p._rest_slots={22:[10,11],28:plan,30:[10,11,12]}
            with patch("app_core.overtime_browser.export_book",return_value=(book,"id")):
                read_changes("id",[p],115,12)
            return p
        p=query([17,18])
        self.assertFalse(p.warnings)
        self.assertEqual(len(p.rest_changes),4)
        self.assertEqual(p._rest_slots[28],[17,18])
        p.top[21],p.top[27],p.top[29]="休1","休2","休3"
        p.plan={22:2,28:2,30:3}
        p.moves=[[22,30,1,"救護"]]
        self.assertIn("已補足",audit(p,defaults(115))[0])
        p.rest_changes.pop()
        self.assertIn("遞補無效",audit(p,defaults(115))[0])
        self.assertTrue(query([16,17]).warnings)
        self.assertTrue(query([17,18],"18-19").warnings)
        self.assertTrue(query([18]).warnings)
        self.assertTrue(query([17,18],None).warnings)

    def test_confirmed_office_conversion(self):
        from app_core.team_monthly import revision_items
        pair=("隊員",["連補"],["公8"])
        args=((1,"甲","A班",{1:"連公"},{}),pair,{"1":["補","連補",[]]},115,12,[1])
        self.assertFalse(revision_items(*args)[0])
        self.assertEqual(revision_items(*args,public_days=["1"])[0][0].symbol,"連公")
        pair[2][0]="補8"
        self.assertFalse(revision_items(*args,public_days=["1"])[0])

    def test_review_mix_initial(self):
        from app_core.team_monthly import office_initial
        rule=dict(month="116-01",red=[2,4,6])
        self.assertEqual(list(office_initial(dict(enumerate(["補","○","公","○","喪","○","病"],1)),116,1,rule).values()),
                         ["連補","連○","連公","連○","連喪","連○","連病"])

    def test_preview_leave_windows(self):
        from unittest.mock import Mock,patch
        from app_core import overtime_browser as app
        driver=Mock(current_window_handle="main")
        driver.find_element.return_value.text="姓名：甲 月份：11601"
        first=[[1,"甲",["休2","補","休4","公","休0","事","休2","病","休1","△","休2","❤","休2","婚","休2","消","休2","連○","休2","補","休2","事"]],
               [2,"乙",["休0","○","⊙","消","休4","連○","○\n停1"]]]
        rows=[["",kind,str(day),start,end,"1","私人事由"] for day,kind,start,end in [
            (2,"補休","08","12"),(4,"公假","09","12"),(6,"事假","08:00","09:00"),
            (8,"病假","08:30","12"),(10,"請休","08","08"),(12,"身心調適假","8","17"),
            (14,"婚假","13","17"),(16,"消防節","08","20"),(18,"連休(輪休)","08","20"),
            (20,"補休","08","08:30"),
            (2,"休息","08","10"),(2,"停休","08","09")]]
        with patch("rest_time_automation.find_person_link"),patch("rest_time_automation.open_person_popup") as opened,patch.object(
                app,"table_rows",return_value=rows):
            result=app.preview_leave(driver,116,1,first,lambda:None)
            self.assertEqual(result,{"甲":[[2,"補休","12"],[6,"事假","09"],[10,"請休","08"],[12,"身心調適假","17"],
                                           [20,"補休","08:30"],[22]],"乙":[]})
            opened.assert_called_once()
            driver.find_element.return_value.text="姓名：乙 月份：11601"
            self.assertNotIn("甲",app.preview_leave(driver,116,1,first,lambda:None))

    def test_duty_view_without_excel(self):
        from unittest.mock import Mock,patch
        from qt_app import overtime_dialog as q
        from app_core import overtime_browser as app
        task=dict(job="a",lease="b",mode="dutyView",leader="甲",month="116-01",action="preview")
        driver=Mock()
        driver.execute_script.return_value=[
            (["新坡分隊","職員","乙","1","0"],["","休2"]+[""]*29),([],["停1"]+[""]*30),
            (["新坡分隊","職員","甲","0","0"],[""]*31),([],["公"]*31)]
        def run(error=None):
            send=Mock(side_effect=[dict(task=task),{}])
            with patch.object(app,"background_driver",return_value=driver),patch("duty_rehearsal.login"),patch(
                    "rest_time_automation.open_duty_base_table"),patch("rest_time_automation.current_page_text",return_value=""),patch(
                    "rest_time_automation.extract_base_month_from_text",return_value=(116,1)),patch(
                    "rest_time_automation.download_monthly_base_csv",return_value="116年1月份\n,,9,10\n日,星期,甲,乙\n1,五,休,休"),patch.object(
                    app,"query_statistics") as stats,patch.object(q,"run_web_team") as write,patch.object(
                    app,"sync_attendance",side_effect=error) as sync:
                q.execute_one(send,{"甲":("demo","demo")},None,None,lambda:False,channel="independent")
                sync.assert_called_once()
                self.assertEqual(sync.call_args.args[:3],(driver,116,1))
                stats.assert_not_called()
                write.assert_not_called()
            msg=send.call_args.args[0]
            self.assertFalse(msg["ready"])
            if msg.get("firstRows"):
                self.assertEqual(msg["leaveAtEight"],{"甲":[],"乙":[]})
            return msg["text"]
        text=run()
        self.assertIn("10 番 乙｜休2 02",text)
        self.assertIn("09 番 甲｜全月空白",text)
        self.assertNotIn("停1",text)
        driver.quit.assert_called_once()
        driver.execute_script.return_value*=2
        self.assertIn("無法核對",run())
        driver.execute_script.reset_mock()
        self.assertIn("差勤同步未確認",run(app.BaseReadError("sync")))
        driver.execute_script.assert_not_called()

    def test_query_sync_progress_and_failure(self):
        from unittest.mock import Mock,patch
        from qt_app import overtime_dialog as q
        from app_core import overtime_browser as app
        task=dict(job="a",lease="b",month="116-01",action="query",leader="甲")
        sent=[]
        def send(payload):
            sent.append(payload)
            return dict(task=task) if payload["action"]=="claim" else {}
        driver=Mock()
        with patch.object(app,"background_driver",return_value=driver),patch("duty_rehearsal.login"),patch(
                "rest_time_automation.open_duty_base_table"),patch("rest_time_automation.current_page_text",return_value=""),patch(
                "rest_time_automation.extract_base_month_from_text",return_value=(116,1)),patch.object(
                app,"sync_attendance",side_effect=app.BaseReadError("sync")) as sync:
            q.execute_one(send,{"甲":("demo","demo")},None,lambda *_:None,lambda:False)
        sync.assert_called_once()
        driver.execute_script.assert_not_called()
        driver.quit.assert_called_once()
        self.assertIn("syncBase",q.STAGES)
        self.assertEqual([s.get("code") for s in sent[-2:]],["syncBase","base_sync"])
        self.assertEqual(sent[-1]["action"],"failed")
        with patch("builtins.print") as status:
            q.QueryGuard(send).send(sent[-2])
        status.assert_called_once_with("OT_STEP","base","-",flush=True)
        self.assertEqual(sent[-1]["code"],"syncBase")

    def test_sheet_preview(self):
        from unittest.mock import Mock,patch
        from qt_app import overtime_dialog as q
        task=dict(job="a",lease="b",mode="sheet",leader="甲",month="116-01",action="preview",
                  sheetRoster=[["甲","2"],["乙","1"]])
        rows=["116年1月份",",,1,2,", "日,星期,甲,乙,總數"]+[f"{i},五,休,,1" for i in range(1,32)]
        def run():
            send=Mock(side_effect=[dict(task=task),{}])
            with patch("rest_time_automation.download_monthly_base_csv",return_value="\n".join(rows)),patch.object(q,"run_web_team") as write:
                q.execute_one(send,{"甲":None},None,None,lambda:False,channel="independent")
                write.assert_not_called()
            msg=send.call_args.args[0]
            self.assertFalse(msg["ready"])
            return msg["text"]
        text=run()
        self.assertIn("甲",text)
        self.assertIn("31",text)
        self.assertNotIn("總數",text)
        self.assertIn("01 番 甲（上月 02 番）｜休 01",text)
        self.assertIn("02 番 乙（上月 01 番）｜全月空白",text)
        rows[2]="日,星期,甲, 甲,總數"
        self.assertIn("重複",run())
        rows[2]="日,星期,甲,,總數"
        self.assertIn("姓名缺漏",run())
        rows[2]="日,星期,甲,丙,總數"
        self.assertIn("丙（姓名待核）",run())
        rows[2]="日,星期,甲,乙,總數"
        rows[0]="115年12月份"
        self.assertIn("月份不符",run())
        rows[0]="116年1月份"
        rows.pop()
        self.assertIn("日期",run())

    def test_stats_sync_range(self):
        from app_core.overtime_browser import stats_range
        from datetime import date
        self.assertEqual(stats_range(115,12,date(2026,12,14)),("1151201","1151214"))
        self.assertEqual(stats_range(115,12,date(2027,1,5)),("1151201","1151231"))
        self.assertEqual(stats_range(117,2,date(2028,3,1)),("1170201","1170229"))
        self.assertIsNone(stats_range(115,12,date(2027,1,6)))
        self.assertIsNone(stats_range(116,1,date(2026,12,14)))

    @unittest.skipUnless(__import__("os").environ.get("SINPOSMART_FORM_TEST_CHROMEDRIVER"),"需本機 ChromeDriver")
    def test_stats_sync_dialog(self):
        import os
        from urllib.parse import quote
        from selenium import webdriver
        from selenium.webdriver.chrome.service import Service
        from app_core.overtime_browser import sync_statistics
        opts=webdriver.ChromeOptions()
        opts.add_argument("--headless=new")
        driver=webdriver.Chrome(service=Service(os.environ["SINPOSMART_FORM_TEST_CHROMEDRIVER"]),options=opts)
        self.addCleanup(driver.quit)
        html="""<meta charset="utf-8"><h1>人員停休統計表</h1>
          <div>更新人員停補休時數(選擇同步日期)：
          <input id="start" readonly onclick="window.open('about:blank')">～
          <input id="end" maxlength="7">
          <button onclick="window.n++;if(confirm('同步期間:115/12/01~115/12/14'))document.querySelector('p').textContent='同步完成'">資料同步</button>
          </div><p></p><script>window.n=0</script>"""
        def test(page,cancel=False):
            driver.get("data:text/html;charset=utf-8,"+quote(page))
            return sync_statistics(driver,("1151201","1151214"),lambda:cancel)
        self.assertEqual(test(html),"confirmed")
        self.assertEqual(driver.execute_script("return [start.value,end.value,n]"),["1151201","1151214",1])
        self.assertEqual(len(driver.window_handles),1)
        self.assertEqual(test(html.replace("同步完成","")),"submitted")
        self.assertEqual(driver.execute_script("return n"),1)
        self.assertEqual(test(html.replace("同步完成","處理中")),"submitted")
        self.assertEqual(driver.execute_script("return n"),1)
        self.assertEqual(test(html.replace("12/14","12/13")),"mismatch")
        self.assertEqual(driver.execute_script("return [document.querySelector('p').textContent,n]"),["",1])
        self.assertEqual(test(html.replace("～","<input>～")),"unavailable")
        self.assertEqual(driver.execute_script("return n"),0)
        with self.assertRaises(InterruptedError):
            test(html,True)
        self.assertEqual(driver.execute_script("return n"),0)

    def test_stats_sync_requeries_and_personal_is_read_only(self):
        from unittest.mock import Mock,patch
        from app_core import overtime_browser as app
        driver=Mock(current_url="https://dutymgt.tyfd.gov.tw/tyfd119/")
        driver.find_element.return_value.text="人員停休統計表 查詢完成"
        query=Mock()
        query.get_attribute.return_value="查詢"
        driver.find_elements.side_effect=lambda by,selector:[Mock(key=1),Mock(key=2)] if selector=="select" else [query]
        def select(i):
            return Mock(options=[Mock(text="115" if i.key==1 else "12")])
        p=Person("甲","隊員",[],[])
        rows=[["申請日期","單位","職稱","姓名","停休時數","報支時數"],["115/12/14","新坡分隊","隊員","甲","2","1"]]
        with patch("duty_rehearsal.open_ap") as opened,patch.object(app,"Select",side_effect=select),patch.object(
                app,"stats_range",return_value=("1151201","1151214")),patch.object(
                app,"table_rows",return_value=rows),patch.object(app,"sync_statistics",side_effect=TimeoutError) as submit:
            sync={}
            app.query_statistics(driver,[p],115,12,sync=sync,cancelled=lambda:False)
            self.assertEqual(sync["state"],"unknown")
            self.assertEqual(opened.call_count,2)
            self.assertEqual(p.stats,{14:[(2,1)]})
            app.query_statistics(driver,[p],115,12,only_selected=True,sync=sync)
            app.query_statistics(driver,[p],115,12)
            submit.assert_called_once()
            self.assertEqual(query.click.call_count,3)
            submit.side_effect=None
            submit.return_value="submitted"
            sync={}
            app.query_statistics(driver,[p],115,12,sync=sync,cancelled=lambda:False)
            self.assertEqual(sync["state"],"reread")
            rows[1][0]="115/11/14"
            with self.assertRaisesRegex(ValueError,"統計範圍錯誤"):
                app.query_statistics(driver,[p],115,12,sync=sync,cancelled=lambda:False)
            self.assertEqual(sync["state"],"submitted")
            self.assertEqual(submit.call_count,3)

    def test_captain_duty_identity_is_not_an_attendance_login(self):
        from unittest.mock import patch
        from qt_app import overtime_dialog as q
        p=Person("甲","分隊長",["休2"],[""],"1")
        p._duty_staff_no="1234"
        with patch.object(q,"identity_seed",return_value=b"x"*32):
            directory={}
            q.add_duty_identities([p],directory)
            key=directory["甲"]
            self.assertRegex(key,r"^[a-p]{32}$")
            self.assertNotIn("1234",str(q.snapshot(p,12,defaults(115))))
            item=dict(name="甲",role="分隊長",no=1,personId=key)
            task=dict(action="confirm",mode="rest",review=[item])
            q.bind_task(task,{})
            self.assertTrue(task["_check_duty"](item,"1234"))
            self.assertFalse(task["_check_duty"](item,"4321"))
            for change in ({"role":"隊員"},{"personId":""}):
                with self.assertRaises(ValueError):
                    q.bind_task(dict(task,review=[dict(item,**change)]),{})
            with self.assertRaises(ValueError):
                q.bind_task(dict(task,mode="rotation"),{})
            member=Person("乙","隊員",["休2"],[""],"2")
            member._duty_staff_no="2222"
            q.add_duty_identities([member],directory)
            self.assertNotIn("乙",directory)
            self.assertEqual(q.duty_identity("1234"),key)

    def test_duty_identity_survives_selected_readback_but_not_a_staff_change(self):
        from unittest.mock import patch
        from qt_app import overtime_dialog as q
        p=Person("甲","分隊長",["休2"],[""],"1",details={1:[("休息","12–14","2","")]})
        with patch.object(q,"identity_seed",return_value=b"x"*32),patch.object(q,"collect",return_value=[p]) as observed:
            prior=q.snapshot(p,12,defaults(115))
            prior["personId"]=q.duty_identity("1234")
            for number in ("1234","9999"):
                p._duty_staff_no=number
                task=dict(action="query",leader="乙",month="115-12",teamDays=[[1,"甲",1]],previous={"people":[prior]})
                q.bind_task(task,{})
                args=(task,{"乙":("test","test")},None,lambda *_:None,lambda *_:None,lambda:False)
                if number=="1234":
                    self.assertEqual(q.process(*args)["people"][0]["number"],"1")
                    self.assertTrue(observed.call_args.kwargs["read_only"])
                else:
                    with self.assertRaises(ValueError):
                        q.process(*args)

    def test_staff_identity(self):
        from qt_app.overtime_dialog import identity_map, same_person, bind_task
        key = b"x"*32
        a,b = dict(name="甲", user_id="account-one"),dict(name="乙",user_id="account-two")
        roster = identity_map([a,b],key)
        self.assertEqual(roster,identity_map([dict(b,actor_no=4),dict(a,actor_no=8)],key))
        self.assertNotIn("甲",identity_map([a,dict(b,name="甲")],key))
        self.assertNotIn("甲",identity_map([a,dict(a,name="丙")],key))
        self.assertNotIn("account",str(roster))
        p=dict(name="甲",number="6",personId=roster["甲"])
        self.assertTrue(same_person(p,"甲","17",roster))
        self.assertFalse(same_person(p,"乙","6",roster))
        self.assertFalse(same_person(p,"甲","6",{"甲":roster["乙"]}))
        task=dict(action="duty",index=0,previous={"people":[p]})
        with self.assertRaises(ValueError):
            bind_task(task,{"甲":roster["乙"]})
        bind_task(task,roster)

    def test_identity_upgrade_and_reassignment(self):
        from qt_app import overtime_dialog as q
        from unittest.mock import patch
        from tempfile import TemporaryDirectory
        import os
        with TemporaryDirectory() as tmp,patch.dict(os.environ,{"LOCALAPPDATA":tmp}):
            self.assertEqual(q.identity_seed(),q.identity_seed())
        roster={"甲":"a"*32,"乙":"b"*32}
        calls=[]
        def send(payload):
            calls.append(dict(payload))
            return {"bind":{"job":"a","names":["乙","甲","丙"]}} if len(calls)==1 else {"task":None}
        q.execute_one(send,{},None,None,lambda:False,channel="independent",directory=roster)
        self.assertEqual(calls[-1]["binding"]["ids"],["b"*32,"a"*32,""])
        with self.assertRaises(ValueError):
            q.bind_task(dict(action="confirm",review=[dict(name="乙",personId="a"*32)]),roster)
        q.bind_task(dict(action="confirm",review=[dict(name="乙",personId="b"*32)]),roster)
        old = q.snapshot(Person("甲","隊員",["○"],[""],number="6"),12,defaults(115))
        old.update(personId=roster["甲"],approvals={1:[[2,"補休","08–10","測試"]]})
        task=dict(action="query",month="115-12",previous={"people":[old]},leader="甲",_staff=roster)
        with patch.object(q,"collect",return_value=[Person("甲","隊員",["○"],[""],number="17")]), \
                patch("app_core.overtime_browser.check_notices"):
            result=q.process(task,{"甲":("test","test")},None,lambda *_:"book",lambda *_:None,lambda:False)
            self.assertEqual(result["people"][0]["approvals"],old["approvals"])

    def test_whole_leave(self):
        from unittest.mock import patch
        from app_core import overtime_browser as ob
        p = Person("甲","隊員",["補","休2","休2","補","○","休2","補8休12","休2","連△","公","補"],
                   ["補","補","","公","","","補8","待核","△","公",""])
        from app_core.overtime import rest_days
        p.plan[1] = [12,13]
        self.assertNotIn(1,rest_days(p,{"member":2,"officer":2})[2])
        p._excel_leave = dict(enumerate(["","","補","補","","○","","○","","公",""],1))
        with patch.object(ob,"history_rows",side_effect=OSError):
            ob.check_history_leave([p],115,12)
        self.assertIn("1日臨時請假：Excel 上班，差勤與勤務均為補休",p.warnings)
        self.assertIn("2日勤務登打錯誤：差勤為補休，勤務為上班",p.warnings)
        self.assertIn("3日差勤待確認：原排補休，未見整日差勤紀錄",p.warnings)
        self.assertIn("4日勤務登打錯誤：差勤為公假，勤務為補休",p.warnings)
        self.assertIn("Excel輪休基準表與勤務系統整日假別不同：5、6 日（班表：上班、輪休）",p.warnings)
        self.assertFalse(any(w.startswith(("7日","10日")) for w in p.warnings))
        for d in (8,11):
            self.assertTrue(any(w.startswith(f"{d}日差勤待確認") for w in p.warnings))
        self.assertTrue(any(w.startswith("9日臨時請假") for w in p.warnings))

    def test_history_check_keeps_actual_overtime(self):
        from unittest.mock import patch
        from qt_app.overtime_dialog import process
        import rest_time_automation as rt
        history = "年,月,日,星期,2\n,,,,甲\n" + "\n".join(
            f"115,12,{d},二," + ("休" if d <= 3 else "") for d in range(1,32))
        task = dict(month="115-12", action="query", leader="乙", readCalendar=True)
        top = ["○", "⊙", "○□4", "休2", "補"] + ["休2"]*26
        def query(data, no="02"):
            person = Person("甲", "隊員", top.copy(), [""]*31, number=no)
            person._excel_leave = {d:"○" if d in (2,3) else "" for d in range(1,32)}
            with patch("qt_app.overtime_dialog.collect", return_value=[person]), \
                    patch("app_core.overtime_browser.read_red_days", return_value=[6]), \
                    patch.object(rt, "download_monthly_base_csv", side_effect=[data]):
                return process(task, {"乙": ("x","y")}, None, lambda *_:None, lambda _:None, lambda:False)
        result = query(history)
        self.assertEqual(result["redDays"], [6])
        p = result["people"][0]
        self.assertEqual(p["top"], top)
        self.assertIn("Excel輪休基準表與勤務系統整日假別不同：1、2 日（班表：上班、輪休）",p["warnings"])
        self.assertIn("1日班表來源差異：Excel 上班，GSheet 輪休",p["warnings"])
        single = history.replace("星期,2\n,,,,甲", "星期,甲")
        for data in (history, single, history.replace("星期,2", "星期,")):
            self.assertEqual(query(data, "03")["people"][0]["warnings"], p["warnings"])
        for item in (query(single.replace("星期,甲","星期,甲,甲")), query(single.replace("星期,甲","星期,乙")),
                     query(single.replace(",休",",未知")), query(history.rsplit("\n",1)[0]), query(OSError())):
            self.assertIn("歷史紀錄區", " ".join(item["people"][0]["warnings"]))
            self.assertIn(p["warnings"][1],item["people"][0]["warnings"])
            self.assertEqual(item["people"][0]["top"], top)

    def test_red_calendar(self):
        from app_core.overtime_browser import calendar_days
        rows = "國定假日匯入\n日期\n"+"".join(f"2026/12/{i:02}\n" for i in (5,6,12,13,19,20,25,26,27))
        self.assertEqual(calendar_days(rows,115,12),[5,6,12,13,19,20,25,26,27])
        self.assertEqual(calendar_days(rows,116,12),[])
        self.assertEqual(calendar_days("2026/12/19",115,12),[])

    def test_collect_handles_monthly_base_notice(self):
        from unittest.mock import Mock, patch
        from selenium.common.exceptions import UnexpectedAlertPresentException
        from app_core.overtime_browser import collect
        driver = Mock()
        driver.execute_script.side_effect = [True, "目前編輯月份為: 115年12月", "目前編輯月份為: 115年12月",
                                             [(["新坡分隊","隊員","甲","1","2"], ["△"]*31), ([], [""]*31)]]
        driver.find_elements.return_value = []
        with patch("app_core.overtime_browser.background_driver", return_value=driver), \
                patch("duty_rehearsal.login"), patch("rest_time_automation.open_ap", side_effect=UnexpectedAlertPresentException()), \
                patch("rest_time_automation.acknowledge_base_page_alert", side_effect=[True, False]) as notice, \
                patch("app_core.overtime_browser.sync_attendance") as sync, patch("app_core.overtime_browser.query_statistics"):
            result = collect(115, 12, ("demo","mock"), None, lambda text:None, lambda:False)
        sync.assert_called_once()
        self.assertEqual(result[0].name, "甲")
        self.assertEqual(notice.call_count, 2)

    def test_fixed_monthly_workbook(self):
        from unittest.mock import patch
        from qt_app.overtime_dialog import fixed_workbook
        with patch("pathlib.Path.is_file", side_effect=[OSError(), True]):
            self.assertEqual(fixed_workbook(115, 12).parts[-3:], ("115", "12月", "新坡勤務表115年12月.xlsm"))
        with patch("pathlib.Path.is_file", return_value=False):
            self.assertIsNone(fixed_workbook(115, 11))

    def test_daily_codes_and_identity(self):
        from app_core.overtime import reports, pending_days
        from app_core.overtime_browser import parse_base
        top = ["△", "補", "△8", "連補", "❤", "消", "補9\n補3", "差假"]
        row = ["新坡分隊", "隊員", "測 試", "0", "0"]
        person, = parse_base([(row, top), ([], [""]*8)], 8)
        self.assertEqual(person.name, "測試")
        self.assertFalse(pending_days(person))
        self.assertNotIn("假別或事由待核", reports(person, 12, defaults(115))[1])
        person.top[:2] = ["公", "未知"]
        self.assertIn("事由待補", reports(person, 12, defaults(115))[1])
        self.assertIn("假別或事由待核", reports(person, 12, defaults(115))[1])
        row[2] = "tyfd00000"
        with self.assertRaises(ValueError):
            parse_base([(row, top), ([], [""]*8)], 8)

    def test_rest_on_rotation_day_is_error_not_a_transfer(self):
        from app_core.overtime import rest_days, reports, pending_days
        p = Person("測試甲", "隊員", ["○\n休0\n停2", "○停2", "休0", "連○休4", "⊙休2"],
                   ["停2", "停2", "", "", ""], number="2", plan={3:2,4:4})
        gaps, capacity, notes = rest_days(p, defaults(115))
        self.assertEqual(gaps, {3:2})
        self.assertEqual(capacity, {})
        self.assertNotIn(2, notes)
        for day in (1,4,5):
            self.assertIn("登打錯誤", notes[day])
        self.assertEqual(pending_days(p), {1,2})
        self.assertIn("12/01 停休2小時", reports(p,12,defaults(115))[2])
        self.assertIn("登打錯誤", audit(p,defaults(115))[0])
        p.moves = [(1,4,2,"救護")]
        self.assertIn("遞補無效", audit(p,defaults(115))[0])

    def test_rules(self):
        self.assertEqual(defaults(116)["monthly"], 3)
        self.assertEqual(defaults(117)["monthly"], 3)
        self.assertEqual(defaults(115)["monthly"], 2)

    def test_combined_leave_requires_matching_complete_detail(self):
        from app_core.overtime_browser import combined_rows, public_periods
        body="外勤人員綜合請假單 單位 新坡分隊 職稱 隊員 申請人 甲 預定請假期間"
        period="2026-12-03 12:00 ~ 2026-12-03 20:00"
        rows=[["起迄時間","職務代理人","假別"],
              ["開始時間2026-12-03 12:00\n結束時間2026-12-03 17:00\n共計 5 時","乙","加班(停休)補休"],
              ["開始時間2026-12-03 17:00\n結束時間2026-12-03 20:00\n共計 3 時","乙","超勤補休"]]
        def parse(text, detail):
            return combined_rows(text, detail, "甲", "abc", period)
        self.assertEqual(public_periods(parse(body,rows),"甲",115,12,{3:"補"}),{3:["12-17","17-20"]})
        self.assertFalse(parse(body.replace("甲","乙"),rows))
        self.assertFalse(parse(body,rows[:-1]))
        self.assertFalse(parse(body,rows+rows[1:]))

    def test_unmatched_hourly_diagnostics(self):
        from app_core.overtime_browser import public_periods
        notes=[]
        rows=[["999111","新坡分隊","甲","超勤補休","個人事由","2026-12-03 12:00 ~ 2026-12-03 17:00","核准",""],
              ["999222","新坡分隊","甲","加班(停休)補休","","2026-12-03 12:00 ~ 2026-12-03 15:00","核准",""]]
        self.assertFalse(public_periods(rows,"甲",115,12,{3:"補"},notes))
        self.assertIn("重疊","".join(notes))
        self.assertNotRegex("".join(notes),"甲|事由|999")
        notes.clear()
        self.assertFalse(public_periods([],"甲",115,12,{3:"補"},notes))
        self.assertIn("未見當日","".join(notes))

    def test_actual_leave_labels(self):
        from app_core.overtime_browser import public_periods
        for kind,symbol in [("超勤補休","補"),("加班(停休)補休","補"),("休假/慰勞假","△")]:
            row=["1","新坡分隊","甲",kind,"2026-12-03 12:00 ~ 2026-12-03 20:00","核准",""]
            self.assertEqual(public_periods([row],"甲",115,12,{3:symbol}),{3:["12-20"]})
            self.assertFalse(public_periods([row[:3]+["加班(停休)"]+row[4:]],"甲",115,12,{3:symbol}))
            row.insert(4,"")
            self.assertEqual(public_periods([row],"甲",115,12,{3:symbol}),{3:["12-20"]})
            row[-2]="補登"
            self.assertFalse(public_periods([row],"甲",115,12,{3:symbol}))

    def test_departure_approved_and_split(self):
        from app_core.overtime import departure
        from app_core.overtime_browser import public_periods
        from qt_app.overtime_dialog import process
        from unittest.mock import patch
        for no,code,low in [("5","△","△"),("14","△","△"),("7","補","補8"),("27","補","補5\n補3")]:
            kind = "補休" if code=="補" else "請休"
            p=Person("甲","隊員",[code+"8\n休12"],[low],number=no,
                     details={1:[(kind,"12–20","8",""),("休息","20–08","12","")]},
                     duty_slots={1:[8,9,10,11]})
            self.assertEqual("",departure(p,1))
            spans=["12:00~17:00","17:00~20:00"] if no=="27" else ["12:00~20:00"]
            rows=[[str(i),"新坡分隊","甲",kind,"","2026-12-01 "+v,"核准",""] for i,v in enumerate(spans)]
            rows.append(["x","新坡分隊","乙",kind,"","2026-12-01 12:00~20:00","核准",""])
            def lookup(*args):
                args[8].update(public_periods(rows,"甲",115,12,args[7]))
                return {}
            with patch("qt_app.overtime_dialog.collect",return_value=[p]),patch("qt_app.overtime_dialog.personal",side_effect=lookup):
                result=process(dict(action="query",month="115-12",leader="乙"),{"乙":None},None,
                               lambda *_:None,lambda *_:None,lambda:False)
            self.assertEqual(result["people"][0]["notes"],{})
            self.assertEqual(departure(p,1),"")
            p.duty_slots[1].append(12)
            self.assertIn("Excel",departure(p,1))
            p.hourly_leave[1]=["12-16","17-21"]
            self.assertIn("不符",departure(p,1))

    def test_sheet_credit_and_monthly_extra_are_separate(self):
        p=Person("甲","隊員",["休0","休4"],["",""],plan={1:2,2:4},workdays=2,rest_total=4)
        p.moves=[[1,2,2,"火警"]]
        p.rest_sheet=[[1,2,"火警",2]]
        p.rest_changes=[[1,[30,31],"missed","火警","2026-12-01","2026-12-02"],
                        [2,[26,27],"paid","火警","2026-12-01","2026-12-02"]]
        p.details={1:[["休息","06–06","0",""]],2:[["休息","00–04","4",""]]}
        summary,_=audit(p,defaults(115))
        self.assertIn("已補足",summary)
        self.assertIn("總時數不足",summary)
        p.rest_changes.pop()
        self.assertIn("遞補無效",audit(p,defaults(115))[0])

    def test_four_hour_deficit(self):
        p=Person("甲","小隊長",["休0","休6","休6"],[""]*3,plan={1:4,2:6,3:6})
        p.moves=[[1,2,2,"救護"],[1,3,2,"救護"]]
        self.assertIn("已補足",audit(p,defaults(116))[0])
        p.moves[0][2]=3
        self.assertIn("無效",audit(p,defaults(116))[0])

    def test_review_installments(self):
        import openpyxl
        from app_core.overtime_browser import read_changes
        from unittest.mock import patch
        for dates,periods,expected in [("12/5\n12/8","14-15\n18-19",[5,8]),("12/5","14-15",[5,0]),
                                        ("12/5\n12/8","14-16\n18-19",[])]:
            wb=openpyxl.Workbook()
            wb.active.title="115年"
            wb.active.append(["姓名","日期","未休時段","時數","原因","補回日期","補回時段"])
            wb.active.append(["甲","12/3","08-10",2,"救護",dates,periods])
            p=Person("甲","隊員",[""]*31,[""]*31)
            p._rest_slots={3:[8,9],5:[8,9,14,15],8:[8,9,18]}
            with patch("app_core.overtime_browser.export_book",return_value=(wb,"id")):
                read_changes("id",[p],115,12)
            self.assertEqual([r[3] for r in p.rest_sheet],expected)
            self.assertEqual([h for r in p.rest_changes if r[2]=="missed" for h in r[1]], [8,9] if expected else [])

    def test_match_fire_days_against_excel(self):
        from app_core.overtime_browser import read_changes
        from unittest.mock import patch
        import openpyxl
        def read(src,to,plan):
            book=openpyxl.Workbook()
            sheet=book.active
            sheet.title="115年"
            sheet.append(["姓名","未休日期","未休時段","時數","原因","補回日期","補回時段"])
            sheet.append(["甲",src,"06-08",2,"火警",to,"04-06"])
            p=Person("甲","隊員",[""]*31,[""]*31)
            p._rest_slots=plan
            with patch("app_core.overtime_browser.export_book",return_value=(book,"id")):
                read_changes("id",[p],115,12)
            return p
        plan={5:[30,31],11:[28,29,30,31]}
        for src,to in [("12/05","12/11"),("12/06","12/12"),("12/06","12/11")]:
            p=read(src,to,plan)
            self.assertEqual(p.rest_sheet,[[5,2,"火警",11]])
            self.assertEqual([r[0] for r in p.rest_changes],[5,11])
        self.assertFalse(read("12/05","12/11",{**plan,4:[30,31]}).rest_sheet)
        for ambiguous in ({**plan,5:[30]},{**plan,5:[8,9]}):
            p=read("12/05","12/11",ambiguous)
            self.assertFalse(p.rest_changes)
            self.assertIn("待核",p.warnings[0])
        self.assertFalse(read("12/05","12/11",{5:[30,31],11:[28,29]}).rest_changes)
        self.assertEqual(read("12/05","12/11",{**plan,10:[28,29,30,31],11:[28,29]}).rest_sheet,
                         [[5,2,"火警",10]])
        p=read("11/27","12/01",{1:[28,29,30,31]})
        self.assertEqual(p.rest_changes[0][:3],[1,[28,29],"return"])

    def test_repayment_safety(self):
        from app_core.overtime_browser import read_changes
        from unittest.mock import patch
        import openpyxl
        def check(repayments,plans,edges=None):
            book=openpyxl.Workbook()
            sheet=book.active
            sheet.title="115年"
            sheet.append(["姓名","未休日期","未休時段","時數","原因","補回日期","補回時段"])
            for i,(day,span) in enumerate(repayments,1):
                sheet.append(["甲",f"12/{i}","12-13",1,"勤務",day,span])
            p=Person("甲","隊員",[""]*31,[""]*31)
            p._rest_slots={1:[12,13],2:[12,13],**plans}
            with patch("app_core.overtime_browser.export_book",return_value=(book,"id")):
                read_changes("id",[p],115,12,edges)
            return p
        both=[("12/7","16-17"),("12/7","17-18")]
        self.assertEqual(len(check(both,{7:[14,15,16,17]}).rest_sheet),2)
        for p in (check(both,{7:[15,16,17]}),check([both[0]]*2,{7:[14,15,16,17]}),
                  check([("12/7","18-19")],{7:[14,15,16,17]}),check([("1/5","12-13")],{})):
            self.assertTrue(p.warnings)
            self.assertFalse(p.rest_changes)
        p=check([("1/5","12-13")],{},{"2027-01-05":{"甲":[12,13,14]}})
        self.assertEqual(p.rest_changes[0][2],"away")

    def test_calendar_changes(self):
        from app_core.overtime_browser import read_changes
        from unittest.mock import patch
        import openpyxl
        book=openpyxl.Workbook()
        for year in [115,116]:
            sheet=book.create_sheet(f"{year}年")
            sheet.append(["","姓名","未休日期(勤務表日)","未休時段","時數","原因","補回日期（勤務表日）","補回時段"])
        book["115年"].append(["","甲","12/01","06-08",2,"火警","12/02","05-07"])
        book["115年"].append(["","甲","12/01","08-09",1,"救護","12/03","05-06"])
        book["115年"].append(["","甲","11/26","16-18",2,"訓練","12/01","04-06"])
        book["116年"].append(["","甲","01/01","06-08",2,"勤務","01/03","06-08"])
        def query(month):
            p=Person("甲","隊員",[""]*31,[""]*31)
            p._rest_slots={26:[16,17],30:[28,29,30,31]} if month==11 else {1:[8,9,29,30],2:[29,30,31],31:[30,31]}
            edges={"2026-12-02":{"甲":[]},"2026-12-01":{"甲":[8,9,29,30]},"2027-01-03":{"甲":[]},"2027-01-02":{"甲":[28,29,30,31]},"2026-11-30":{"甲":[28,29,30,31]},"2027-01-01":{"甲":[]}}
            with patch("app_core.overtime_browser.export_book",return_value=(book,"id")):
                read_changes("id",[p],115,month,edges)
            return p
        november=query(11)
        self.assertEqual(november.rest_changes[0][:3],[30,[30,31],"away"])
        self.assertEqual(november.rest_sheet,[[26,2,"訓練",30]])
        p=query(12)
        self.assertEqual(p.rest_sheet,[[1,1,"救護",2]])
        self.assertEqual([r[:3] for r in p.rest_changes],[[1,[29,30],"return"],[1,[8],"missed"],
            [2,[29],"paid"],[31,[30,31],"away"]])

    def test_duty_boundary_and_carried_credit(self):
        from app_core.overtime_browser import calendar_span
        from app_core.overtime import rest_days
        from datetime import date
        civil = date(2026,12,1)
        self.assertEqual(calendar_span(civil,"06-08"),(date(2026,11,30),[30,31]))
        self.assertEqual(calendar_span(civil,"08-10"),(civil,[8,9]))
        self.assertEqual(calendar_span(civil,"23-01"),(civil,[23,24]))
        with self.assertRaises(ValueError):
            calendar_span(civil,"07-09")
        p=Person("甲","隊員",["休3"],[""],plan={1:3})
        p.rest_changes=[[1,[29],"return","救護","2026-11-27","2026-12-02"]]
        self.assertEqual(rest_days(p,defaults(115))[1].get(1,0),0)

    def test_changes_by_year(self):
        from app_core.overtime_browser import read_changes
        from unittest.mock import patch
        import openpyxl
        book=openpyxl.Workbook()
        sheet=book.active
        sheet.title="116年"
        sheet.append(["日期","姓名","未休時段","原因","補回日期"])
        sheet.append(["116/12/1","甲","2200-0200","火警","12/3"])
        sheet.append(["12/5","甲","08-10","救護","117/1/2"])
        p=Person("甲","小隊長",[],[])
        with patch("app_core.overtime_browser.export_book",return_value=(book,"id")):
            read_changes("id",[p],116,12)
        self.assertEqual(p.rest_sheet,[[1,4,"火警",3],[5,2,"救護",0]])
        self.assertIn("跨月",p.warnings[0])

    def test_transfer(self):
        p = Person("甲", "隊員", ["休0", "休4", "休4", "⊙", "⊙"], [""]*5)
        p.plan = {1:2, 2:4, 3:4}
        self.assertIn("待補", audit(p, defaults(115))[0])
        p.moves = [(1,2,2,"出勤")]
        self.assertIn("已補", audit(p, defaults(115))[0])
        p.moves.append((1,3,2,"出勤"))
        self.assertIn("無效", audit(p, defaults(115))[0])

    def test_missing(self):
        self.assertIn("待", classify(2, [], []))
        self.assertIn("補休", classify(2, [(2,0)], []))
        self.assertIn("超勤", classify(2, [(2,0)], [(2,"超勤加班費")]))
        self.assertIn("待", classify(2, [(2,1)], []))

    def test_extract(self):
        from app_core.overtime_browser import parse_base, attach_stats
        rows = [(["新坡分隊","隊員","甲","2","4"], ["休0","休4","○\n停1"]), ([], ["","","停1"])]
        people = parse_base(rows, 3)
        attach_stats(people, [["115/11/03","新坡分隊","隊員","甲","1","0"]],115,11)
        self.assertEqual(people[0].stats, {3:[(1,0)]})
        with self.assertRaises(ValueError):
            parse_base(rows[:1], 3)
        with self.assertRaises(ValueError):
            attach_stats(people, [["115/12/03","新坡分隊","隊員","甲","1","1"]],115,11)

    def test_training_does_not_duplicate_mixed_warning(self):
        from app_core.overtime import rest_days
        p=Person("甲","隊員",["公4休1公4休15","補8休12","○休0","公4休0"],["公11","補8","","公4"])
        p.notices={d:[{"state":"符合"}] for d in (1,3,4)}
        p.details={2:[("補休","12–20","8",""),("休息","20–08","12","")]}
        p.hourly_leave={2:["12-20"]}
        p.duty_slots={2:[8,9,10,11]}
        gaps,capacity,notes=rest_days(p,defaults(115))
        self.assertEqual(set(notes),{3,4})
        self.assertEqual(gaps,{4:2})
        self.assertFalse(capacity)

    def test_fire_day_leave(self):
        from app_core.overtime_browser import public_periods
        rows = [[str(d),"新坡分隊","甲","公假","訓練",f"2026-12-{d:02} 06:00 ~ 2026-12-{d:02} 19:00","核准",""] for d in (8,9,10)]
        result = public_periods(rows,"甲",115,12,{7:"公2",8:"公11 公2",9:"公11 公2",10:"公11"})
        self.assertEqual(result,{7:["翌日 06-08"],8:["08-19","翌日 06-08"],9:["08-19","翌日 06-08"],10:["08-19"]})

    def test_approved_repeated_hours_and_last_minute(self):
        from app_core.overtime_browser import public_periods
        def record(a,b):
            return ["a","新坡分隊","甲","公假","",f"2026-12-{a} ~ 2026-12-{b}","核准",""]
        def query(rows, wanted):
            return public_periods(rows,"甲",115,12,wanted)
        self.assertEqual(query([record("17 07:00","17 07:59")],{16:"公1"}),{16:["翌日 07-07:59"]})
        self.assertFalse(query([record("17 07:00","17 07:58")],{16:"公1"}))
        days = {i:"公11" for i in range(14,19)}
        block = [record("14 08:00","18 19:00")]
        self.assertEqual(query(block,days),{i:["08-19"] for i in days})
        self.assertNotIn(14,query(block,{14:"公11",18:"公11"}))
        cross = [record("08 06:00","10 19:00")]
        self.assertEqual(query(cross,{7:"公2",8:"公11 公2",9:"公11 公2",10:"公11"}),
                         {7:["翌日 06-08"],8:["08-19","翌日 06-08"],9:["08-19","翌日 06-08"],10:["08-19"]})
        self.assertEqual(query([record("08 08:00","08 19:00"),record("09 06:00","09 08:00")],
                               {8:"公11 公2"}),{8:["08-19","翌日 06-08"]})
        self.assertEqual(query([record("13 18:00","15 07:59")],{13:"公14",14:"公"}),
                         {13:["18-翌日 08"],14:["08-翌日 07:59"]})

    def test_fire_day_start_date_on_approved_range(self):
        from app_core.overtime_browser import public_periods
        def query(period,wanted):
            rows = [["1","新坡分隊","甲","公假","",period,"核准",""]]
            return public_periods(rows,"甲",115,12,wanted)
        course = "2026-12-07 06:00 ~ 2026-12-10 19:00"
        wanted = {7:"公2",8:"公11 公2",9:"公11 公2",10:"公11"}
        self.assertEqual(query(course,wanted),{7:["翌日 06-08"],8:["08-19","翌日 06-08"],
                                               9:["08-19","翌日 06-08"],10:["08-19"]})
        self.assertEqual(query("2026-12-16 07:00 ~ 2026-12-17 18:00",{16:"公1",17:"公10"}),
                         {16:["翌日 07-08"],17:["08-18"]})
        self.assertNotIn(7,query(course,wanted | {8:"公11"}))
        self.assertNotIn(7,query(course,wanted | {6:"公2"}))

    def test_travel_without_personal_time_keeps_notice_for_review(self):
        from app_core import overtime_browser as browser
        from unittest.mock import patch
        p=Person("甲","隊員",["休14","公8"],["公14","公10"])
        p.details[2]=[["公假","08–16","8","受訓"]]
        with patch.object(browser,"notice_link",True),patch.object(browser,"notice_rows",return_value=[]), \
                patch.object(browser,"notice_match",side_effect=lambda *args:dict(source="a",state="符合")):
            browser.check_notices([p],115,12,lambda _:None,lambda:False)
            self.assertEqual(p.notices[1][0]["state"],"路程待確認")
            self.assertEqual(p.notices[2][0]["state"],"符合")

    def test_notice_corrected_and_missing(self):
        from app_core import overtime_browser as browser
        from unittest.mock import patch
        source = ("115-12",11,7,"a"*36,"防火宣導進階班訓練","12月14日至18日。核予工時時段分別為共識營8至12時、13至17時及訓練日9至12時、13至18時。")
        p = Person("甲","隊員",[""]*15+["公3外5"],[""]*15+["公11"])
        p.details[16]=[["公假","09–12","3","115年宣導進階班訓練"],["外宿","13–18","5","115年宣導進階班訓練"]]
        def check():
            browser.check_notices([p],115,12,lambda _:None,lambda:False)
            return p.notices[16][0]["state"]
        with patch.object(browser,"notice_link",True),patch.object(browser,"notice_rows",return_value=[source]) as read:
            self.assertEqual(check(),"工時不符")
            p.details[16][1][0]="公假"
            self.assertEqual(check(),"符合")
            read.return_value=[]
            self.assertEqual(check(),"查無通報")
            read.side_effect=TimeoutError
            self.assertEqual(check(),"通報讀取不完整")

    def test_attachment_only_never_logs_into_personal_portal(self):
        from unittest.mock import patch
        from qt_app import overtime_dialog as q
        p=Person("甲","隊員",["公3"],["公10"],"3")
        p.details={1:[["公假","09–12","3","課程"]]}
        p.notices={1:[dict(state="工時待確認",hours=[])]}
        old={"people":[q.snapshot(p,12,defaults(115))],"month":"115-12"}
        with patch.object(q,"personal") as login,patch.object(q,"collect") as duty,patch(
                "app_core.overtime_browser.supplement_signed_hours") as scan:
            q.process(dict(action="signed",index=0,day=1,month="115-12",previous=old),{},None,None,lambda x:None,lambda:False)
            scan.assert_called_once()
            login.assert_not_called()
            duty.assert_not_called()

    def test_signed_notice_rejects_unread_ambiguous_and_wrong_day(self):
        from app_core.overtime_browser import signed_record, signed_schedule
        ref=dict(month="115-11",tab=27,title="事故安全官複訓")
        row=dict(date="115-11-27",subject=ref["title"],isUnread=False)
        self.assertIs(signed_record([row],ref),row)
        self.assertIsNone(signed_record([dict(row,isUnread=True)],ref))
        self.assertIsNone(signed_record([row,row],ref))
        self.assertIsNone(signed_record([dict(row,date="115-11-26")],ref))
        pages=["115年度事故安全官複訓，115年12月4日及11日。工時計算為7小時。","",
               "本案得核予工時時段為9至12時、13時至17時，並設定傳閱。"]
        for d in (4,11):
            self.assertEqual(signed_schedule(pages,"事故安全官複訓",115,12,d),(3,["09-12","13-17"]))
        self.assertFalse(signed_schedule(pages,"事故安全官複訓",115,12,5))
        self.assertFalse(signed_schedule(pages,"其他人員訓練",115,12,4))
        self.assertFalse(signed_schedule(pages+["核予工時時段為8至12時。"],"事故安全官複訓",115,12,4))
        self.assertFalse(signed_schedule(pages[:1],"事故安全官複訓",115,12,4))

    def test_public_reason_fallback(self):
        from app_core import overtime_browser as browser
        from unittest.mock import patch
        source=("115-11",25,10,"a"*36,"115年度化災搶救基礎班","第二梯次12月8日至10日，每日6時至19時公假。工時計算：每日8時至12時、13時至17時。")
        rows=[["1","新坡分隊","甲","公假","化學災害搶救基礎班訓練","2026-12-09 08:00 ~ 19:00","核准",""]]
        reasons={}
        spans=browser.public_periods(rows,"甲",115,12,{9:"公11"},reasons=reasons)
        self.assertEqual(reasons,{9:rows[0][4]})
        denied={}
        browser.public_periods(rows,"乙",115,12,{9:"公11"},reasons=denied)
        self.assertFalse(denied)
        p=Person("甲","隊員",["○"]*8+["連公"],[""]*8+["公11"],public_leave=spans,
                 details={9:[["連休(公假)","08–20","8",""]]})
        with patch.object(browser,"notice_link",True),patch.object(browser,"notice_rows",return_value=[source]):
            browser.check_notices([p],115,12,lambda _:None,lambda:False,{"甲":reasons})
            self.assertEqual(p.notices[9][0]["state"],"符合")
            self.assertEqual(p.notices[9][0]["hours"],["08-12","13-17"])
            browser.check_notices([p],115,12,lambda _:None,lambda:False,{"甲":{9:"其他班別"}})
            self.assertEqual(p.notices[9][0]["state"],"符合")
        self.assertFalse(browser.full_public_day(p.details[9],["08-12","13-16"]))
        self.assertFalse(browser.full_public_day(p.details[9],["08-13","12-16"]))

    def test_sheet_search_includes_title_only(self):
        from app_core import overtime_browser as browser
        from unittest.mock import patch
        from openpyxl import Workbook
        book=Workbook()
        for day in range(1,32):
            book.create_sheet(f"{day}號")
        book["18號"]["D4"]="安全官複訓"
        with patch.object(browser,"notice_link",return_value="test"),patch.object(
                browser,"export_book",return_value=(book,"a"*30)):
            self.assertEqual(browser.notice_rows(115,12),[])
            self.assertEqual(browser.notice_rows(115,12,include_titles=True),
                             [("115-12",18,4,"a"*30,"安全官複訓","")])

    def test_notice_keyword_search(self):
        from qt_app import overtime_dialog as q
        from app_core import overtime_browser as browser
        from unittest.mock import patch
        ticket=dict(token="abc",lease="def",month="115-01",months=["115-01","114-12"],keyword="安全官 Ａ班")
        calls=[]
        def send(data):
            calls.append(data)
            if data["action"]=="claim":
                self.assertTrue(data["noticeSearch"])
                return {"noticeSearch":ticket}
        rows=[("114-12",18,4,"b"*30,"安全官複訓","A班\n辦理日期：115年1月17日\n公假時段：7時至18時\n核予工時：9時至12時及13時至16時\n電話12345678"),
              ("114-12",18,5,"b"*30,"安全官其他","B班")]
        with patch.object(browser,"notice_rows",side_effect=[OSError(),rows]),patch.object(q,"personal") as login:
            q.execute_one(send,{},None,None,lambda:False,channel="independent")
            login.assert_not_called()
        reply=calls[-1]
        self.assertEqual(reply["action"],"noticeSearchResult")
        self.assertEqual(reply["missing"],["115-01"])
        self.assertEqual(len(reply["hits"]),1)
        self.assertEqual(reply["hits"][0]["day"],17)
        self.assertEqual(reply["hits"][0]["hours"],["09-12","13-16"])
        self.assertNotIn("12345678",str(reply))

    def test_local_notice_job_no_duty_login(self):
        from qt_app import overtime_dialog as q
        from unittest.mock import patch
        job={"token":"demo","lease":"one","month":"115-12"}
        calls=[]
        def send(payload):
            calls.append(payload)
            if payload["action"]=="claim":
                self.assertTrue(payload["noticeOcr"])
                return {"noticeOcr":job}
            if payload["action"]=="ocrChunk":
                return dict(size=3,chunk="YWJj")
        with patch.object(q,"local_notice_text",side_effect=OSError),patch.object(q,"personal") as login:
            q.execute_one(send,{},None,None,lambda:False,channel="independent")
            login.assert_not_called()
        self.assertEqual([r["action"] for r in calls],["claim","ocrChunk","ocrResult"])
        self.assertEqual(calls[-1]["fields"],{})

    def test_notice_screenshot_fields(self):
        from qt_app.overtime_dialog import notice_fields
        text = ("【重要】115年度職業安全衛生對策共識營第4梯次\n辦理日期：115年12月17日（星期四）上午9時至下午4時。"
                "請於115年11月11日前提交。公假時段：請依規定覈實辦理公假登記，時間為7時至18時（人事室）。"
                "核予工時：本案得核予工時時段為9時至12時及13時至16時，合計6小時。")
        fields=notice_fields(text,"115-12")
        self.assertEqual((fields["day"],fields["leave"],fields["hours"]),(17,"07-18",["09-12","13-16"]))
        self.assertNotIn("day",notice_fields(text,"115-11"))
        self.assertFalse(notice_fields("報名截止115年12月5日，公假07-18","115-12").get("hours"))

    def test_notice_matching(self):
        from app_core.overtime_browser import notice_match
        source = ("115-11",25,10,"a"*36,"115年度化災搶救基礎班","第二梯次12月8日至10日，每日6時至19時公假。工時計算：每日8時至12時、13時至17時。")
        rows = [("輪休公假","08–12","4","化學災害搶救基礎班訓練"),("輪休公假","13–17","4","化學災害搶救基礎班訓練")]
        def match(d, entries):
            return notice_match([source],115,12,d,"化學災害搶救基礎班訓練",entries)
        self.assertEqual(match(9,rows)["state"],"符合")
        self.assertEqual(match(9,rows[:1])["state"],"工時不符")
        self.assertEqual(match(12,rows)["state"],"查無通報")

    def test_role_hours_require_explicit_assignment(self):
        from app_core.overtime_browser import notice_match
        source=("115-11",25,10,"a"*36,"化災搶救基礎班","12月8日\n學員工時9至12時\n教官工時8至12時")
        def check(reason):
            return notice_match([source],115,12,8,"化災搶救基礎班"+reason,[("公假","08–12","4","")])["state"]
        self.assertEqual(check("教官"),"符合")
        self.assertEqual(check(""),"工時不符")
        self.assertEqual(check("助教"),"查無通報")

    def _completed_document_driver(self, sent_dates=("2026-11-01", "2026-12-31")):
        from unittest.mock import MagicMock
        driver = MagicMock()
        driver.window_handles = ["portal", "attendance"]
        urls = {"portal": "https://oa.tyfd.gov.tw/", "attendance": "https://flow.tyfd.gov.tw/EIP/"}

        def switch(handle):
            driver.current_url = urls[handle]

        driver.switch_to.window.side_effect = switch
        driver.execute_script.return_value = urls["attendance"]
        body = driver.find_element.return_value
        body.text = "新坡分隊 甲 2026-12-13 已結案文件列表 文件代號 簽核狀態"
        start, end, submit = MagicMock(), MagicMock(), MagicMock()
        start.get_attribute.return_value, end.get_attribute.return_value = sent_dates

        def elements(by, selector):
            self.assertNotIn("label", selector)
            if "_sdate" in selector:
                return [start]
            if "_edate" in selector:
                return [end]
            if "_Button_Submit" in selector:
                return [submit]
            if "Page" in selector or selector in ("tr", "login_name"):
                return []
            return [MagicMock()]

        driver.find_elements.side_effect = elements
        return driver, submit

    def test_completed_records_with_all_forms_preselected(self):
        from unittest.mock import patch
        from app_core import overtime_browser as browser
        driver, submit = self._completed_document_driver()
        row = ["1", "新坡分隊", "甲", "公假", "", "2026-12-01 08:00 ~ 18:00", "核准", ""]
        with patch.object(browser, "table_rows", return_value=[row]):
            for wanted in ({}, {2: 1}):
                periods = {}
                browser.completed_records(driver, "甲", 115, 12, wanted, lambda: None, {1: "公10"}, periods)
                self.assertEqual(periods, {1: ["08-18"]})
                submit.click.assert_called_once()
                submit.reset_mock()

    def test_dashboard_opens_single_visible_tile_only_after_login_and_waits_for_shell(self):
        from unittest.mock import Mock, patch
        from app_core import overtime_browser as b
        driver, tile, hidden = Mock(), Mock(), Mock()
        driver.window_handles = ["oa"]
        urls = {"oa": "https://oa.tyfd.gov.tw/login.php"}
        driver.switch_to.window.side_effect = lambda h: setattr(driver, "current_url", urls[h])
        hidden.is_displayed.return_value = False
        for control in (tile, hidden):
            control.find_elements.return_value = [Mock(text="差勤管理作業")]

        def controls(by, selector):
            if "megaMenuItemA" in selector:
                return [hidden, tile]
            if selector.startswith("frame[") and driver.current_url.endswith("main.resource.aspx"):
                return [Mock()]
            return []

        def drive(condition):
            self.assertFalse(condition(driver))
            tile.click.assert_not_called()
            urls["oa"] = "https://oa.tyfd.gov.tw/company/tyfd_dashboard/tyfd_dashboard.php"
            self.assertFalse(condition(driver))
            tile.click.assert_called_once()
            driver.window_handles.append("flow")
            urls["flow"] = "https://flow.tyfd.gov.tw/EIP/Login/OAKloginSSO.aspx"
            self.assertFalse(condition(driver))
            urls["flow"] = "https://flow.tyfd.gov.tw/EIP/main.resource.aspx"
            self.assertTrue(condition(driver))

        driver.find_elements.side_effect = controls
        with patch.object(b, "WebDriverWait") as wait:
            wait.return_value.until.side_effect = drive
            b.wait_for_attendance(driver, lambda: None, 180)
            wait.return_value.until.assert_called_once()
        tile.click.assert_called_once()
        hidden.click.assert_not_called()

    def test_dashboard_ambiguous_tiles_and_other_hosts_are_not_clicked(self):
        from unittest.mock import Mock, patch
        from app_core import overtime_browser as b
        driver, tile = Mock(), Mock()
        driver.window_handles = ["oa"]
        tile.find_elements.return_value = [Mock(text="差勤管理作業")]
        def drive(condition):
            for host, tiles in (("oa.tyfd.gov.tw", [tile, tile]), ("oa.tyfd.gov.tw.example.invalid", [tile])):
                driver.find_elements.side_effect = lambda by, s: tiles if "megaMenuItemA" in s else []
                driver.current_url = "https://" + host + "/company/tyfd_dashboard/tyfd_dashboard.php"
                self.assertFalse(condition(driver))
        with patch.object(b, "WebDriverWait") as wait:
            wait.return_value.until.side_effect = drive
            b.wait_for_attendance(driver, lambda: None)
            wait.return_value.until.assert_called_once()
        tile.click.assert_not_called()

    def test_trial_reads_only_selected_day_and_closes_without_saved_logins(self):
        from datetime import date
        import runpy
        from unittest.mock import patch
        from app_core import overtime_browser as browser
        trial = runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts/overtime_attendance_trial.pyw"))
        driver, submit = self._completed_document_driver()
        rows = [["1", "新坡分隊", "甲", "公假", "不應顯示", "2026-12-01 08:00 ~ 18:00", "核准", ""]]
        with patch.object(browser.webdriver, "Chrome", return_value=driver), \
                patch.object(browser, "table_rows", return_value=rows), \
                patch.object(browser, "open_menu", return_value=False) as menu, \
                patch.object(browser, "worker_login") as credentials:
            def run(name="甲", day=1, kind="公假"):
                return trial["run_trial"](name, date(2026, 12, day), kind, lambda: None, lambda _: None)
            self.assertEqual(run(), ["08-18"])
            self.assertEqual(run(day=2), [])
            self.assertEqual(run(kind="補休"), [])
            self.assertEqual(submit.click.call_count, 3)
            with self.assertRaisesRegex(browser.PortalError, "姓名不符"):
                run("乙")
            self.assertEqual(submit.click.call_count, 3)
            self.assertEqual(driver.quit.call_count, 4)
            menu.assert_not_called()
            credentials.assert_not_called()

    def test_supplemental_stop_is_not_a_paid_or_compensatory_approval(self):
        from unittest.mock import patch
        from app_core import overtime_browser as b
        driver, _ = self._completed_document_driver()
        row = ["A", "新坡分隊", "甲", "加班(停休)", "含補休及超勤的文字不可推算用途",
               "2026-12-01 18:00 ~ 2026-12-01 20:00", "補登", ""]
        rows = [row, row]
        for i, value in ((1, "他隊"), (2, "乙"), (3, "超勤"), (6, "取消"), (6, "待簽核"),
                         (5, "2026-11-01 09:00 ~ 2026-11-01 11:00"), (5, "2026-12-01 12:00 ~ 10:00")):
            other = row.copy()
            other[5] = "2026-12-01 12:00 ~ 2026-12-01 14:00"
            other[i] = value
            rows.append(other)
        periods = {}
        with patch.object(b, "table_rows", return_value=rows):
            self.assertEqual(b.completed_records(driver, "甲", 115, 12, {1}, lambda: None,
                                                supplemental=periods), {})
        self.assertEqual(periods, {1: ["18:00–20:00"]})

    def test_supplemental_stop_keeps_prior_evidence_and_distinguishes_missing_day(self):
        from unittest.mock import patch
        from qt_app import overtime_dialog as q
        p = Person("甲", "隊員", ["停2","停2"], ["停2","停2"], "2")
        p.approvals = {1: [(2, "補休", "18:00–20:00", "人工確認")]}
        p.attendance_checked = {"approvals:1": "2026-12-02"}
        raw = dict(q.snapshot(p, 12, defaults(115)), personId="a"*32)
        task = dict(action="verify", index=0, month="115-12", previous={"people":[raw]},
                    _staff={"甲": raw["personId"]})
        def query(*args, **kwargs):
            kwargs["supplemental"][1] = ["18:00–20:00"]
            return {}
        with patch.object(q, "personal", side_effect=query):
            result = q.process(task, {}, None, None, None, lambda:False)["people"][0]
        self.assertEqual(result["approvals"], raw["approvals"])
        self.assertEqual(result["attendance_checked"], raw["attendance_checked"])
        self.assertTrue(any("補登核准" in s and "18:00–20:00" in s for s in result["warnings"]))
        self.assertIn("本人補查未見核准列 2 日", result["warnings"])

    def test_trial_supplemental_stop_uses_fire_day_and_displays_pending_purpose(self):
        from datetime import date
        import runpy
        from unittest.mock import patch
        from app_core import overtime_browser as b
        trial = runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts/overtime_attendance_trial.pyw"))
        rows = [["1", "新坡分隊", "甲", "加班(停休)", "無須顯示",
                 "2027-01-01 06:00 ～ 2027-01-01 09:00", "補登核准", ""]]
        for day, span, sent_dates in ((date(2026, 12, 31), "06:00–08:00", ("2026-11-01", "2026-12-31")),
                                      (date(2027, 1, 1), "08:00–09:00", ("2026-12-01", "2027-01-31"))):
            driver, _ = self._completed_document_driver(sent_dates)
            with patch.object(b.webdriver, "Chrome", return_value=driver), patch.object(b, "table_rows", return_value=rows):
                self.assertEqual(trial["run_trial"]("甲", day, "停休", lambda: None, lambda _: None),
                                 [span + "（補登核准，用途待核）"])

    def test_trial_stops_before_browser_on_pause_or_inactive_session(self):
        from datetime import date
        import runpy
        from unittest.mock import patch
        from app_core import overtime_browser as browser
        trial = runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts/overtime_attendance_trial.pyw"))
        with patch.object(browser.webdriver, "Chrome") as launch:
            for state, active in ((None, True), ({"paused": True}, True), ({"paused": False}, False)):
                with self.subTest(state=state, active=active), self.assertRaises(InterruptedError):
                    trial["run_trial"]("甲", date(2026, 12, 1), "停休",
                                       lambda: trial["check_access"](False, lambda: state, lambda: active),
                                       lambda _: None)
            trial["check_access"](False, lambda: {"paused": False}, lambda: True)
            with self.assertRaises(InterruptedError):
                trial["check_access"](True, lambda: {"paused": False}, lambda: True)
            launch.assert_not_called()

    def test_public_leave_from_approved_list(self):
        from app_core.overtime_browser import public_periods
        def row(doc, kind, start, end, name="甲", state="核准"):
            return [doc,"新坡分隊",name,kind,"事由",f"2026-12-01 {start} ~ 2026-12-01 {end}",state,""]
        a = row("a","公假","08:00","18:00")
        b = row("b","公假","20:00","22:00")
        rows = [b,a,a,row("c","公假","09:00","10:00","乙"),row("d","休假","10:00","13:00"),
                row("e","公假","12:00","15:00","甲","取消")]
        self.assertEqual(public_periods(rows,"甲",115,12,{1:"公10\n公2"}),{1:["08-18","20-22"]})
        self.assertEqual(public_periods([a],"甲",115,12,{1:"公10"}),{1:["08-18"]})
        self.assertEqual(public_periods(rows,"甲",115,12,{1:"公2\n公10"}),{1:["20-22","08-18"]})
        self.assertFalse(public_periods([a],"甲",115,11,{1:"公10"}))
        self.assertFalse(public_periods([a],"甲",115,12,{1:"公11"}))
        self.assertFalse(public_periods([a],"甲",115,12,{1:"公10\n公2"}))

    def test_daily_attendance_cache(self):
        import json
        from datetime import date
        from unittest.mock import patch
        from qt_app import overtime_dialog as q
        def fetch(*args,**kw):
            return [Person("甲","隊員",list(top),list(low),"7",plan={1:2})]
        top=["補8休12","公8","○停2","休2"]
        low=["補8","公8","停2",""]
        def lookup(*args,**kw):
            if len(args)>7:
                args[8].update({d:["08-16"] if d==2 else ["12-20"] for d in args[7]})
            return {d:[(2,"補休","08–10","勤務")] for d in args[4]}
        def run(old=None,action="query"):
            task=dict(action=action,index=0,month="115-12",leader="乙",previous=old)
            return json.loads(json.dumps(q.process(task,{"乙":("x","y")},None,lambda *_:"book",None,lambda:False)))
        with patch.object(q,"collect",side_effect=fetch),patch.object(q,"personal",side_effect=lookup) as login,                 patch.object(q,"attendance_today",return_value=date(2026,12,15)) as clock,                 patch("app_core.overtime_browser.check_notices"):
            first=run(run(),"verify")
            self.assertEqual(login.call_count,1)
            clock.return_value=date(2026,12,21)
            top[3]="休4"
            top[0]="補8休10"
            again=run(first)
            self.assertEqual(login.call_count,1)
            self.assertEqual(again["people"][0]["hourly_leave"],{"1":["12-20"]})
            self.assertTrue(again["people"][0]["approvals"])
            top[0]="補7休12"
            low[0]="補7"
            changed=run(again)
            self.assertFalse(changed["people"][0]["hourly_leave"])
            with patch.object(q,"refresh_stop_statistics"):
                changed=run(changed,"missing")
            self.assertEqual(login.call_count,2)
            self.assertFalse(login.call_args.args[4])
            clock.return_value=date(2026,12,22)
            weekly=run(changed)
            self.assertEqual(login.call_count,2)
            self.assertEqual(weekly["people"][0]["approvals"],changed["people"][0]["approvals"])
            run(weekly,"verify")
            self.assertEqual(login.call_count,3)
            self.assertIn(1,login.call_args.args[7])
            clock.return_value=date(2026,12,31)
            end=run(weekly)
            clock.return_value=date(2027,1,1)
            login.side_effect=lambda *a,**k:{}
            cached=run(end)
            self.assertEqual(login.call_count,3)
            self.assertEqual(cached["people"][0]["hourly_leave"],end["people"][0]["hourly_leave"])
            absent=run(cached,"verify")
            self.assertFalse(absent["people"][0]["hourly_leave"])
            self.assertFalse(any(w.startswith(("小時假未見","公假時段待核"))
                                 for w in absent["people"][0]["warnings"]))
            self.assertFalse(absent["people"][0]["approvals"])
            run(absent)
            self.assertEqual(login.call_count,4)

    def test_excel_only_preserves_matching_history_for_future_changes(self):
        from unittest.mock import patch
        from types import SimpleNamespace
        from app_core import overtime_browser as ob
        from qt_app import overtime_dialog as q
        p=Person("甲","隊員",["○","休2"],["",""],"4")
        p._excel_leave={1:"○",2:""}
        with patch.object(ob,"history_rows",return_value=[]), patch("rest_time_automation.monthly_plan_from_rows",
                return_value=SimpleNamespace(day_symbols={1:"○",2:""})):
            ob.check_history_leave([p],115,12)
        raw=q.snapshot(p,12,defaults(115))
        self.assertEqual(raw["historyCodes"],{"1":"○","2":""})
        restored=q.restore_person(raw)
        restored._excel_leave={1:"○",2:"公"}
        ob.check_history_leave([restored],115,12,saved_only=True)
        self.assertIn("2日班表來源差異：Excel 公假，GSheet 上班",restored.warnings)
        self.assertIn("2日差勤待確認：原排公假，未見整日差勤紀錄",restored.warnings)

    def test_excel_only_reuses_saved_evidence(self):
        from unittest.mock import patch
        from qt_app import overtime_dialog as q
        from app_core import overtime_browser as ob
        from copy import deepcopy
        raw=q.snapshot(Person("甲","隊員",["○","休2","公"],["","","公"],"4",
            plan={2:1},warnings=["1日班表來源差異：Excel 上班，GSheet 輪休","其他警示"]),12,defaults(115))
        task=dict(action="excelOnly",month="115-12",nasBook=True,previous=dict(people=[raw],queried="old"))
        def schedule(people,*args):
            people[0]._excel_leave={1:"○",2:"",3:"公"}
            people[0].plan={2:2}
            people[0].number="4"
        def run():
            return q.process(task,{},None,lambda *_:b"book",lambda *_:None,lambda:False)
        with patch.object(q,"personal") as login, patch.object(q,"collect") as duty, \
                patch.object(ob,"history_rows") as history, patch.object(ob,"read_schedule",side_effect=schedule):
            before=deepcopy(task)
            result=run()
            self.assertEqual(task,before)
            self.assertEqual(result["queried"],"old")
            self.assertEqual(result["people"][0]["plan"],{2:2})
            self.assertEqual(result["people"][0]["warnings"],["其他警示"])
            self.assertEqual(result["people"][0]["historyCodes"],{"1":"○"})
            raw["historyCodes"]={"1":"○","2":"○","3":""}
            raw["lower"][1]="補"
            warnings=run()["people"][0]["warnings"]
            self.assertIn("2日勤務登打錯誤：差勤為補休，勤務為上班",warnings)
            self.assertIn("3日班表來源差異：Excel 公假，GSheet 上班",warnings)
            raw["number"]="5"
            with self.assertRaises(ValueError):
                run()
            history.assert_not_called()
            login.assert_not_called()
            duty.assert_not_called()

    def test_partial_refresh_uses_new_numbers_without_rewriting_snapshot(self):
        from unittest.mock import patch
        from qt_app import overtime_dialog as q
        raw=[q.snapshot(Person(n,"隊員",["休0"],[""],no),12,defaults(115))
             for n,no in (("甲","9"),("乙","22"))]
        staff={"甲":"a"*32,"乙":"b"*32}
        for row in raw:
            row["personId"]=staff[row["name"]]
        def schedule(people,*args):
            for p,no,hours in zip(people,("10","9"),(2,1)):
                p.number=no
                p.plan={1:hours}
                p._rest_slots={1:[8,9][:hours]}
                p._excel_leave={1:""}
        def changes(key,people,*args):
            self.assertEqual([p.number for p in people],["10","9"])
        for action in ("excelOnly","restSheet"):
            task=dict(action=action,month="115-12",nasBook=True,restSheet="x"*44,
                      previous=dict(people=raw,queried="old"),_staff=staff)
            def run():
                return q.process(task,{},None,lambda *_:b"book",lambda *_:None,lambda:False)
            with self.subTest(action=action), patch("app_core.overtime_browser.read_schedule",side_effect=schedule), \
                    patch("app_core.overtime_browser.read_changes",side_effect=changes):
                result=run()["people"]
                self.assertEqual([(r["number"],r["plan"]) for r in result],[("9",{1:2}),("22",{1:1})])
                for invalid in ({},dict(staff,甲="c"*32)):
                    task["_staff"]=invalid
                    with self.assertRaises(ValueError):
                        run()
                task["_staff"]=staff
                with patch.dict(raw[1],name="甲"), self.assertRaises(ValueError):
                    run()

    def test_rest_sheet_only_never_logs_in(self):
        from unittest.mock import patch
        from qt_app import overtime_dialog as q
        raw=q.snapshot(Person("甲","隊員",["休0"],[""],"2",warnings=["休息異動表未讀取，請核對年度分頁及檢視權限"]),12,defaults(115))
        task=dict(action="restSheet",month="115-12",nasBook=True,restSheet="x"*44,previous=dict(people=[raw],queried="old"))
        def schedule(people,*args):
            people[0]._rest_slots={1:[8,9]}
            people[0].number="2"
            people[0].plan={1:2}
        def read(key,people,*args):
            people[0].rest_sheet=[[1,2,"勤務",0]]
        with patch.object(q,"personal") as login,patch.object(q,"collect") as duty,                 patch("app_core.overtime_browser.read_schedule",side_effect=schedule),                 patch("app_core.overtime_browser.read_changes",side_effect=read):
            out=q.process(task,{},None,lambda *_:b"book",lambda *_:None,lambda:False)
            self.assertEqual(out["people"][0]["rest_sheet"],[[1,2,"勤務",0]])
            self.assertEqual(out["people"][0]["plan"],{1:2})
            self.assertEqual(out["queried"],"old")
            self.assertFalse(out["people"][0]["warnings"])
            login.assert_not_called()
            duty.assert_not_called()

    def test_retained_verified_attendance(self):
        from qt_app import overtime_dialog as q
        from app_core.overtime_browser import LoginFailure
        from unittest.mock import patch
        from datetime import date
        import json
        def member():
            return Person("甲","隊員",["公6","○"],["公9",""],"21")
        old=member()
        old.public_leave={1:["08-17"]}
        old.attendance_checked={"public_leave:1":"2026-12-01"}
        raw=json.loads(json.dumps(q.snapshot(old,12,defaults(115))))
        task=dict(month="115-12",action="query",leader="乙",previous={"people":[raw]})
        with patch.object(q,"attendance_today",return_value=date(2026,12,31)), \
                patch.object(q,"personal",side_effect=LoginFailure("oa_password")) as login:
            def run(fresh,**kwargs):
                with patch.object(q,"collect",return_value=[fresh]):
                    return q.process(dict(task,**kwargs),{"乙":("x","y")},None,lambda y,m:None,None,lambda:False)["people"][0]
            self.assertEqual(run(member())["public_leave"],old.public_leave)
            login.assert_not_called()
            recheck=run(member(),action="missing",targets=[["21","甲"]])
            self.assertEqual(recheck["public_leave"],old.public_leave)
            self.assertEqual(recheck["attendance_checked"],old.attendance_checked)
            self.assertTrue(any("沿用" in w and "密碼" in w for w in recheck["warnings"]))
            single=run(member(),action="verify",index=0)
            self.assertEqual(single["public_leave"],old.public_leave)
            self.assertTrue(any("沿用" in w and "密碼" in w for w in single["warnings"]))
            login.side_effect=LoginFailure("oa_profile")
            switched=run(member(),action="missing",targets=[["21","甲"]])
            self.assertEqual(switched["public_leave"],old.public_leave)
            self.assertEqual(switched["attendance_checked"],old.attendance_checked)
            self.assertTrue(any("沿用" in w and "Windows" in w for w in switched["warnings"]))
            shifted=member()
            shifted.details[1]=[("公假","09–18","9","訓練")]
            self.assertFalse(run(shifted)["public_leave"])
            changed=member()
            changed.name="丙"
            self.assertFalse(run(changed)["public_leave"])
            newer=member()
            newer.lower[0]="公8"
            self.assertFalse(run(newer)["public_leave"])
            mixed=member()
            mixed.lower[1]="公3"
            self.assertEqual(run(mixed)["public_leave"],old.public_leave)

    def test_team_query_never_logs_in_personally(self):
        from unittest.mock import patch
        from qt_app.overtime_dialog import process
        for scheduled in (True,False):
            person=Person("甲","隊員",["公6","補8休12","○停1"],["公9","補8","停1"],"21")
            task=dict(action="query",leader="乙",month="115-12",scheduled=scheduled)
            with patch("qt_app.overtime_dialog.collect",return_value=[person]), \
                    patch("app_core.overtime_browser.check_notices") as notices, \
                    patch("qt_app.overtime_dialog.personal") as login:
                result=process(task,{"乙":("x","y")},None,lambda *_:None,None,lambda:False)
                login.assert_not_called()
                notices.assert_called_once()
                self.assertEqual(result["people"][0]["pending"],[3])

    def test_one_missing_authorization_does_not_stop_other_employees(self):
        from unittest.mock import patch
        from app_core.overtime_browser import LoginFailure
        from qt_app.overtime_dialog import process, snapshot
        people = [snapshot(Person(name, "隊員", ["公7"], ["公10"], no), 12, defaults(115))
                  for name, no in (("甲", "2"), ("乙", "3"))]
        def lookup(*args, **kwargs):
            if args[1] == "甲":
                raise LoginFailure("oa_mfa")
            args[8].update({1: ["08-18"]})
            return {}
        task = dict(action="missing", month="115-12", previous={"people": people})
        with patch("qt_app.overtime_dialog.personal", side_effect=lookup) as login:
            result = process(task, None, "", None, None, lambda: False)
        self.assertEqual(login.call_count, 2)
        self.assertTrue(any("驗證" in w for w in result["people"][0]["warnings"]))
        self.assertEqual(result["people"][1]["public_leave"][1], ["08-18"])

    def test_independent_worker_verifies_only_ready_identity_and_returns_new_periods(self):
        from unittest.mock import Mock, patch
        from app_core import login_verifier, credential_repository, overtime_browser as browser
        from qt_app import overtime_dialog as worker
        staff = {"甲": "member-a", "乙": "member-b", "丙": "member-c"}
        seed = bytes(range(32))
        directory = worker.identity_map([dict(name=n, user_id=uid) for n, uid in staff.items()], seed)
        people = [dict(worker.snapshot(Person(n, "隊員", ["公7"], ["公10"], str(no)), 12, defaults(115)),
                       personId=directory[n]) for no, n in enumerate(staff, 2)]
        job = dict(job="test", lease="mock", action="missing", month="115-12", previous={"people": people})
        messages = []

        def send(message):
            messages.append(message)
            return {"task": job} if message["action"] == "claim" else {}

        def lookup(driver, name, year, month, days, check, leave, output, *args):
            check()
            self.assertEqual((name, year, month, leave), ("乙", 115, 12, {1: "公10"}))
            output[1] = ["08-18"]
            return {}

        driver = Mock()
        with patch.object(worker, "identity_seed", return_value=seed), \
                patch.object(browser, "worker_login", side_effect=lambda _, n: (staff[n], "fake-password")), \
                patch.object(browser, "background_driver", return_value=driver) as launch, \
                patch.object(login_verifier, "personal_oa_ready", side_effect=lambda uid: uid == staff["乙"], create=True), \
                patch.object(login_verifier, "personal_oa_authorization", create=True) as scope, \
                patch.object(credential_repository, "personal_totp_record", return_value=("declined", None), create=True), \
                patch.object(login_verifier, "run_oa_login") as login, \
                patch.object(browser, "completed_records", side_effect=lookup) as read:
            worker.execute_one(send, {}, None, None, lambda: False, channel="independent", directory=directory)
        self.assertEqual(messages[-1]["action"], "done")
        people = messages[-1]["result"]["people"]
        self.assertEqual([p["public_leave"] for p in people], [{}, {1: ["08-18"]}, {}])
        self.assertIn("public_leave:1", people[1]["attendance_checked"])
        self.assertEqual(scope.call_args.args[:2], ("overtime", staff["乙"]))
        for mock in (launch, read, login, driver.quit):
            mock.assert_called_once()
        self.assertNotIn("fake-password", str(messages))
        self.assertNotIn("member-", str(messages))

    def test_public_leave_missing_and_cached(self):
        from unittest.mock import patch
        from qt_app.overtime_dialog import process, snapshot
        p = Person("甲","隊員",["公7","公3"],["公10","公3"],"2")
        raw = snapshot(p,12,defaults(115))
        raw.pop("public_leave",None)
        task = dict(action="missing",month="115-12",previous={"people":[raw]})
        def lookup(*args,reasons):
            self.assertEqual(reasons,{})
            self.assertEqual(args[4],set())
            self.assertEqual(args[7],{1:"公10",2:"公3"})
            args[8].update({1:["08-18"],2:["09-12"]})
            return {}
        with patch("qt_app.overtime_dialog.personal",side_effect=lookup) as login:
            result=process(task,None,"",None,None,lambda:False)
            self.assertEqual(result["people"][0]["public_leave"][1],["08-18"])
            process(dict(task,previous=result),None,"",None,None,lambda:False)
            login.assert_called_once()

    def test_completed_range_and_owner(self):
        from app_core.overtime_browser import sent_range, header_matches
        self.assertEqual(sent_range(115,12), ("2026-11-01","2026-12-31"))
        self.assertEqual(sent_range(116,1), ("2026-12-01","2027-01-31"))
        self.assertEqual(sent_range(117,2)[1], "2028-02-29")
        self.assertTrue(header_matches("差勤 新坡分隊 甲 2026-12-13 日", "甲"))
        for h in ["新坡分隊 甲乙 2026-12-13", "其他 甲 2026-12-13", "新坡分隊 乙 2026-12-13"]:
            self.assertFalse(header_matches(h,"甲"))

    def test_only_public_stop_and_moves_in_notes(self):
        from app_core.overtime import reports, stop_reason
        p = Person("甲","隊員",["婚","公2","○停1","休0","休4"],["婚","公2","停1","",""],"28",
                   plan={4:2,5:4},moves=[[4,5,2,"火警"]])
        p.details={1:[("婚假","08–20","8","一般假")],2:[("公假","08–10","2","受訓")]}
        p.approvals={3:[(1,"補休","08–09","緊急救護 出勤時間:0655")]}
        notes = reports(p,12,defaults(116))[0]
        for word in ("救護出勤","受訓","補於05日"):
            self.assertIn(word,notes)
        for word in ("婚假","一般假","0655","尚缺"):
            self.assertNotIn(word,notes)
        self.assertEqual(stop_reason("火警出勤"),"火警出勤")
        self.assertEqual(stop_reason("交班"),"交班")
        self.assertEqual(stop_reason("救護教育訓練"),"救護教育訓練")
        self.assertIn("待核",stop_reason("火警、救護"))

    def test_missing_reconciles_hours_after_statistics_before_personal_lookup(self):
        from datetime import date
        from unittest.mock import patch
        from qt_app import overtime_dialog as q
        def run(comp, stats, expected):
            p = Person("甲","隊員",["休2停1","○停1"]+["○"]*29,["停1","停1"]+[""]*29,"28",
                       details={d:[("停休","08–09","1","勤務")] for d in (1,2)})
            raw = dict(q.snapshot(p,12,defaults(115)),stopBalance=dict(comp=comp,hours={"1":1,"2":1}))
            task = dict(action="missing",month="115-12",previous={"people":[raw]})
            def refresh(requests,*args):
                person,days = requests[0]
                self.assertEqual(days,{1,2})
                person.stats.update(stats)
            with patch.object(q,"attendance_today",return_value=date(2026,12,20)), \
                    patch.object(q,"refresh_stop_statistics",side_effect=refresh) as query, \
                    patch.object(q,"personal",return_value={}) as lookup:
                saved=q.process(task,{},None,None,None,lambda:False)["people"][0]
            query.assert_called_once()
            self.assertEqual([c.args[4] for c in lookup.call_args_list],[expected] if expected else [])
            self.assertNotIn("stopBalance",saved)
            self.assertEqual(saved["stats"],stats)
            self.assertEqual(saved["approvals"],{})
        run(0,{},set())
        run(2,{},set())
        run(1,{},{1,2})
        run(1,{1:[(1,1)]},set())
        run(0,{1:[(1,0)]},{2})
        run(1,{1:[(1,None)]},{1,2})

    def test_partial_statistics_after_json_roundtrip(self):
        from qt_app.overtime_dialog import estimated_days
        p=Person("甲","隊員",["○停2","○停1"],["停2","停1"],stats={1:[(2,1)]})
        previous=dict(stats={"1":[[2,1]]},stopBalance=dict(comp=0,hours={"2":1}))
        self.assertEqual(estimated_days(p,previous),{2})
        p.stats[1]=[(2,0)]
        self.assertEqual(estimated_days(p,previous),set())

    def test_missing_stop_documents_and_statistics(self):
        from datetime import date
        from unittest.mock import patch
        from qt_app import overtime_dialog as q
        def person(name, number, days):
            p = Person(name,"隊員",[""]*31,[""]*31,number)
            for d in days:
                p.top[d-1], p.lower[d-1] = "○停1", "停1"
                p.stats[d] = [(1,1)]
            return p
        a,b,c = person("甲","8",[17,21]),person("乙","12",[4,17]),person("丙","1",[4])
        c.role = "分隊長"
        a.stats[21] = [(1,0)]
        b.stats[4] = [(1,0)]
        task = dict(action="missing",month="115-12",previous={"people":[q.snapshot(p,12,defaults(115)) for p in (a,b,c)]})
        def lookup(root,name,y,m,days,*args):
            return {d:[(1,"超勤加班費","08–09","勤務")] for d in days}
        def stats(driver,people,y,m,**kw):
            self.assertNotIn("sync",kw)
            self.assertTrue(kw["only_selected"])
            for p in people:
                p.stats = {4:[(1,1)],17:[(1,1)],21:[(1,1)]}
        with patch.object(q,"attendance_today",return_value=date(2026,12,20)), \
                patch.object(q,"personal",side_effect=lookup) as login, \
                patch("app_core.overtime_browser.background_driver"), \
                patch("duty_rehearsal.login"), \
                patch("rest_time_automation.current_login_name",return_value="幹部"), \
                patch("app_core.overtime_browser.query_statistics",side_effect=stats) as table:
            def run():
                result = q.process(task,{"幹部":("u","p")},"",None,None,lambda:False)
                task["previous"] = result
                return result["people"]
            first = run()
            self.assertEqual([(c.args[1],c.args[4]) for c in login.call_args_list],[("甲",{17}),("乙",{4,17})])
            table.assert_called_once()
            self.assertEqual(first[0]["pending"],[21])
            self.assertEqual(first[0]["stats"],{17:[(1,1)],21:[(1,0)]})
            self.assertEqual(first[1]["stats"][4],[(1,1)])
            run()
            self.assertEqual(login.call_count,2)
            self.assertEqual(table.call_count,1)
            task["previous"]["people"][1]["approvals"][4] = [(1,"補休","08–09","勤務")]
            table.side_effect = ValueError("unavailable")
            login.side_effect = lambda *args: {}
            last = run()
            self.assertEqual(login.call_args.args[4],{4})
            self.assertEqual(last[1]["pending"],[4])
            self.assertEqual(last[1]["stats"][4],[(1,1)])
            self.assertEqual(last[1]["approvals"][4][0][1],"補休")
            self.assertTrue(any("統計" in w for w in last[1]["warnings"]))

    def test_missing_only_refreshes_statistics_for_approved_stop(self):
        from datetime import date
        from unittest.mock import patch
        from qt_app import overtime_dialog as q
        p = Person("甲","隊員",["○停1"],["停1"],"8",approvals={1:[(1,"補休","08–09","勤務")]})
        task = dict(action="missing",month="115-12",previous={"people":[q.snapshot(p,12,defaults(115))]})
        def run():
            return q.process(task,{"幹部":("u","p")},"",None,None,lambda:False)["people"][0]
        with patch.object(q,"attendance_today",return_value=date(2026,12,1)), \
                patch.object(q,"personal") as login, patch("duty_rehearsal.login"), \
                patch("app_core.overtime_browser.background_driver") as driver, \
                patch("rest_time_automation.current_login_name",return_value="其他") as identity, \
                patch("app_core.overtime_browser.query_statistics") as table:
            self.assertTrue(any("統計" in w for w in run()["warnings"]))
            table.assert_not_called()
            identity.return_value = "幹部"
            table.side_effect = lambda driver,people,*a,**k: setattr(people[0],"stats",{1:[(1,0)]})
            self.assertEqual(run()["stats"],{1:[(1,0)]})
            table.side_effect = InterruptedError
            with self.assertRaises(InterruptedError):
                run()
            self.assertEqual(driver.return_value.quit.call_count,3)
            login.assert_not_called()

    def test_statistics_without_desk_uses_only_matching_person(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from qt_app import overtime_dialog as q
        a,b = [Person(n,"隊員",["停1"],["停1"],no) for n,no in (("甲","8"),("乙","12"))]
        saved = SimpleNamespace(can_persist=True,invalid_file=False,
                                accounts=[dict(name=n,user_id=n,password="test") for n in ("甲","乙")])
        roster = q.identity_map(saved.accounts,b"test")
        roster["乙"] = "changed"
        def read(driver,people,y,m,**kw):
            self.assertEqual([p.name for p in people],["甲"])
            self.assertTrue(kw["only_selected"])
            people[0].stats = {1:[(1,1)]}
        with patch("app_core.credential_repository.create_default_credential_repository") as repo, \
                patch("app_core.overtime_browser.background_driver"), \
                patch("app_core.overtime_browser.query_statistics",side_effect=read) as table, \
                patch("duty_rehearsal.login") as login, patch.object(q,"identity_seed",return_value=b"test"), \
                patch("rest_time_automation.current_login_name",return_value="甲"):
            repo.return_value.load.return_value = saved
            q.refresh_stop_statistics([(a,{1}),(b,{1})],{},115,12,None,lambda:False,roster)
            table.assert_called_once()
            login.assert_called_once()
            self.assertEqual(a.stats,{1:[(1,1)]})
            self.assertEqual(b.stats,{})
            self.assertTrue(any("統計" in w for w in b.warnings))

    def test_targeted_recheck(self):
        from unittest.mock import patch
        from qt_app.overtime_dialog import process, snapshot
        people = [Person(name,"隊員",["○停1"],["停1"],number) for name,number in
                  (("甲","2"),("乙","8"),("丙","28"))]
        task = dict(action="missing",month="115-12",targets=[["2","甲"],["28","丙"]],
                    previous={"people":[snapshot(p,12,defaults(115)) for p in people]})
        with patch("qt_app.overtime_dialog.personal",return_value={1:[(1,"補休","08–09","火警")]}) as call:
            result = process(task,None,"",None,None,lambda:False)
            self.assertEqual([c.args[1] for c in call.call_args_list],["甲","丙"])
            self.assertEqual([p["pending"] for p in result["people"]],[[],[1],[]])

    def test_completed_documents_match_approved_date_and_owner(self):
        from unittest.mock import Mock
        from app_core.overtime_browser import documents
        driver = Mock()
        rows = []
        for idx, (name,date,status) in enumerate([("甲","2026-12-02","核准"),("乙","2026-12-02","核准"),
                                                  ("甲","2026-11-02","核准"),("甲","2026-12-09","取消")]):
            row = Mock()
            row.find_elements.return_value = [Mock(text=x) for x in
                [str(idx),"新坡分隊",name,"加班(停休)","火警",date,status,""]]
            row.find_elements.return_value[-1].find_elements.return_value = [Mock()]
            rows.append(row)
        driver.find_elements.return_value = rows
        self.assertEqual(list(documents(driver,"甲","2026-12-",{2,9})),["0"])

    def test_own_row(self):
        from app_core.overtime_browser import approved
        period = "2026-11-09 08:00 ~ 2026-11-09 11:00"
        rows = [["新坡分隊","隊員",name,"",period,"3","3","火警",use]
                for name,use in [("乙","補休"),("甲","超勤加班費")]]
        self.assertEqual(approved(rows, "甲", "2026-11-09"), [(3,"超勤加班費","08:00–11:00","火警")])
        self.assertEqual(approved(rows, "丙", "2026-11-09"), [])

    def test_no_double_spend_or_plan_only_credit(self):
        from app_core.overtime import rest_days
        p = Person("甲","隊員",["休0","休4","休2"], [""]*3)
        p.plan = {1:2, 2:4, 3:4}
        gaps, capacity, notes = rest_days(p, defaults(115))
        self.assertEqual(gaps, {1:2})
        self.assertEqual(capacity, {2:2})
        self.assertIn("原排4", notes[3])
        p.moves = [(1,2,2,"火警")]
        self.assertIn("無效", audit(p, defaults(115))[0])

    def test_exceptions(self):
        from app_core.overtime import pending_days, reports
        p = Person("甲","隊員",["○\n停1","○\n停2","休2"],["停1","停2","公10"])
        p.stats = {2:[(2,0)]}
        self.assertEqual(pending_days(p), {1})
        p.approvals[2] = [(2,"超勤加班費","08–10","會議")]
        self.assertIn("用途不符", reports(p,11,defaults(115))[2])
        self.assertIn("公假", reports(p,11,defaults(115))[1])
        p.approvals[1] = [(1,"補休","08–09","交班")]
        self.assertEqual(pending_days(p), set())

    def test_annual_and_officer(self):
        p = Person("甲","小隊長",["休2","休6","⊙"], [""]*3, plan={1:4,2:6})
        p.moves = [(1,2,2,"救護")]
        result, lines = audit(p, defaults(116))
        self.assertIn("已補足", result)
        self.assertIn("⊙ 月輪休 1／3", result)
        self.assertIn("救護", lines[0])

    def test_excel_original_kept(self):
        from openpyxl import Workbook
        from unittest.mock import patch
        from app_core.overtime_browser import read_schedule
        wb = Workbook()
        wb.active.title = "輪休表"
        wb.active["A4"] = 7
        wb.active["A5"] = "測試員"
        wb.active["D2"] = 115
        wb.active["E2"] = 11
        for day, count in [(1,2),(2,4),(3,4)]:
            sheet = wb.create_sheet(f"{day}號")
            sheet["C5"] = "休息"
            for h in range(count):
                sheet.cell(10+h, 2, f"{8+h}-{9+h}")
                sheet.cell(10+h, 3, "7")
        p = Person("測試員","隊員",["休0","休4","休4"],[""]*3)
        with patch("openpyxl.load_workbook", return_value=wb), patch("pathlib.Path.stat"), patch("pathlib.Path.read_bytes", return_value=b""):
            read_schedule([p], "synthetic.xlsm", 115, 11)
        self.assertEqual(p.plan, {1:2,2:4,3:4})
        self.assertEqual(p._rest_slots[2],[8,9,10,11])
        self.assertEqual(p.number, "7")
        self.assertIn("候選日 2、3", audit(p, defaults(115))[1][0])

    def test_three_delays_one_day(self):
        p = Person("甲","隊員",["休0","休0","休0","休8","休4"],[""]*5,
                   plan={1:2,2:2,3:2,4:8,5:4})
        p.moves = [(day,4,2,"火警") for day in (1,2,3)]
        status, lines = audit(p, defaults(115))
        self.assertIn("已補足", status)
        self.assertEqual(len(lines), 3)

    def test_worker_only_one(self):
        import json
        from unittest.mock import patch, Mock
        from app_core.overtime_browser import worker_login
        accounts = [{"name":"甲","user_id":"synthetic","password_dpapi":"fake"}]
        repo = Mock()
        repo.unprotect_password.return_value = "test"
        with patch("app_core.credential_repository.create_default_credential_repository", return_value=repo), \
                patch.object(Path, "is_file", return_value=True), patch.object(Path, "read_text") as read:
            read.return_value = json.dumps({"accounts": accounts})
            self.assertEqual(worker_login("mock", "甲"), ("synthetic","test"))
            read.return_value = json.dumps({"accounts": accounts*2})
            for name in ("甲","乙"):
                with self.assertRaises(ValueError):
                    worker_login("mock", name)
        repo.unprotect_password.assert_called_once_with("fake")

    def test_remote_flow(self):
        import json
        from unittest.mock import patch
        from qt_app.overtime_dialog import execute_one, process
        p = Person("甲","隊員",["休0","休4","休4","○停1"]+["○"]*26, ["","","","停1"]+[""]*26, plan={1:2,2:4,3:4})
        task = dict(month="115-11", action="query", job="j", lease="l",leader="乙")
        sent = []

        def send(payload):
            sent.append(payload)
            return {"task":task}

        with patch("qt_app.overtime_dialog.collect",return_value=[p]) as fetch, \
                patch("qt_app.overtime_dialog.personal",return_value={}) as auto:
            execute_one(send, {"甲":("other","other"),"乙":("x","private-value")}, "mock", lambda y,m:None, lambda:False)
            self.assertEqual(fetch.call_args.args[2],("x","private-value"))
            auto.assert_not_called()
        self.assertEqual(sent[-1]["action"],"done")
        self.assertNotIn("private-value",json.dumps(sent))
        task.update(action="missing", previous=json.loads(json.dumps(sent[-1]["result"])))
        self.assertEqual(task["previous"]["people"][0]["pending"],[4])
        with patch("qt_app.overtime_dialog.personal",return_value={4:[(1,"補休","08–09","交班")]}):
            execute_one(send, None, "mock", None, lambda:False)
        task.update(action="review",index=0,
                    moves=[[1,2,2,"火警"]],previous=json.loads(json.dumps(sent[-1]["result"])))
        result = process(task,None,"",None,None,lambda:False)["people"][0]
        self.assertIn("已補足",result["summary"])
        self.assertEqual(result["pending"],[])
        annual = dict(action="rules", month="115-11", previous=task["previous"],
                      rule=dict(defaults(115), monthly=4))
        team = process(annual, None, "", None, None, lambda:False)
        self.assertIn("月輪休 0／4", team["people"][0]["summary"])
        self.assertEqual(team["people"][0]["moves"], task["previous"]["people"][0]["moves"])
        for report in result["reports"]:
            self.assertIn("本人核准 補休1小時",report)
        task["previous"]["people"][0]["stats"] = {"4": [[1, 0]]}
        same = process(task,None,"",None,None,lambda:False)["people"][0]
        self.assertNotIn("統計與本人用途不符", same["reports"][2])
        task["moves"] *= 2
        with self.assertRaises(ValueError):
            process(task,None,"",None,None,lambda:False)

    def test_manual_stop_skips_personal_but_rechecks_changed_statistics(self):
        from qt_app.overtime_dialog import process, snapshot
        from unittest.mock import patch
        import json
        p=Person("甲","隊員",["○停1"],["停1"],"16",details={1:[("停休","08–09","1","出勤")]})
        raw=dict(snapshot(p,11,defaults(115)),manualStops=[1],personId="a"*32)
        task=dict(month="115-11",action="query",leader="乙",_staff={"甲":"a"*32},
                  previous={"people":[json.loads(json.dumps(raw))]})
        with patch("qt_app.overtime_dialog.collect",return_value=[p]), \
                patch("qt_app.overtime_dialog.personal",return_value={}) as lookup:
            def run():
                return process(task,{"乙":("x","y")},None,lambda y,m:None,None,lambda:False)
            run()
            lookup.assert_not_called()
            p.stats={1:[(1,1)]}
            self.assertEqual(run()["people"][0]["pending"],[])
            lookup.assert_not_called()
            p.stats={}
            p.details[1]=[("停休","09–10","1","出勤")]
            self.assertEqual(run()["people"][0]["pending"],[1])
            lookup.assert_not_called()

    def test_archived_stop_statistics_rechecked_before_skipping_personal_lookup(self):
        from qt_app.overtime_dialog import estimated_days
        p=Person("甲","隊員",["○停2","休2"],["停2",""],"5",stats={1:[(2,0)]})
        prior=dict(stats={"1":[[2,0]]},stopBalance=dict(comp=0,hours={}))
        self.assertEqual(estimated_days(p,prior),{1})
        p.stats[1]=[(2,2)]
        self.assertEqual(estimated_days(p,prior),set())
        p.stats[1]=[(2,0)]
        p.details={2:[("休息","08–10","2","")]}
        self.assertEqual(estimated_days(p,prior),set())

    def test_stop_lookup_only_for_unresolved_cases(self):
        from qt_app.overtime_dialog import stop_checks, personal_stop_days
        p=Person("甲","隊員",["○停1停2"],["停1停2"],"1",
                 details={1:[("停休","08–09","1","出勤"),("停休","14–16","2","出勤")]})
        for stats in ([(1,1),(2,0)],[(3,1)],[(3,3)]):
            p.stats={1:stats}
            self.assertEqual(personal_stop_days(p,{1}),set())
            self.assertFalse(stop_checks(p))
        p.stats={1:[(1,1)]}
        self.assertEqual(personal_stop_days(p,{1}),{1})
        from qt_app.overtime_dialog import covered_stops
        from app_core.overtime_browser import documents
        from unittest.mock import Mock
        driver=Mock()
        rows=[]
        for number,span in enumerate(("08:00~09:00","14:00~16:00")):
            row=Mock()
            cells=[Mock(text=text) for text in (str(number),"新坡分隊","甲","加班(停休)","","2026-12-01 "+span,"核准","")]
            cells[-1].find_elements.return_value=[Mock()]
            row.find_elements.return_value=cells
            rows.append(row)
        driver.find_elements.return_value=rows
        self.assertEqual(list(documents(driver,"甲","2026-12",{1},covered={1:covered_stops(p,1)})),["1"])
        self.assertEqual(stop_checks(p),{1})

    def test_stop_summary_precedes_personal_query(self):
        from qt_app.overtime_dialog import process, stop_checks
        from unittest.mock import patch
        for number in ("9","13","16","27","28"):
            p = Person("甲","隊員",["○停1"]*5,["停1"]*5,number,
                       stats={1:[(1,1)],2:[(1,0)],4:[(1,1)],5:[(1,1),(1,0)]},
                       details={d:[("停休","08–09","2" if d==4 else "1","出勤")] for d in range(1,6)})
            self.assertEqual(stop_checks(p),{3,4,5})
            task = dict(month="115-11",action="query",leader="乙")
            with patch("qt_app.overtime_dialog.collect",return_value=[p]), \
                    patch("qt_app.overtime_dialog.personal",return_value={}) as lookup:
                args=({"乙":("x","y")},None,lambda y,m:None,None,lambda:False)
                result=process(task,*args)
                lookup.assert_not_called()
                with patch("qt_app.overtime_dialog.refresh_stop_statistics"):
                    process(dict(task,action="missing",previous=result),*args)
                self.assertEqual(lookup.call_args.args[4],{3,4,5})
            p.approvals[1]=[(1,"補休","08–09","出勤")]
            self.assertIn(1,stop_checks(p))

    def test_query_checks_one_person_once_and_never_switches_leaders(self):
        from unittest.mock import patch
        from qt_app.overtime_dialog import process
        task = dict(month="115-11",action="query",leader="乙")
        person = Person("甲","隊員",["停1","停2","停1","停2"],["停1","停2","停1","停2"],
                        stats={2:[(2,1)],3:[(1,1)],4:[(2,0)]},
                        details={4:[("停休","08–09","1","出勤")]})
        args = (None,lambda y,m:None,lambda msg:None,lambda:False)
        with patch("qt_app.overtime_dialog.collect",return_value=[person]) as fetch, \
                patch("qt_app.overtime_dialog.personal",return_value={1:[(1,"補休","08–09","出勤")]}) as lookup:
            with self.assertRaises(ValueError):
                process(task,{"丙":("x","y")},*args)
            fetch.assert_not_called()
            out=process(task,{"乙":("x","y")},*args)
            lookup.assert_not_called()
            with patch("qt_app.overtime_dialog.refresh_stop_statistics"):
                out=process(dict(task,action="missing",previous=out),{"乙":("x","y")},*args)
            self.assertEqual(lookup.call_args.args[4],{1,2,3,4})
            # Day 3 has a statistic but lacks the matching duty detail.
            self.assertEqual(out["people"][0]["pending"],[2,3,4])
            person.warnings.append("統計查詢未確認")
            process(task,{"乙":("x","y")},*args)
            lookup.assert_called_once()

    def test_cancel_during_portal_wait(self):
        from unittest.mock import patch
        from qt_app.overtime_dialog import execute_one
        actions = []

        def send(payload):
            actions.append(payload["action"])
            if actions.count("progress") > 1:
                raise RuntimeError("job cancelled")
            return {"task": dict(job="j", lease="l", action="query", month="115-11",leader="乙")}

        def query(year, month, auth, path, progress, stopped):
            progress("驗證碼")
            self.assertTrue(stopped())
            return []

        with patch("qt_app.overtime_dialog.collect", side_effect=query), \
                patch("qt_app.overtime_dialog.time.monotonic", side_effect=[0, 1, 7]):
            execute_one(send, {"乙":("x","y")}, None, lambda y,m: None, lambda: False)
        self.assertEqual(actions, ["claim","progress","progress"])

    def test_portal_menu_only_clicks_one_exact_match_on_allowed_site(self):
        from unittest.mock import Mock
        from app_core.overtime_browser import open_menu, is_flow
        browser, link = Mock(), Mock()
        link.text = "已結案文件列表"
        browser.find_elements.side_effect = lambda by,sel: [] if "iframe" in sel else [link]
        browser.execute_script.return_value = "https://invalid.example/EIP/"
        self.assertFalse(open_menu(browser,link.text,is_flow))
        link.click.assert_not_called()
        browser.execute_script.return_value = "https://flow.tyfd.gov.tw/EIP/"
        self.assertTrue(open_menu(browser,link.text,is_flow))
        browser.find_elements.side_effect = lambda by,sel: [] if "iframe" in sel else [link,link]
        self.assertFalse(open_menu(browser,link.text,is_flow))
        link.click.assert_called_once()

    def test_personal_lookup_requires_identity_and_authorization_before_browser(self):
        from unittest.mock import patch
        from app_core import login_verifier
        from app_core import overtime_browser as browser

        with patch.object(browser, "worker_login", return_value=("example", "dummy")), \
                patch.object(browser, "background_driver") as build, \
                patch.object(login_verifier, "personal_oa_authorization", create=True), \
                patch.object(login_verifier, "personal_oa_ready", return_value=False, create=True) as ready:
            for same, code in ((False, "oa_saved"), (True, "oa_mfa")):
                with self.assertRaises(browser.LoginFailure) as failure:
                    browser.personal("sample", "甲", 115, 11, {4}, lambda message: None, lambda: False,
                                     check_account=lambda uid: same)
                self.assertEqual(failure.exception.code, code)
            ready.assert_called_once_with("example")
            build.assert_not_called()

    def test_authorized_different_windows_profile_does_not_start_browser_or_report_no_consent(self):
        from unittest.mock import patch
        from app_core import login_verifier, credential_repository
        from app_core import overtime_browser as browser

        with patch.object(browser, "worker_login", return_value=("example", "dummy")), \
                patch.object(browser, "background_driver") as build, \
                patch.object(login_verifier, "personal_oa_authorization", create=True), \
                patch.object(login_verifier, "personal_oa_ready", return_value=False, create=True), \
                patch.object(credential_repository, "personal_totp_record", return_value=("locked", None), create=True):
            with self.assertRaises(browser.LoginFailure) as failure:
                browser.personal("sample", "甲", 115, 11, {4}, lambda message: None, lambda: False,
                                 check_account=lambda uid: uid == "example")
            self.assertEqual(failure.exception.code, "oa_profile")
            self.assertIn("Windows", str(failure.exception))
            build.assert_not_called()

    def test_personal_uses_existing_login_once_in_background(self):
        from unittest.mock import Mock, patch
        from app_core.overtime_browser import personal
        driver=Mock()
        with patch("app_core.overtime_browser.worker_login",return_value=("demo","test")), \
                patch("app_core.overtime_browser.background_driver",return_value=driver) as build, \
                patch("app_core.login_verifier.personal_oa_authorization",create=True) as authorize, \
                patch("app_core.login_verifier.personal_oa_ready",return_value=True,create=True), \
                patch("app_core.login_verifier.run_oa_login",side_effect=RuntimeError("stop")) as login:
            with self.assertRaises(RuntimeError):
                personal("sample","甲",115,11,{4},lambda message:None,lambda:False,check_account=lambda uid:uid=="demo")
            self.assertEqual(authorize.call_args.args[:2], ("overtime", "demo"))
            build.assert_called_once_with()
            login.assert_called_once()
            self.assertEqual(login.call_args.args,(driver,"demo","test"))
            self.assertEqual(login.call_args.kwargs["submit_limit"],1)
            driver.quit.assert_called_once()

    def test_personal_rechecks_authorization_before_read_and_before_accepting_results(self):
        from unittest.mock import Mock, patch
        from app_core import credential_repository, login_verifier, overtime_browser as browser
        for revoked_at in ("login", "read", "return", "never"):
            with self.subTest(revoked_at=revoked_at):
                driver = Mock()
                periods, warnings, reasons = {}, [], {}
                allowed = True

                def login(*args, **kwargs):
                    nonlocal allowed
                    allowed = revoked_at != "login"

                def collect(driver, name, year, month, days, check, leave, output, notes, titles):
                    nonlocal allowed
                    allowed = revoked_at != "read"
                    check()
                    output[1] = ["08-18"]
                    notes.append("核對")
                    titles[1] = "訓練"
                    allowed = revoked_at != "return"
                    return {2: ["停休"]}

                with patch.object(browser, "worker_login", return_value=("demo", "test")), \
                        patch.object(browser, "background_driver", return_value=driver), \
                        patch.object(login_verifier, "personal_oa_authorization", create=True), \
                        patch.object(login_verifier, "personal_oa_ready", side_effect=lambda uid: allowed, create=True), \
                        patch.object(credential_repository, "personal_totp_record", return_value=("declined", None), create=True), \
                        patch.object(login_verifier, "run_oa_login", side_effect=login), \
                        patch.object(browser, "completed_records", side_effect=collect) as read:
                    def query():
                        return browser.personal("demo", "甲", 115, 12, {2}, lambda _: None, lambda: False,
                                                {1: "公10"}, periods, warnings, reasons=reasons,
                                                check_account=lambda uid: uid == "demo")
                    if revoked_at == "never":
                        self.assertEqual(query(), {2: ["停休"]})
                        self.assertEqual((periods, warnings, reasons), ({1: ["08-18"]}, ["核對"], {1: "訓練"}))
                    else:
                        with self.assertRaises(browser.LoginFailure) as error:
                            query()
                        self.assertEqual(error.exception.code, "oa_mfa")
                        self.assertEqual((periods, warnings, reasons), ({}, [], {}))
                    self.assertEqual(read.call_count, int(revoked_at != "login"))
                    driver.quit.assert_called_once()

    def test_worker_boot_before_login_only_on_duty_pc(self):
        from unittest.mock import Mock, patch
        from qt_app.overtime_dialog import OvertimeAgent
        agent = Mock()
        host = agent.host
        agent.supervisor.child = None
        host._worker_admissions_closed = host.readOnlyAcceptance = False
        host._operational_sync_service.heartbeat_enabled = True
        host._daily_tools_idle.return_value = False
        with patch("qt_app.overtime_dialog.duty_worker_root",side_effect=[None,Path.cwd()]):
            OvertimeAgent.pulse_worker(agent)
            agent.supervisor.pulse.assert_not_called()
            OvertimeAgent.pulse_worker(agent)
            agent.supervisor.pulse.assert_called_once_with(host._operational_sync_service.overtime_request,{},agent.session_cancel)
            agent.leaders.assert_not_called()

    def test_watchdog_pauses_and_recovers(self):
        import threading
        from unittest.mock import Mock, patch
        from qt_app import overtime_dialog as q
        def create(version, archive=None):
            c=Mock(version=version, ticket=None, completed=False, stage="members", number="28",
                   timed_out=False, cancel=None)
            c.idle.is_set.return_value=True
            c.proc.pid=123
            c.proc.poll.return_value=None
            return c
        cancel=threading.Event()
        import tempfile
        directory=tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        state=Path(directory.name)/"guard.json"
        s=q.QuerySupervisor(state)
        control={}
        send=Mock(return_value=control)
        future="2099.01.01.0001"
        with patch.object(q,"QueryProcess",side_effect=create) as start, patch.object(q,"worker_bundle",return_value=None):
            s.tick(send,{},cancel)
            control["release"]=dict(version=future,sha256="1"*64)
            s.tick(send,{},cancel)
            for n in range(3):
                self.assertEqual(s.child.version, future if n<2 else q.WORKER_VERSION)
                s.child.proc.poll.return_value=72
                s.tick(send,{},cancel)
            calls=start.call_count
            s.tick(send,{},cancel)
            self.assertEqual(start.call_count,calls)
            report=send.call_args.args[0]
            self.assertEqual(report["state"],"paused")
            self.assertEqual(report["diagnostic"]["number"],"28")
            s=q.QuerySupervisor(state)
            s.tick(send,{},cancel)
            self.assertEqual(start.call_count,calls)
            self.assertEqual(s.blocked,future)
            control["restart"]="manual"
            s.tick(send,{},cancel)
            self.assertTrue(s.child)
            self.assertEqual(s.seen,"manual")

    def test_guard_startup_failures_and_invalid_cache(self):
        import tempfile, threading
        from unittest.mock import Mock, patch
        from qt_app import overtime_dialog as q
        with tempfile.TemporaryDirectory() as folder:
            archive=Path(folder)/("2099.01.01.0001-"+"0"*64+".zip")
            archive.write_bytes(b"changed")
            s=q.QuerySupervisor()
            with self.assertRaises(ValueError):
                s.start("2099.01.01.0001",archive)
        send=Mock(return_value={})
        with patch.object(q,"QueryProcess",side_effect=RuntimeError("private details")) as start:
            for _ in range(5):
                s.tick(send,{},threading.Event())
            self.assertEqual(start.call_count,3)
            self.assertEqual(send.call_args.args[0]["state"],"paused")
            self.assertNotIn("private details",str(send.call_args_list))

    def test_external_guard_real_frozen_child(self):
        import threading, tempfile, os
        from unittest.mock import patch
        from qt_app import overtime_dialog as q
        boot="""import sys,time
print("OT_READY",flush=True)
sys.stdin.buffer.readline()
print("OT_STEP members 28",flush=True)
time.sleep(60)
"""
        with patch.object(q,"_BOOT",boot), patch.object(q,"EXTERNAL_TIMEOUT",1):
            child=q.QueryProcess(q.WORKER_VERSION)
            try:
                child.submit({"demo":["x","y"]},threading.Event())
                child.proc.wait(timeout=7)
                self.assertTrue(child.timed_out)
                self.assertEqual((child.stage,child.number),("members","28"))
            finally:
                if child.proc.poll() is None:
                    child.proc.terminate()
                child.close()

    def test_worker_real_restart_and_zip_upgrade(self):
        import hashlib, io, os, tempfile, threading, zipfile
        from unittest.mock import patch
        from qt_app import overtime_dialog as q
        cancel = threading.Event()
        control = {}
        send = lambda data: control
        s = q.QuerySupervisor()
        self.addCleanup(lambda: s.child and s.child.close())
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, {
                "LOCALAPPDATA":temp,"SINPOSMART_CREDENTIAL_SYNC_TOKEN":"synthetic-test",
                "SINPOSMART_BACKEND_EVENT_URL":"http://127.0.0.1:1/api/sinposmart/events"}):
            s.tick(send,{},cancel)
            initial = s.child
            initial.submit({},cancel)
            self.assertTrue(initial.idle.wait(5))
            initial.idle.clear()
            control["restart"] = "restart1"
            s.tick(send,{},cancel)
            self.assertIs(initial,s.child)
            initial.idle.set()
            s.tick(send,{},cancel)
            self.assertNotEqual(initial.proc.pid,s.child.proc.pid)
            self.assertEqual(initial.proc.poll(),0)
            prior = s.child
            version = "2099.01.01.0001"
            raw = io.BytesIO()
            with zipfile.ZipFile(raw,"w") as archive:
                for name in q.WORKER_FILES:
                    code = (Path(q.__file__).parents[1]/name).read_bytes()
                    archive.writestr(name,code.replace(q.WORKER_VERSION.encode(),version.encode()))
            digest = hashlib.sha256(raw.getvalue()).hexdigest()
            control.update(restart="",release=dict(version=version,sha256=digest))
            def fetch(url,timeout):
                response = io.BytesIO(digest.encode() if url.endswith(".txt") else raw.getvalue())
                response.geturl = lambda:url
                return response
            with patch("urllib.request.urlopen",side_effect=fetch):
                s.tick(send,{},cancel)
                self.assertEqual(s.child.version,version)
                self.assertEqual(prior.proc.poll(),0)
                active = s.child
                control["release"] = dict(version="2099.01.01.0002",sha256="0"*64)
                s.tick(send,{},cancel)
                self.assertTrue(s.failed)
                self.assertEqual(s.failures,0)
                self.assertFalse(s.blocked)
                self.assertIs(s.child,active)
                self.assertIsNone(active.proc.poll())
                active.close()

    def test_independent_worker_without_desk_commands(self):
        import os, tempfile, time
        from unittest.mock import patch
        from qt_app import overtime_dialog as q
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ,{
                "LOCALAPPDATA":tmp,"SINPOSMART_CREDENTIAL_SYNC_TOKEN":"dummy",
                "SINPOSMART_BACKEND_EVENT_URL":"http://127.0.0.1:1/api/sinposmart/events"}):
            marker = Path(tmp)/"polled"
            boot = q._BOOT.replace("query_main(sys.argv[3])", """
from qt_app import overtime_dialog as q
from pathlib import Path
import time
q.AUTO_POLL = 0.2
checks = []
def root_probe():
    checks.append(1)
    return "." if len(checks)>1 else None
q.duty_worker_root=root_probe
q.local_leaders=lambda root:{}
def exercise(send, auth, root, workbook, cancelled, channel):
    assert channel=="independent" and not auth and len(checks)>=3
    marker = Path(__MARKER__)
    marker.touch()
    while not cancelled():
        time.sleep(.05)
    marker.with_suffix(".closed").touch()
q.execute_one=exercise
query_main(sys.argv[3])
""".replace("__MARKER__",repr(str(marker))))
            with patch.object(q,"_BOOT",boot):
                child=q.QueryProcess(q.WORKER_VERSION)
                try:
                    for _ in range(30):
                        if marker.exists():
                            break
                        time.sleep(.1)
                    self.assertTrue(marker.exists())
                finally:
                    child.close()
                self.assertEqual(child.proc.returncode,0)
                self.assertTrue(marker.with_suffix(".closed").exists())

    def test_captain_team_data_without_personal_login(self):
        from unittest.mock import patch
        from qt_app import overtime_dialog as q
        p=Person("甲","分隊長",["○停2"],["停2"],"9",stats={1:[(2,2)]})
        args=({"乙":("demo","mock")},None,lambda *_:None,lambda *_:None,lambda:False)
        task=dict(month="115-12",action="query",leader="乙",_staff={})
        with patch.object(q,"collect",return_value=[p]),patch.object(q,"personal") as login, \
                patch("app_core.overtime_browser.check_notices"):
            out=q.process(task,*args)
            self.assertEqual(out["people"][0]["stats"],p.stats)
            self.assertEqual(p.warnings,[])
            task["_staff"]={"甲":"a"*32}
            p.stats={}
            q.process(task,*args)
            login.assert_not_called()
            task.update(index=0,previous=out)
            for action in ("verify","duty"):
                task["action"]=action
                with self.assertRaisesRegex(ValueError,"account"):
                    q.process(task,*args)
            login.assert_not_called()

    def test_independent_leaders_require_unique_current_officer(self):
        from qt_app import overtime_dialog as q
        from unittest.mock import patch
        with patch("app_core.schedule_repository.ScheduleRepository") as schedules, \
                patch("app_core.credential_repository.create_default_credential_repository") as stores:
            staff = {"1":{"role":"分隊長","name":"甲"},"2":{"role":"隊員","name":"乙"}}
            schedules.return_value._official_duty_day.return_value={"staff":staff}
            saved=stores.return_value.load.return_value
            saved.invalid_file=False
            saved.accounts=[dict(name=n,user_id=n,password="test") for n in "甲乙"]
            self.assertEqual(q.local_leaders(Path.cwd()),{})
            staff["1"]["role"]="副分隊長"
            self.assertEqual(q.local_leaders(Path.cwd()),{"甲":("甲","test")})
            saved.accounts.append(saved.accounts[0])
            self.assertEqual(q.local_leaders(Path.cwd()),{})
            schedules.return_value._official_duty_day.return_value=None
            self.assertEqual(q.local_leaders(Path.cwd()),{})

    def test_excel_import_in_real_worker_command_loop(self):
        import os, tempfile, threading
        from unittest.mock import patch
        from qt_app import overtime_dialog as q
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ,{
                "LOCALAPPDATA":tmp,"SINPOSMART_CREDENTIAL_SYNC_TOKEN":"dummy",
                "SINPOSMART_BACKEND_EVENT_URL":"http://127.0.0.1:1/api/sinposmart/events"}):
            marker = Path(tmp)/"loaded"
            boot = q._BOOT.replace("query_main(sys.argv[3])", """
from qt_app import overtime_dialog as q
q.duty_worker_root=lambda:"."
def exercise(*args,**kw):
    import rest_time_automation, openpyxl
    from pathlib import Path
    Path(__MARKER__).touch()
q.execute_one=exercise
query_main(sys.argv[3])
""".replace("__MARKER__",repr(str(marker))))
            with patch.object(q,"_BOOT",boot):
                child=q.QueryProcess(q.WORKER_VERSION)
                try:
                    child.submit({"demo":["x","y"]},threading.Event())
                    self.assertTrue(child.idle.wait(8))
                    self.assertTrue(marker.exists())
                finally:
                    child.close()

    def test_query_guard_does_not_reset_on_identical_heartbeat(self):
        from unittest.mock import Mock,patch
        from qt_app.overtime_dialog import QueryGuard
        transport=Mock(return_value={})
        guard=QueryGuard(transport)
        guard.ticket={"job":"j","lease":"l"}
        payload=dict(guard.ticket,action="progress",code="login")
        with patch("qt_app.overtime_dialog.time.monotonic",side_effect=[10,191]), \
                patch("qt_app.overtime_dialog.os._exit") as leave:
            guard.send(payload)
            guard.send(payload.copy())
            guard.done.wait=Mock(return_value=False)
            guard.watch()
            leave.assert_called_once_with(72)
            transport.assert_called_with(dict(guard.ticket,action="failed",code="stuck"))

    def test_query_progress(self):
        from unittest.mock import patch
        from qt_app.overtime_dialog import execute_one
        task=dict(action="query",job="j",lease="l",month="115-12",leader="乙")
        sent=[]
        def send(payload):
            if payload["action"]=="progress":
                sent.append(payload)
            return {"task":task}
        def collect(y,m,auth,path,progress,cancel):
            progress(("members",0,2,"2"))
            progress(("members",1,2,"28"))
            return [Person("甲","隊員",["休2"],[""],"2")]
        with patch("qt_app.overtime_dialog.collect",side_effect=collect):
            execute_one(send,{"乙":("fake","secret")},None,lambda *_:None,lambda:False,channel="query")
        self.assertEqual([x["code"] for x in sent],["fetch","members","members","finish"])
        self.assertEqual(sent[2]["number"],"28")
        self.assertNotIn("secret",str(sent))

    def test_scoped_duty_refresh_saves_only_after_verified_login(self):
        from unittest.mock import patch,Mock
        from app_core.credential_repository import SavedAccountsSnapshot
        from qt_app import overtime_dialog as q
        from copy import deepcopy
        p=Person("甲","隊員",["休2"],[""],"5")
        task=dict(action="duty",month="115-12",index=0,previous={"people":[q.snapshot(p,12,defaults(115))]},
                  refreshSource="a"*32,refreshUntil=9999999999)
        saved=SavedAccountsSnapshot([dict(name="乙",user_id="other",password="same"),
                                     dict(name="甲",user_id="id",password="old")],"other",True)
        repo=Mock()
        repo.load.return_value=deepcopy(saved)
        def save(rows,last):
            repo.load.return_value=SavedAccountsSnapshot(rows,last,True)
            return True
        repo.save.side_effect=save
        def call():
            return q.process(task,{"幹部":("leader","test")},None,lambda *_:"book",lambda *_:None,lambda:False)
        with patch("app_core.credential_repository.create_default_credential_repository",return_value=repo), \
             patch("app_core.overtime_browser.worker_login",return_value=("id","new")), \
             patch.object(q,"collect",return_value=[p]) as fetch:
            with self.assertRaises(ValueError):
                call()
            fetch.assert_not_called()
            with patch.object(q,"approved_refresh",return_value=True):
                fetch.return_value=[Person("他人","隊員",["休2"],[""],"5")]
                with self.assertRaisesRegex(ValueError,"identity"):
                    call()
                repo.save.assert_not_called()
                fetch.return_value=[p]
                call()
                self.assertEqual(fetch.call_args.args[2],("id","new"))
                self.assertEqual(repo.load().last_selected,"other")
                self.assertEqual(repo.load().accounts[0],saved.accounts[0])
                self.assertEqual(repo.load().accounts[1]["password"],"new")

    def test_person_duty_refresh_uses_only_self_and_keeps_personal_evidence(self):
        from unittest.mock import patch
        from qt_app import overtime_dialog as q
        p = Person("甲","隊員",["休0","公"],["","公10"],"2")
        p.public_leave={2:["08-18"]}
        other = Person("乙","隊員",["休2"]*2,[""]*2,"3")
        rule=defaults(115)
        old=dict(people=[q.snapshot(x,12,rule) for x in (other,p)],rule=rule,queried="before")
        task=dict(action="duty",month="115-12",index=1,previous=old)
        fresh=Person("甲","隊員",["休2","公"],["","公10"],"2")
        fresh.details={1:[["休息","12–14","2",""]]}
        fresh.stats={1:[(2,2)]}
        from copy import deepcopy
        with patch("app_core.overtime_browser.collect",side_effect=lambda *a,**k:[deepcopy(fresh)]) as fetch, patch.object(q,"personal") as login, \
                patch("app_core.credential_repository.create_default_credential_repository") as stores:
            saved=stores.return_value.load.return_value
            saved.invalid_file=False
            saved.accounts=[dict(name="甲",user_id="ok",password="test")]
            leaders={"乙":("alt","test"),"幹部":("officer","test")}
            task["syncLeader"]="幹部"
            call=lambda:q.process(task,leaders,None,lambda *_:"book",lambda *_:None,lambda:False)
            saved.accounts*=2
            with self.assertRaisesRegex(ValueError,"account"):
                call()
            fetch.assert_not_called()
            saved.accounts.pop()
            with patch.dict(leaders,{},clear=True),self.assertRaisesRegex(ValueError,"^permission$"):
                call()
            with patch.dict(task,syncLeader="過期"),self.assertRaisesRegex(ValueError,"^permission$"):
                call()
            fetch.assert_not_called()
            result=call()
            self.assertEqual(fetch.call_args.args[2],("ok","test"))
            self.assertEqual(fetch.call_args.kwargs,dict(selected={"甲"},include_stats=True,
                                                         sync_leader=("幹部",leaders["幹部"])))
            login.assert_not_called()
            self.assertEqual(result["people"][0],old["people"][0])
            self.assertEqual(result["queried"],"before")
            self.assertEqual(result["people"][1]["public_leave"],p.public_leave)
            self.assertEqual(result["people"][1]["details"],fresh.details)
            fresh.lower[1]="公8"
            self.assertFalse(call()["people"][1]["public_leave"])
            fresh.number="8"
            with self.assertRaises(ValueError):
                call()

    def test_login_diagnostic_does_not_publish_exception_text(self):
        from app_core.overtime_browser import login_failure
        for reason,code in [("oa_credentials_rejected","oa_credentials"),("oa_captcha_rejected","oa_captcha"),
                            ("oa_password_change_required","oa_password"),("private","oa_unknown")]:
            exc = RuntimeError("private")
            exc.reason_code=reason
            failure=login_failure(exc)
            self.assertEqual(failure.code,code)
            self.assertNotIn("private",str(failure))

    def test_person_verify_failure_does_not_publish_empty_periods(self):
        from unittest.mock import patch
        from qt_app import overtime_dialog as q
        p=Person("甲","隊員",["公"],["公10"],"2")
        p.public_leave={1:["08-18"]}
        old={"people":[q.snapshot(p,12,defaults(115))]}
        with patch.object(q,"personal",side_effect=RuntimeError), patch.object(q,"collect") as read:
            with self.assertRaisesRegex(ValueError,"attendance"):
                q.process(dict(action="verify",index=0,month="115-12",previous=old),{},None,None,None,lambda:False)
            read.assert_not_called()
            self.assertEqual(old["people"][0]["public_leave"],p.public_leave)

    def test_read_only_rest_format_check(self):
        from app_core.overtime_browser import rest_check
        from unittest.mock import Mock
        driver=Mock()
        row=dict(fields=["6","08","08","0"],deleteButton=Mock())
        driver.execute_script.return_value=[row]
        self.assertEqual(rest_check(driver,115,12),"")
        row["fields"].append("出勤未休")
        self.assertEqual(rest_check(driver,115,12),"")
        row["fields"][1]="private"
        detail=rest_check(driver,115,12)
        self.assertIn("格式待核",detail)
        self.assertNotIn("private",detail)
        row["deleteButton"].click.assert_not_called()

    def test_base_monthly_totals(self):
        from app_core.overtime_browser import parse_base
        from qt_app.overtime_dialog import restore_person, snapshot
        from app_core.overtime import defaults
        for raw,base in [("168",168),("0",0),("",None),("160天",None)]:
            person, = parse_base([(["新坡分隊","隊員","甲","12","24","29","193",raw],["休2"]*31),([],[""]*31)],31)
            self.assertEqual(restore_person(snapshot(person,12,defaults(115))).basic_hours,base)
        for hours,expected in [(["104","265"],(104,265)),(["0",""],(0,None)),([], (None,None))]:
            p, = parse_base([(["新坡分隊","隊員","甲","12","24"]+hours,[""]*31),([],[""]*31)],31)
            restored=restore_person(snapshot(p,12,defaults(115)))
            self.assertEqual((restored.overtime_hours,restored.duty_hours),expected)

    def test_person_single_pair_on_mixed_base_page(self):
        from app_core.overtime_browser import BASE_ROWS_SCRIPT, parse_base
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            self.skipTest("需 Playwright")
        def row(name, link=False):
            who = f'<a class="_name">{name}</a>' if link else name
            prefix = f"<td>新坡分隊</td><td>隊員</td><td>{who}</td><td>1</td><td>2</td>" if name else ""
            return "<tr>"+prefix+"<td><textarea>休2</textarea></td>"*31+"</tr>"
        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel="chrome",headless=True)
            page = browser.new_page()
            def read(html, name="甲"):
                page.set_content("<table>"+html+"</table>")
                return page.evaluate("(name)=>{return (function(){"+BASE_ROWS_SCRIPT+"})(name)}",name)
            upper, lower = row("甲",True), row("")
            html = row("乙")*6+upper+lower+row("乙")*18
            with self.assertRaises(ValueError):
                parse_base(read(html,None),31)
            header="<tr><td>基本<br>工時</td><td>168</td></tr>"
            totals="<td>29</td><td>193</td></tr>"
            sample=header+upper.replace("</tr>",totals)+lower
            self.assertEqual(parse_base(read(sample),31)[0].basic_hours,168)
            self.assertIsNone(parse_base(read(header.replace("168","176")+sample),31)[0].basic_hours)
            person, = parse_base(read(html),31)
            self.assertEqual((person.name,len(person.lower)),("甲",31))
            for bad in (upper+row("乙")+lower, upper+lower+upper+lower, row("甲")+lower, upper):
                with self.assertRaises(ValueError):
                    parse_base(read(bad),31)
            browser.close()

    def test_person_duty_sync_uses_isolated_officer_and_reads_only_self(self):
        from unittest.mock import Mock, patch
        from app_core import overtime_browser as browser
        for case in ("member","officer","mismatch","denied","missing","wrong_id"):
            with self.subTest(case=case):
                person,officer=Mock(),Mock()
                person.execute_script.side_effect=[[],[25,1,0,31,31,0]]
                sync_leader=("幹部",("officer","test"))
                if case=="officer":
                    sync_leader=("甲",("demo","test"))
                if case=="wrong_id":
                    sync_leader=("幹部",("demo","test"))
                if case=="missing":
                    sync_leader=None
                with patch.object(browser,"background_driver",side_effect=[person,officer]), patch(
                        "duty_rehearsal.login"), patch("rest_time_automation.current_login_name",
                        side_effect=["甲","乙" if case=="mismatch" else "幹部"]), patch(
                        "rest_time_automation.current_page_text",return_value="目前編輯月份為: 115年12月"), patch(
                        "rest_time_automation.open_duty_base_table") as opening, patch.object(
                        browser,"sync_attendance") as sync:
                    if case=="denied":
                        sync.side_effect=browser.BaseReadError("permission")
                    error={"denied":"permission","missing":"permission","mismatch":"identity",
                           "wrong_id":"identity"}.get(case,"pairs_25_1_0_31_31_0")
                    with self.assertRaisesRegex(ValueError,"^"+error+"$"):
                        browser.collect(115,12,("demo","test"),None,lambda _:None,lambda:False,
                                        selected={"甲"},include_stats=True,sync_leader=sync_leader)
                    if case in ("member","officer"):
                        self.assertIs(opening.call_args.args[0],person)
                        self.assertEqual(person.execute_script.call_args_list[0].args,(browser.BASE_ROWS_SCRIPT,"甲"))
                    else:
                        person.execute_script.assert_not_called()
                    if case in ("member","officer","denied"):
                        sync.assert_called_once()
                        self.assertIs(sync.call_args.args[0],person if case=="officer" else officer)
                    else:
                        sync.assert_not_called()
                    officer.execute_script.assert_not_called()
                    if case in ("member","denied","mismatch"):
                        officer.quit.assert_called_once()
                    if case in ("member","officer","denied","mismatch"):
                        person.quit.assert_called_once()

    def test_person_duty_base_diagnostics(self):
        from unittest.mock import Mock, patch
        from app_core.overtime_browser import collect, BaseReadError
        driver = Mock()
        driver.execute_script.side_effect = [[],[25,1,0,31,31,0]]
        with patch("app_core.overtime_browser.background_driver",return_value=driver), patch(
                "duty_rehearsal.login"), patch("rest_time_automation.current_login_name",return_value="甲"), patch(
                "rest_time_automation.current_page_text",return_value="目前編輯月份為: 115年12月"), patch(
                "rest_time_automation.open_duty_base_table") as opening, patch(
                "app_core.overtime_browser.sync_attendance") as sync:
            def read():
                collect(115,12,("demo","test"),None,lambda _:None,lambda:False,selected={"甲"},
                        include_stats=True,sync_leader=("甲",("demo","test")))
            with self.assertRaisesRegex(BaseReadError,"pairs_25_1_0_31_31_0"):
                read()
            sync.assert_called_once()
            opening.side_effect = RuntimeError("secret")
            with self.assertRaisesRegex(BaseReadError,"^open$"):
                read()
            sync.assert_called_once()

    def test_person_duty_stops_before_reading_another_account(self):
        from unittest.mock import Mock,patch
        from app_core.overtime_browser import collect
        driver=Mock()
        with patch("app_core.overtime_browser.background_driver",return_value=driver), \
                patch("duty_rehearsal.login"), patch("rest_time_automation.current_login_name",return_value="乙"), \
                patch("rest_time_automation.open_duty_base_table") as read:
            with self.assertRaisesRegex(ValueError,"identity"):
                collect(115,12,("demo","test"),None,lambda _:None,lambda:False,selected={"甲"},
                        include_stats=True,sync_leader=("甲",("demo","test")))
            read.assert_not_called()
            driver.quit.assert_called_once()

    def test_independent_team_routes(self):
        from unittest.mock import patch
        from qt_app import overtime_dialog as q
        for mode in ("initial","rest","rotation"):
            task = dict(action="confirm", mode=mode, leader="甲")
            with patch.object(q,"run_web_team") as run:
                for channel in ("query","independent"):
                    q.execute_one(lambda data:{"task":task},{"甲":("id","pw")},None,None,
                                  lambda:False,channel=channel)
                run.assert_called_once()
        guard = q.QueryGuard(lambda payload:{})
        guard.send(dict(action="team_progress",text="核對 1 番"))
        first = guard.changed
        guard.send(dict(action="team_progress",text="公務機核對中，請稍候"))
        self.assertEqual(first,guard.changed)
        guard.send(dict(action="team_progress",text="核對 2 番"))
        self.assertEqual(guard.last["text"],"核對 2 番")

    def test_independent_claim(self):
        from qt_app.overtime_dialog import execute_one
        sent=[]
        def send(data):
            sent.append(data)
            return {"task":None}
        for channel in ("desk","query","independent"):
            execute_one(send,{},None,None,lambda:False,channel=channel)
        self.assertTrue(sent[0]["team"])
        self.assertFalse(sent[0]["daily"])
        self.assertFalse(sent[1]["team"])
        self.assertTrue(sent[1]["daily"])
        self.assertTrue(sent[1]["attendanceSync"] and sent[2]["attendanceSync"])
        self.assertTrue(sent[2]["team"] and sent[2]["teamWriter"] and sent[2]["directReview"])
        self.assertTrue(sent[2]["cleanup"])
        self.assertTrue(sent[2]["daily"])
        self.assertTrue(sent[2]["completedList"])
        self.assertGreater(sent[2]["pid"],0)

    def test_private_pc_disabled(self):
        from unittest.mock import Mock, patch
        from qt_app.overtime_dialog import OvertimeAgent
        agent = Mock()
        agent.host.readOnlyAcceptance = False
        agent.host._operational_sync_service.heartbeat_enabled = True
        agent.thread = None
        with patch("qt_app.overtime_dialog.duty_worker_root", return_value=None), \
                patch("qt_app.overtime_dialog.threading.Thread") as thread:
            OvertimeAgent.poll(agent)
            thread.assert_not_called()
            agent.leaders.assert_not_called()

    def test_desk_uses_reported_worker_path_only_in_background(self):
        import threading
        from unittest.mock import Mock, patch
        from qt_app.overtime_dialog import OvertimeAgent
        agent=Mock()
        agent.thread=None
        agent.host.readOnlyAcceptance=False
        agent.host._operational_sync_service.heartbeat_enabled=True
        agent.leaders.return_value={"甲":("demo","test")}
        root=Path.cwd()
        caller=threading.get_ident()
        seen=[]

        def process_one(send,auth,folder,workbook,cancelled,channel):
            self.assertEqual(channel,"desk")
            seen.append((threading.get_ident()!=caller,folder,cancelled()))

        with patch("qt_app.overtime_dialog.duty_worker_root",return_value=root), \
                patch("qt_app.overtime_dialog.execute_one",side_effect=process_one):
            OvertimeAgent.poll(agent)
            agent.thread.join(3)
            self.assertEqual(seen,[(True,root,False)])
            agent.host.readOnlyAcceptance=True
            OvertimeAgent.poll(agent)
            agent.leaders.assert_called_once()

    def test_only_fresh_local_duty_worker_is_eligible(self):
        from datetime import datetime, timedelta, timezone
        from unittest.mock import patch
        import json
        from qt_app.overtime_dialog import duty_worker_root
        now = datetime.now(timezone.utc)
        root = Path.cwd().resolve()
        heartbeat = dict(worker_id="sinposmart-duty-desk", package_path=str(root),
                         observed_at=now.isoformat(), state="idle", pid=123)
        with patch("qt_app.overtime_dialog.local_fixed_drive",return_value=True), \
                patch.object(Path,"read_text") as read, patch.object(Path,"is_file",return_value=True):
            read.return_value=json.dumps(heartbeat)
            self.assertEqual(duty_worker_root(),root)
            for override in ({"worker_id":"private"}, {"state":"stopping"}, {"pid":0},
                             {"package_path":"relative"}, {"package_path":"//server/share"},
                             {"observed_at":(now-timedelta(seconds=60)).isoformat()}):
                read.return_value=json.dumps(heartbeat | override)
                self.assertIsNone(duty_worker_root())
            for malformed in ("[]","{","null"):
                read.return_value=malformed
                self.assertIsNone(duty_worker_root())
            read.side_effect=FileNotFoundError
            self.assertIsNone(duty_worker_root())

    def test_background_driver_never_falls_back_to_visible_chrome(self):
        from unittest.mock import patch
        from app_core.overtime_browser import background_driver, _BackgroundChromeService
        with patch("app_core.overtime_browser.webdriver.Chrome",side_effect=OSError("desktop")) as factory:
            with self.assertRaises(OSError):
                background_driver()
            factory.assert_called_once()
            args=factory.call_args.kwargs
            self.assertIsInstance(args["service"],_BackgroundChromeService)
            self.assertIn("--headless=new",args["options"].arguments)

    def test_base_uses_isolated_browser_and_closes_on_failure(self):
        from unittest.mock import Mock, patch
        from app_core.overtime_browser import collect
        driver=Mock()
        with patch("app_core.overtime_browser.background_driver",return_value=driver), \
                patch("duty_rehearsal.login",side_effect=RuntimeError("stop")):
            with self.assertRaises(RuntimeError):
                collect(115,11,("demo","test"),None,lambda message:None,lambda:False)
            driver.quit.assert_called_once()
