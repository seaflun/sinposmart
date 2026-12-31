import os
import unittest
from pathlib import Path
import sys
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "WinPython_公務電腦使用包"))
from app_core import team_monthly as team
import rest_time_automation as rt


class TestTeam(unittest.TestCase):
    def test_attendance_waits_for_new_completion_and_stable_rows(self):
        from unittest.mock import PropertyMock
        from selenium.common.exceptions import NoAlertPresentException, TimeoutException
        from app_core import overtime_browser as browser

        def poll(predicate):
            for _ in range(5):
                if predicate(driver):
                    return True
            raise TimeoutException()

        for case in ("stale","refresh","message","changed_month","unknown","success","cancel","missing"):
            with self.subTest(case=case), patch.object(browser,"WebDriverWait") as wait:
                wait.return_value.until.side_effect = poll
                driver,button,alert = Mock(),Mock(),Mock()
                alert.text = "差勤同步完成" if case=="success" else "是否儲存？"
                prompts = ([alert] if case in ("unknown","success") else [])+[NoAlertPresentException]*6
                type(driver.switch_to).alert = PropertyMock(side_effect=prompts)
                before = [button,["old","row"],4,case=="stale"]
                after = [button,["new","next"] if case=="refresh" else before[1],4,case in ("message","stale")]
                driver.execute_script.side_effect = [None if case=="missing" else before,before,None]+[
                    None if case=="changed_month" else after]*5
                def run():
                    browser.sync_attendance(driver,116,1,lambda:case=="cancel" and button.click.called)
                if case in ("refresh","message","success"):
                    self.assertIsNone(run())
                    self.assertGreaterEqual(driver.execute_script.call_count,5)
                elif case=="cancel":
                    with self.assertRaises(InterruptedError):
                        run()
                else:
                    with self.assertRaisesRegex(browser.BaseReadError,"^sync$"):
                        run()
                self.assertEqual(button.click.call_count,0 if case=="missing" else 1)
                if case=="unknown":
                    alert.dismiss.assert_called_once()
                    alert.accept.assert_not_called()
                if case=="success":
                    alert.accept.assert_called_once()

    @unittest.skipUnless(os.environ.get("SINPOSMART_FORM_TEST_CHROMEDRIVER"),"需本機 ChromeDriver")
    def test_attendance_in_offline_browser(self):
        from urllib.parse import quote
        from selenium import webdriver
        from selenium.webdriver.chrome.service import Service
        from app_core import overtime_browser as browser
        opts = webdriver.ChromeOptions()
        opts.add_argument("--headless=new")
        driver = webdriver.Chrome(service=Service(os.environ["SINPOSMART_FORM_TEST_CHROMEDRIVER"]),options=opts)
        self.addCleanup(driver.quit)
        cells = "<td><textarea></textarea></td>"*31
        page = f"""<meta charset="utf-8"><div id="month">勤務基準表 目前編輯月份為: 116年01月</div>
          <select name="_selYEAR"><option>116</option></select><select name="_selMONTH"><option>01</option></select>
          <input type="button" value="報表鎖定" onclick="lock++">
          <input type="button" id="_btnSyncNoqk" name="_btnSyncNoqk" value="差勤同步" onclick="runs++;go(this)">
          <div id="notice"></div><table><tr><td>新坡分隊</td>{cells}</tr><tr>{cells}</tr></table>
          <script>var runs=0,lock=0;function go(btn){{ACTION}}</script>"""
        def run(action,html=page):
            driver.get("data:text/html;charset=utf-8,"+quote(html.replace("ACTION",action)))
            wait = browser.WebDriverWait
            with patch.object(browser,"WebDriverWait",side_effect=lambda d,*_:wait(d,2,0.1)):
                browser.sync_attendance(driver,116,1,lambda:False)
        for action in (
                "if(confirm('是否同步差勤資料？'))alert('差勤同步完成！')",
                "setTimeout(()=>{const table=document.querySelector('table');table.outerHTML=table.outerHTML},250)",
                "btn.disabled=true;setTimeout(()=>{btn.disabled=false;let n=0;"
                "const timer=setInterval(()=>{document.querySelector('tr+tr textarea').value=++n===10?'公':String(n);"
                "if(n===10)clearInterval(timer)},40)},350)"):
            with self.subTest(action=action):
                run(action)
                self.assertEqual(driver.execute_script("return [runs,lock]"),[1,0])
                if "disabled" in action:
                    self.assertEqual(driver.execute_script("return document.querySelector('tr+tr textarea').value"),"公")
        with self.assertRaisesRegex(browser.BaseReadError,"^permission$"):
            run("alert('抱歉,只有主管權限能做此動作')")
        self.assertEqual(driver.execute_script("return [runs,lock]"),[1,0])
        for html in (page.replace("116年","115年"),page.replace(">01<",">02<"),
                     page.replace("新坡分隊","其他分隊"),page.replace("差勤同步","報表鎖定")):
            with self.assertRaises(browser.BaseReadError):
                run("alert('同步完成')",html)
            self.assertEqual(driver.execute_script("return [runs,lock]"),[0,0])
        for action in ("alert('是否儲存？')","month.textContent='勤務基準表 目前編輯月份為: 116年02月'",
                       "btn.disabled=true;setTimeout(()=>{btn.disabled=false;notice.textContent='同步失敗'},300)",
                       "notice.textContent='同步完成'"):
            with self.assertRaises(browser.BaseReadError):
                run(action,page.replace('id="notice">','id="notice">同步完成'))
            self.assertEqual(driver.execute_script("return [runs,lock]"),[1,0])

    def test_cleanup_requires_fresh_attendance_before_read_or_write(self):
        from app_core.overtime_browser import BaseReadError
        with patch.object(team,"background_driver"),patch.object(team,"login"),patch.object(
                team,"cleanup_members",return_value={}),patch.object(rt,"open_duty_base_table"),patch.object(
                rt,"select_base_month"),patch.object(team,"page_rows") as rows,patch.object(
                team,"remove_one") as remove,patch.object(team,"sync_attendance",side_effect=BaseReadError("sync")) as sync:
            for approved in (None,[Mock()]):
                with self.assertRaises(BaseReadError):
                    team.run_cleanup(("",""),None,116,1,approved,Mock(),lambda:None)
            self.assertEqual(sync.call_count,2)
            rows.assert_not_called()
            remove.assert_not_called()

    def test_attendance_before_excel_only_for_verified_whole_leave(self):
        plan=(1,"甲","幹部",{10:"△",24:"△"},{})
        top=["△"]*31
        lower=[""]*31
        lower[9],lower[23]="補","消"
        def cases(protected=()):
            return team.revision_items(plan,("分隊長",top,lower),{},116,1,protected,
                                       today=20261231,attendance=True)[0]
        self.assertEqual([(c.day,c.symbol,c.attendance) for c in cases()],[(10,"補",True),(24,"消",True)])
        self.assertIn("差勤第二列",cases()[0].label())
        self.assertEqual([c.day for c in cases([10])],[24])
        lower[9]="補8"
        top[23]="消"
        self.assertFalse(cases())
        top[23]="休4"
        self.assertFalse(cases())

    def test_continuous_leave_preserves_duty_prefix(self):
        top,lower=[""]*31,[""]*31
        days=(15,18,19,20,21,22,25)
        plan=(23,"甲","隊員",{d:"△" for d in days},{})
        for d in days:
            top[d-1],lower[d-1]="連△","△"
        pair=("隊員",top,lower)
        for opened in (False,True):
            self.assertEqual(team.revision_items(plan,pair,{},116,1,(),attendance=True,
                             today=20270101,open_sheet=opened),((),[]))
        stale=dict(no=23,name="甲",role="隊員",day=15,top="連△",lower="△",
                   target="△",attendance=True,hours=[],before="none")
        with self.assertRaisesRegex(ValueError,"身分、班表或勤務已變動"):
            full=(23,"甲","隊員",dict(enumerate(lower,1)),{})
            team.save_schedule(Mock(),Mock(),116,1,full,[stale],pair,Mock(),revision=True)
        lower[14]="補"
        lower[17]="△4"
        choices,blocked=team.revision_items(plan,pair,{},116,1,(),attendance=True,today=20270101)
        self.assertEqual([(c.day,c.symbol) for c in choices],[(15,"補")])
        self.assertEqual(len(blocked),1)
        self.assertIn("18日",blocked[0])

    def test_revision_three_way(self):
        pair=("隊員",["○","△","休2","○","○","○","△","○"],["","","","","","停1","",""])
        plan=(3,"甲","隊員",dict(enumerate(["△","○","△","","⊙","△","連△","連○"],1)),
              {4:[team.provisional(116,"隊員",4)]})
        baseline={str(d):[v,v,[]] for d,v in enumerate(pair[1],1)}
        baseline["3"]=["","休2",[8,9]]
        def diff():
            return team.revision_items(plan,pair,baseline,116,1,[],today=20261231)
        changes,blocked=diff()
        self.assertEqual([c.day for c in changes],[1,2,3,4,5,7,8])
        self.assertIn("差勤",str(blocked))
        baseline["1"]=["△","△",[]]
        del baseline["2"]
        pair[1][5]="△"
        changes,blocked=diff()
        self.assertEqual([c.day for c in changes],[3,4,5,7,8])
        self.assertIn("人工",str(blocked))
        self.assertIn("快照",str(blocked))
        changes,_=team.revision_items(plan,pair,baseline,116,1,[7],today=20270105)
        self.assertEqual([c.day for c in changes],[5,8])

    def test_open_sheet_revision(self):
        def compare(top="△",target="補",lower="",active=True,protected=(),base=None):
            plan=(15,"甲","隊員",{20:target},{20:[] if target else [team.provisional(116,"隊員",20)]})
            pair=("隊員",[""]*19+[top],[""]*19+[lower])
            return team.revision_items(plan,pair,base or {},116,1,protected,True,
                                       today=20261229,open_sheet=active)
        for top,target in (("△","補"),("補","△"),("休2","補"),("補",""),("○","病")):
            rows,blocked=compare(top,target,base={"20":["○","○",[]]})
            self.assertEqual(blocked,[])
            self.assertTrue(rows[0].open_sheet)
            self.assertEqual(rows[0].symbol,target)
        for opts in (dict(active=False),dict(lower="公8"),dict(protected=[20]),dict(top="停1"),dict(target="未知")):
            self.assertFalse(compare(**opts)[0])
        self.assertTrue(team.revision_detail("補",["","補休","20","08","20","8",""]))
        self.assertTrue(team.revision_detail("補",["","補休","20","08","20","12",""]))
        for code,label,end,h,note in (("補","補休","12","4",""),("補","補休","20","12","註記"),
                                      ("△","請休","20","12",""),("補","補休","20","10","")):
            self.assertFalse(team.revision_detail(code,["",label,"20","08",end,h,note]))

    def test_open_sheet_rest_resize(self):
        from app_core import overtime_browser
        from contextlib import ExitStack
        import sqlite3
        for kind,role,prior,desired in (("隊員","隊員",4,2),("幹部","小隊長",2,4)):
            with self.subTest(role=role), ExitStack() as stack:
                entry=team.provisional(116,kind,31)
                plan=(14,"甲",kind,{**dict.fromkeys(range(1,31),"○"),31:""},{31:[entry]})
                top=["○"]*30+[f"休{prior}"]
                pair=(role,top,[""]*31)
                def changes(active=True,protected=()):
                    return team.revision_items(plan,pair,{},116,1,protected,today=20261229,open_sheet=active)[0]
                self.assertFalse(changes(False))
                self.assertFalse(changes(protected=[31]))
                pair[2][30]="停1"
                self.assertFalse(changes())
                pair[2][30]=""
                choice,=changes()
                self.assertEqual(choice.before,tuple(range(8,8+prior)))
                self.assertEqual(choice.hours,tuple(range(8,8+desired)))
                review=dict(no=14,name="甲",role=role,day=31,top=top[-1],lower="",target="",
                            before=list(choice.before),hours=list(choice.hours),open_sheet=True)
                old=rt.build_entry(31,8,8+prior,31)
                rows=[rt.RestPopupRow(old,prior,Mock())]
                def remove():
                    rows.clear()
                    top[-1]=""
                button=rows[0].delete_button
                button.click.side_effect=remove
                def insert(driver,e):
                    rows.append(rt.RestPopupRow(e,e.hours,Mock()))
                    top[-1]=f"休{e.hours}"
                def stub(mod,fn,**kw):
                    return stack.enter_context(patch.object(mod,fn,**kw))
                stub(team,"popup",side_effect=lambda *_:rows[:])
                stub(team,"page_rows",return_value={"甲":pair})
                note=["異動"]
                stub(overtime_browser,"table_rows",side_effect=lambda *_:[
                    ["","休息","31","08",str(8+r.entry.hours),str(r.entry.hours),note[0]] for r in rows])
                stub(rt,"read_monthly_base_row",side_effect=lambda *_:dict(enumerate(top,1)))
                for fn in ("close_current_popup","select_base_month","wait_for_alert_if_any","wait_for_rest_popup"):
                    stub(rt,fn)
                save=stub(rt,"click_person_row_save")
                put=stub(rt,"fill_and_insert_entry",side_effect=insert)
                db=sqlite3.connect(":memory:")
                stack.callback(db.close)
                db.execute("CREATE TABLE provisional(id TEXT PRIMARY KEY,hours INTEGER)")
                def apply():
                    team.save_schedule(Mock(),db,116,1,plan,[review],pair,Mock(),revision=True,before_write=Mock())
                with self.assertRaises(ValueError):
                    apply()
                button.click.assert_not_called()
                note[0]=""
                apply()
                button.click.assert_called_once()
                put.assert_called_once()
                save.assert_not_called()
                self.assertEqual(rows[0].entry,entry)
                self.assertFalse(changes())

    def test_future_swap_candidates(self):
        def preview(top,target,*,kind="隊員",role="隊員",lower="",blocked=(),previous=None,
                    flag=True,today=20270102,rests=None):
            if rests is None:
                rests=[] if target else [team.provisional(116,kind,3)]
            plan=(1,"甲",kind,{3:target},{3:rests})
            pair=(role,["","",top],["","",lower])
            return team.revision_items(plan,pair,previous or {},116,1,blocked,flag,today=today)
        for kind,role,code,slots in (("隊員","隊員","休2",(8,9)),("幹部","小隊長","休4",(8,9,10,11))):
            for top,target in (("○",""),(code,"○")):
                with self.subTest(kind=kind,top=top):
                    changes,blocked=preview(top,target,kind=kind,role=role)
                    self.assertFalse(blocked)
                    c,=changes
                    self.assertTrue(c.future_swap)
                    self.assertEqual((c.before,c.hours),(slots,()) if target else ((),slots))
                    self.assertIn("未來調假",c.label())
                    self.assertNotIn("原排",c.label())
        for kwargs in (dict(flag=False),dict(flag=1),dict(today=20270103),dict(today=20270104),
                       dict(blocked=[3]),dict(lower="停1"),dict(role="分隊長"),
                       dict(previous={"3":["△","△",[]]}),dict(previous={"3":[]}),
                       dict(rests=[rt.build_entry(3,10,12,31)]),dict(rests=[])):
            with self.subTest(kwargs=kwargs):
                self.assertFalse(preview("○","",**kwargs)[0])
        for top,target in (("△",""),("連△",""),("○","△"),("休4","○"),("","○"),("休2","⊙"),
                           ("休2","連○"),("○","連○"),("⊙",""),("休2","△"),("○停1","")):
            with self.subTest(top=top,target=target):
                self.assertFalse(preview(top,target)[0])
        regular,_=preview("○","",previous={"3":["○","○",[]]})
        self.assertFalse(regular[0].future_swap)
        self.assertIn("原排",regular[0].label())

    def test_office_initial(self):
        rule=dict(month="116-01",red=[1,2,3,9,10,16,17,23,24,30,31],minimum=7)
        symbols=dict.fromkeys(range(1,32),"")
        symbols.update(dict.fromkeys([15,18,19,20,21,22,25],"△"))
        symbols.update(dict.fromkeys([14,16,17,23,24,26],"○"))
        def apply(rule=rule):
            return team.office_initial(symbols,116,1,rule)
        result=apply()
        self.assertEqual([d for d in result if result[d]=="連△"],[15,18,19,20,21,22,25])
        self.assertEqual([d for d in result if result[d]=="連○"],[16,17,23,24])
        self.assertEqual([result[14],result[26]],["○","○"])
        self.assertEqual(symbols[15],"△")
        self.assertEqual(apply(dict(rule,minimum=12)),symbols)
        for bad in (None,dict(rule,red=[]),dict(rule,month="115-01")):
            with self.assertRaises(ValueError):
                apply(bad)
        for code in ("補","公","病","喪","❤"):
            symbols[20]=code
            self.assertEqual(apply()[20],"連"+code)
        for code in ("⊙","消"):
            symbols[20]=code
            with self.assertRaises(ValueError):
                apply()
        symbols[20]=""
        self.assertEqual(apply(),symbols)

    def test_office_cross_month(self):
        jan=dict.fromkeys(range(1,32),"")
        jan.update({1:"△",2:"○",3:"○",4:"△"})
        dec=dict.fromkeys(range(1,32),"")
        dec.update({29:"△",30:"△",31:"△"})
        past=["休2"]*28+["△","△","△"]
        future=["△","○","○","△"]+["休2"]*27
        rule=dict(month="116-01",red=[1,2,3],previous=past)
        self.assertEqual(list(team.office_initial(jan,116,1,rule).values())[:4],["連○"]*3+["連△"])
        uncertain=set()
        team.office_initial(jan,116,1,dict(rule,previous=["休2"]*28+["連○","連△","連△"]),pending=uncertain)
        self.assertEqual(uncertain,{1,2,3,4})
        self.assertEqual(team.office_edge([""]*28+["○","△","△"],31,True),(["○","△","△"],True))
        prior=dict(month="115-12",red=[26,27],following=future)
        self.assertEqual(list(team.office_initial(dec,115,12,prior).values())[-3:],["連△"]*3)
        prior["following"][0:3]=["連○"]*3
        prior["following"][3]="連△"
        self.assertEqual(team.office_initial(dec,115,12,prior)[29],"連△")
        self.assertEqual(team.office_initial(jan,116,1,dict(rule,previous=["休2"]*31)),jan)
        self.assertEqual(team.office_initial(jan,116,1,dict(rule,previous=past[:-1]+["休4"])),jan)
        self.assertEqual(team.office_initial(jan,116,1,dict(month="116-01",red=[1,2,3])),jan)

    def test_office_following_not_scheduled(self):
        symbols=dict.fromkeys(range(1,32),"")
        symbols[31]="△"
        def preview(following):
            rule=dict(month="116-01",red=[25,30,31],following=following)
            pending=set()
            return team.office_initial(symbols,116,1,rule,pending=pending),pending
        for following in (None,[],[""]*28,[" 　"]*28):
            self.assertEqual(preview(following),(symbols,set()))
        for following in ([""]+["休2"]*27,["月補"]+[""]*27,["△"]*2+[""]*26):
            self.assertEqual(preview(following),(symbols,{31}))
        symbols.update(dict.fromkeys(range(25,32),"△"))
        planned,pending=preview(None)
        self.assertFalse(pending)
        self.assertEqual(planned[31],"連○")
        self.assertEqual(planned[29],"連△")

    def test_office_pending_edges(self):
        jan=dict.fromkeys(range(1,32),"")
        jan.update({1:"△",2:"○",3:"○",4:"△",31:"△"})
        rule=dict(month="116-01",red=[1,2,3],following=["休2"]*28)
        for boundary in (None,[],["△"]*30,["休2"]*29+["月補","○"],["休2"]*30+["消"]):
            with self.subTest(edge=boundary):
                pending=set()
                planned=team.office_initial(jan,116,1,dict(rule,previous=boundary),pending=pending)
                self.assertEqual(planned,jan)
                self.assertEqual(pending,{1,2,3,4})
        jan.update({1:"○",5:"△",6:"△",7:"△",8:"△",9:"△",10:"△"})
        pending=set()
        planned=team.office_initial(jan,116,1,dict(rule,previous=None),pending=pending)
        self.assertEqual(pending,{1,2,3})
        self.assertEqual(planned[4],"連△")
        self.assertEqual(planned[10],"連△")

    def test_smart_safety(self):
        plan=(1,"甲","隊員",{1:"△"},{})
        proof={"1":["○","○",[]]}
        for label,pair,source,protected in (
                ("缺人",None,proof,[]),
                ("職稱異動",("小隊長",["○"],[""]),proof,[]),
                ("人工變動",("隊員",["⊙"],[""]),proof,[]),
                ("差勤",("隊員",["○"],["△"]),proof,[]),
                ("停休",("隊員",["○"],["停1"]),proof,[]),
                ("未知來源",("隊員",["○"],[""]),{},[]),
                ("調動",("隊員",["○"],[""]),proof,[1])):
            with self.subTest(label):
                changes,blocked=team.revision_items(plan,pair,source,116,1,protected,today=20261231)
                self.assertFalse(changes)
                self.assertTrue(blocked)
        for code,label in (("○","輪休"),("⊙","月輪休"),("△","請假"),("連△","連休(請休)"),("連○","連休(輪休)")):
            with self.subTest(code):
                record=["",label,"1","08","20","8",""]
                self.assertTrue(team.revision_detail(code,record))
                self.assertFalse(team.revision_detail(code,record[:6]+["人工更正"]))
                self.assertFalse(team.revision_detail(code,record[:5]+["4",""]))
                self.assertFalse(team.revision_detail(code,["","公假",*record[2:]]))

    def test_smart_mixed_exact_readback(self):
        from qt_app import overtime_dialog as q
        def item(day):
            return dict(name="甲",no=1,day=day,personId="a"*32)
        task=dict(job="a",lease="b",mode="revision",action="confirm",nasBook=True,
                  selected=[],batches={"schedule":[item(1),item(2)],"rest":[item(3)]})
        for report,expected in (([[1,2],[1,1]],2),([[1,1],[1,1]],1),([[1,1],[1,3]],1),
                                ([[2,1],[2,2]],1),([[1,True],[1,2]],1),([[1,1]],1),([],1)):
            with self.subTest(report=report):
                def stub(send,part,*args):
                    send(dict(action="team_result",text="回查",verified=report if part["mode"]=="schedule" else [[1,3]]))
                with patch.object(q,"run_web_team",side_effect=stub) as run:
                    send=Mock()
                    q.run_smart(send,task,{},lambda:False,None,{"甲":"a"*32})
                    self.assertEqual(run.call_count,expected)
                    verified=send.call_args.args[0]["verified"]
                    if expected==2:
                        self.assertCountEqual(verified,[[1,1],[1,2],[1,3]])
                    elif report==[[1,1]]:
                        self.assertEqual(verified,report)
                    else:
                        self.assertEqual(verified,[])

    def test_smart_batch(self):
        from qt_app import overtime_dialog as q
        item=dict(name="甲",personId="a"*32)
        task=dict(job="a",lease="b",mode="revision",action="confirm",nasBook=True,
                  selected=["1"],revisionDays=[[1,"甲",2]],
                  batches={"rotation":[dict(item,no=1,day=3)],"rest":[dict(item,no=1,day=4)]})
        def stub(send,part,*args):
            if part["mode"]=="revision":
                send(dict(action="team_result",text="回查",firstRows=[[1,"甲",[]]],confirmedDays=[["甲",2,[]]]))
            else:
                send(dict(action="team_result",text="未確認",verified=[]))
        with patch.object(q,"run_web_team",side_effect=stub) as run:
            send=Mock()
            q.run_smart(send,task,{},lambda:False,None,{"甲":"a"*32})
            self.assertEqual(run.call_count,2)
            send.assert_called_once()
            self.assertEqual(send.call_args.args[0]["verified"],[[1,2]])
            self.assertEqual(send.call_args.args[0]["outcome"],"partial")
            self.assertIn("停止",send.call_args.args[0]["text"])
            run.reset_mock()
            q.run_smart(send,task,{},lambda:False,None,{"甲":"b"*32})
            run.assert_not_called()

    def test_revision_partial_confirm(self):
        from tempfile import TemporaryDirectory
        from contextlib import ExitStack
        from qt_app import overtime_dialog as q
        from app_core import overtime_browser
        top = ["休2","○","○"]+["休2"]*28
        lower = [""]*31
        rows=[["116年1月份"],["","","9"],["日","星期","甲"]]+[
            [str(i),"五","請" if i in (2,3) else ""] for i in range(1,32)]
        task=dict(job="rev",mode="revision",smart=True,month="116-01",leader="乙",lease="test",
                  nasBook=False,revisionBook="",baseline={"甲":{str(i):["○","○",[]] for i in (2,3)}})
        with TemporaryDirectory() as temp, ExitStack() as stack:
            stack.enter_context(patch.object(q,"__file__",str(Path(temp)/"app/qt_app/mod.py")))
            stack.enter_context(patch.object(q,"current_sheet",return_value=rows))
            final_reads=[]
            def page(*_):
                if len(attempts)==2:
                    final_reads.append(1)
                    if len(final_reads)==1:
                        return {}
                return {"甲":("隊員",top[:],lower[:])}
            stack.enter_context(patch.object(team,"page_rows",side_effect=page))
            stack.enter_context(patch.object(team,"popup",return_value=[]))
            stack.enter_context(patch.object(team,"login"))
            stack.enter_context(patch.object(team,"sync_attendance"))
            stack.enter_context(patch.object(team,"background_driver"))
            orig=team.revision_items
            stack.enter_context(patch.object(team,"revision_items",side_effect=lambda *a,**kw:orig(*a,today=20261231,**kw)))
            for k in ("open_duty_base_table","select_base_month","close_current_popup"):
                stack.enter_context(patch.object(rt,k))
            attempts=[]
            def details(*_):
                if top[1]=="補":
                    attempts.append(1)
                return [["",{"○":"輪休","△":"請休","補":"補休"}[top[i-1]],str(i),"08","20",
                         ("10" if len(attempts)==1 else "12") if top[i-1]=="補" else "8",""] for i in (2,3)]
            stack.enter_context(patch.object(overtime_browser,"table_rows",side_effect=details))
            stack.enter_context(patch.object(rt,"read_monthly_base_row",side_effect=lambda *_:dict(enumerate(top,1))))
            def fill(driver,name,edits,days):
                for day,value in edits.items():
                    top[day-1]=value
            stack.enter_context(patch.object(rt,"fill_monthly_base_row",side_effect=fill))
            save=stack.enter_context(patch.object(rt,"click_person_row_save"))
            def run(action="preview",selected=None):
                send=Mock()
                send.return_value={"revisionBook":source}
                q.run_web_team(send,dict(task,action=action,selected=selected),{"乙":("fake","fake")},lambda:False)
                return send.call_args.args[0]
            def choices():
                result=run()
                self.assertTrue(result["ready"],result["text"])
                self.assertEqual(len(result["choices"]),2)
                self.assertEqual(set(result["smartRows"]),set(result["choices"]))
                self.assertEqual(result["smartObserved"]["甲"][:2],[9,"隊員"])
                return list(result["choices"])[:1]
            task["officeRule"]=dict(month="116-01",red=[1,2,3],adjacent={})
            source=""
            rows[3][2]="休"
            result=run()
            self.assertFalse(result["ready"])
            self.assertEqual([note["day"] for note in result["smartBlocked"]],[1,2,3])
            rows[3][2]=""
            source="新坡勤務表116年1月.xlsm"
            run("confirm",choices())
            source=""
            ids=choices()
            lower[1]="停1"
            run("confirm",ids)
            lower[1]=""
            ids=choices()
            rows[4][2]="月"
            self.assertIn("變動",run("confirm",ids)["text"])
            rows[4][2]="請"
            save.assert_not_called()
            result=run("confirm",choices())
            self.assertEqual(result.get("confirmedDays"),[["甲",2,[]]],result["text"])
            self.assertEqual(top[1:3],["△","○"])
            save.assert_called_once()
            task["baseline"]={}
            task["officeRule"].update(cutoff=1798646400,sheetSource="x"*30)
            rows[4][2]="補"
            rows[5][2]="休"
            plan=q.sheet_initial(116,1,rows)
            with patch.object(q,"adjustment_plan",return_value=plan) as read:
                result=run()
                ids=list(result["choices"])
                self.assertEqual(len(ids),1,result["text"])
                self.assertTrue(result["smartRows"][ids[0]]["openSheet"])
                read.side_effect=[plan,ValueError("sheet_changed")]
                self.assertFalse(run("confirm",ids).get("confirmedDays"))
                self.assertEqual(top[1],"△")
                save.assert_called_once()
                read.side_effect=None
                ids=list(run()["choices"])
                self.assertEqual(run("confirm",ids)["confirmedDays"],[["甲",2,[]]])
                self.assertEqual(top[1],"補")
                self.assertEqual(len(attempts),2)
                self.assertEqual(len(final_reads),2)
                self.assertEqual(save.call_count,2)

    def test_missing_staff_readback(self):
        from tempfile import TemporaryDirectory
        from contextlib import ExitStack
        from qt_app import overtime_dialog as q
        rows=[["116年1月份"],["","","9","10","11","12"],["日","星期","甲","乙","丙","丁"]]+[
            [str(i),"五","休","休","休","休"] for i in range(1,32)]
        table={"甲":("隊員",[""]*31,[""]*31),"丙":None,"丁":("實習生",[""]*31,[""]*31)}
        task=dict(job="incomplete",mode="sheetInitial",month="116-01",leader="乙",lease="test")
        with TemporaryDirectory() as temp, ExitStack() as stack:
            stack.enter_context(patch.object(q,"__file__",str(Path(temp)/"app/qt_app/mod.py")))
            stack.enter_context(patch.object(q,"current_sheet",return_value=rows))
            stack.enter_context(patch.object(team,"page_rows",return_value=table))
            stack.enter_context(patch.object(team,"popup",return_value=[]))
            for obj,methods in ((team,("login","background_driver","sync_attendance")),
                                (rt,("open_duty_base_table","select_base_month","close_current_popup"))):
                for method in methods:
                    stack.enter_context(patch.object(obj,method))
            def record(driver,db,year,month,plan,changes,check):
                table[plan[1]][1][:]=[c.symbol for c in changes]
            save=stack.enter_context(patch.object(team,"save_person",side_effect=record))
            def run(action):
                send=Mock()
                q.run_web_team(send,dict(task,action=action),{"乙":("fake","fake")},lambda:False)
                return send.call_args.args[0]
            self.assertTrue(run("preview")["ready"])
            done=run("confirm")
            save.assert_called_once()
            self.assertEqual([r[1] for r in done["reference"]],["甲","乙","丙","丁"])
            self.assertEqual([r[1] for r in done["firstRows"]],["甲"])
            self.assertEqual({r[0] for r in done["confirmedDays"]},{"甲"})
            table["甲"][1][:]=[""]*31
            for day in range(1,32):
                rows[day+2][2]="請" if day in (1,4,31) else "休" if day in (2,3) else ""
            task["officeRule"]=dict(month="116-01",red=[1,2,3],adjacent={"乙":{"previous":["△"]*31}})
            preview=run("preview")
            self.assertIn("跨月",preview["text"])
            self.assertEqual([r[2] for r in preview["auditCells"]],list(range(5,32)))
            task["officeRule"]["adjacent"]["甲"]={"previous":["休2"]*28+["△"]*3}
            preview=run("preview")
            self.assertEqual([r[2] for r in preview["auditCells"]],list(range(1,32)))
            self.assertEqual([r[3] for r in preview["auditTargets"][:4]],["連○","連○","連○","連△"])
            task["officeRule"]["adjacent"]["甲"]["previous"][-1]="休2"
            run("confirm")
            save.assert_called_once()

    def test_sheet_initial_entry(self):
        from tempfile import TemporaryDirectory
        from contextlib import ExitStack
        from qt_app import overtime_dialog as q
        table={"乙":("小隊長",[""]*31,[""]*31),"甲":("隊員",["公"]+[""]*30,[""]*31)}
        rows=[["116年1月份"],["","","9","10"],["日","星期","甲","乙"]]+[
            [str(i),"五","休" if i==2 else "","月" if i==2 else ""] for i in range(1,32)]
        task=dict(job="test",mode="sheetInitial",month="116-01",leader="乙",lease="test")
        with TemporaryDirectory() as temp, ExitStack() as stack:
            stack.enter_context(patch.object(q,"__file__",str(Path(temp)/"app/qt_app/mod.py")))
            stack.enter_context(patch.object(q,"current_sheet",return_value=rows))
            stack.enter_context(patch.object(team,"page_rows",return_value=table))
            stack.enter_context(patch.object(team,"popup",return_value=[]))
            stack.enter_context(patch.object(team,"login"))
            stack.enter_context(patch.object(team,"sync_attendance"))
            stack.enter_context(patch.object(team,"background_driver"))
            for k in ("open_duty_base_table","select_base_month","close_current_popup"):
                stack.enter_context(patch.object(rt,k))
            save=stack.enter_context(patch.object(team,"save_person"))
            def run(action):
                send=Mock()
                q.run_web_team(send,dict(task,action=action),{"乙":("fake","fake")},lambda:False)
                return send.call_args.args[0]
            result=run("preview")
            self.assertTrue(result["ready"],result["text"])
            save.assert_not_called()
            rows[3][2]="月"
            self.assertIn("變動",run("confirm")["text"])
            save.assert_not_called()
            self.assertTrue(run("preview")["ready"])
            self.assertNotIn("firstRows",result)
            def record(driver,db,year,month,plan,changes,check):
                for c in changes:
                    table[plan[1]][1][c.day-1]=c.symbol or f"休{c.entries[0].hours}"
            save.side_effect=record
            done=run("confirm")
            self.assertTrue(done["confirmedDays"])
            table["甲"][1][1:]=[""]*30
            table["乙"][1][:]=[""]*31
            self.assertEqual(done["firstRows"][0][:2],[9,"甲"])
            self.assertEqual(done["firstRows"][0][2][0],"公")
            self.assertEqual(done["reference"][0][2][1],"○")
            self.assertEqual(save.call_count,2)
            a,b=[call.args for call in save.call_args_list]
            self.assertEqual(a[4][:2],(9,"甲"))
            self.assertNotIn(1,[c.day for c in a[5]])
            self.assertEqual(a[4][3][2],"○")
            self.assertEqual(a[4][4][3][0].hours,2)
            self.assertEqual(b[4][4][1][0].hours,4)
            self.assertEqual(b[4][3][2],"⊙")
            task["officeRule"]=dict(month="116-01",red=[1,2,3,9,10,16,17,23,24,30,31],minimum=7)
            for day in range(15,26):
                rows[day+2][2]="休" if day in (16,17,23,24) else "請"
            save.reset_mock()
            preview=run("preview")
            self.assertIn("15日 連△",preview["text"])
            self.assertIn("16日 連○",preview["text"])
            task["officeRule"]["red"].append(18)
            run("confirm")
            save.assert_not_called()
            task["officeRule"]["red"].pop()
            table["甲"][1][14]="△"
            self.assertIn("既有",run("preview")["text"])
            table["甲"][1][14]=""
            self.assertTrue(run("preview")["ready"])
            run("confirm")
            approved=save.call_args_list[0].args[5]
            self.assertEqual([c.day for c in approved if c.symbol=="連△"],[15,18,19,20,21,22,25])
            self.assertEqual([c.day for c in approved if c.symbol=="連○"],[16,17,23,24])
            rows[2][3]="甲"
            self.assertFalse(run("preview")["ready"])
            rows[2][3]="乙"
            rows[4][2]="未知"
            self.assertFalse(run("preview")["ready"])
            self.assertEqual(save.call_count,2)

    def test_rest_preview_rechecks_paid(self):
        missed=[1,[30,31],"missed","火警","2026-12-02","2026-12-09"]
        paid=[9,[26,27],"paid","火警",*missed[4:]]
        proof=[dict(missed=missed,paid=paid,hours=[24,25,26,27])]
        plan=(4,"甲","幹部",{1:"",9:"",23:""},{1:[rt.RestEntry(1,2,6,2,8)],9:[rt.RestEntry(9,10,0,10,4)],23:[rt.RestEntry(23,23,11,23,15)]})
        pair=("小隊長",["休0"]+["○"]*7+["休4"]+["○"]*13+["休2"],[""]*23)
        rows=[rt.RestPopupRow(rt.RestEntry(1,2,6,2,6),0,None),rt.RestPopupRow(plan[4][9][0],4,None),
              rt.RestPopupRow(rt.RestEntry(23,23,8,23,10),2,None)]
        review=[dict(day=23,settled=proof)]
        self.assertFalse(team.compare(plan,pair,rows,{},"rest")[0])
        self.assertEqual([c.day for c in team.compare(plan,pair,rows,{},"rest",review=review)[0]],[23])
        self.assertFalse(team.compare(plan,pair,rows[1:],{},"rest",review=review)[0])
        self.assertFalse(team.compare(plan,pair,rows[::2],{},"rest",review=review)[0])

    def test_rest_timeout_confirms_full_popup_without_resubmission(self):
        from contextlib import ExitStack
        old = rt.RestPopupRow(rt.RestEntry(21,21,8,21,10),2,None)
        new = rt.RestPopupRow(rt.RestEntry(21,21,12,21,14),2,None)
        keep = rt.RestPopupRow(rt.RestEntry(22,22,8,22,10),2,None)
        change = team.Change(21,"manual","",(new.entry,),(old.key,),"休2","")
        driver = Mock(current_window_handle="main",window_handles=["main"])
        pair = ("隊員",["休2"]*31,[""]*31,12,26)
        for rows,ok in (([keep,new],True),([old,keep],False),([new],False),([new,new,keep],False)):
            with self.subTest(ok=ok),ExitStack() as stack:
                stack.enter_context(patch.object(rt,"select_base_month"))
                stack.enter_context(patch.object(rt,"close_current_popup"))
                stack.enter_context(patch.object(team,"page_rows",return_value={"甲":pair}))
                stack.enter_context(patch.object(team,"popup",return_value=rows))
                save = stack.enter_context(patch.object(team,"save_person",side_effect=rt.TimeoutException()))
                args = (driver,Mock(),115,12,(8,"甲","隊員",{},{}),(change,),lambda:None,[],[old,keep],"main",pair)
                if ok:
                    self.assertTrue(team.save_reviewed_rest(*args))
                else:
                    with self.assertRaises(ValueError):
                        team.save_reviewed_rest(*args)
                save.assert_called_once()

    def test_rest_preview_name_is_not_login(self):
        from qt_app import overtime_dialog as q
        item=dict(day=25,name="乙",role="隊員",no=20,byName=True)
        task=dict(action="confirm",mode="rest",review=[item])
        q.bind_task(task,{})
        for other,accounts in ((dict(task,mode="schedule"),{}),(task,{"乙":"a"*32})):
            with self.assertRaises(ValueError):
                q.bind_task(other,accounts)
        member=dict(name="乙",personId="",number="20",historyCodes={str(i):"" for i in range(1,32)},top=[""]*31)
        refresh=dict(action="query",restNames=["乙"],teamDays=[[20,"乙",25]],previous=dict(people=[member]))
        q.bind_task(refresh,{})
        for other in (dict(refresh,restNames=[]),dict(refresh,teamDays=[[21,"乙",25]]),
                      dict(refresh,previous=dict(people=[member,member])),dict(action="verify",index=0,previous=refresh["previous"])):
            with self.assertRaises(ValueError):
                q.bind_task(other,{})
        args=(Mock(),Mock(),115,12,(20,"乙","隊員",{},{}),(),lambda:None,[item],[],"main",("隊員",[],[]))
        with patch.object(rt,"find_person_link") as lookup,patch.object(team,"save_person") as save:
            for link in (rt.PersonLink("甲","123",0),rt.PersonLink("乙","",0)):
                lookup.return_value=link
                with self.assertRaises(ValueError):
                    team.save_reviewed_rest(*args)
            save.assert_not_called()
            lookup.return_value=rt.PersonLink("乙","123",0)
            self.assertFalse(team.save_reviewed_rest(*args))
            save.assert_called_once()

    def test_duty_only_captain_requires_live_match_before_saving(self):
        from qt_app import overtime_dialog as q
        driver = Mock()
        pair = ("分隊長",["休2"],[""],1,2)
        with patch.object(q,"identity_seed",return_value=b"x"*32), \
             patch.object(rt,"find_person_link") as lookup,patch.object(team,"save_person") as save:
            review = [dict(name="甲",no=1,role="分隊長",personId=q.duty_identity("1234"))]
            task = dict(action="confirm",mode="rest",review=review)
            q.bind_task(task,{})
            args = (driver,Mock(),115,12,(1,"甲","幹部",{},{}),(),lambda:None,review,[],"main",pair,task["_check_duty"])
            lookup.return_value.staff_no="9999"
            with self.assertRaises(ValueError):
                team.save_reviewed_rest(*args)
            save.assert_not_called()
            lookup.return_value.staff_no="1234"
            self.assertFalse(team.save_reviewed_rest(*args))
            save.assert_called_once()

    def test_month_floor_waiver_only_while_open(self):
        from datetime import date
        pair=("隊員",[],[],11,24)
        item=dict(old=2,hours=[],floor=24,total=24,workdays=11)
        self.assertTrue(team.month_safe([item],pair,115,12,date(2026,12,31)))
        self.assertFalse(team.month_safe([item],pair,115,12,date(2027,1,1)))
        self.assertFalse(team.month_safe([dict(item,total=25)],pair,115,12,date(2026,12,15)))

    def test_settlement_clock_and_stale_review(self):
        from datetime import datetime
        before=datetime(2027,1,1,7,59)
        after=datetime(2027,1,1,8)
        pair=("隊員",[],[],11,24)
        item=dict(old=2,hours=[],floor=24,total=24,workdays=11,
                  changes=[[1,[30,31],"missed","救護","2026-12-02",""]])
        self.assertTrue(team.month_safe([item],pair,115,12,before))
        self.assertFalse(team.month_safe([item],pair,115,12,after))
        item.update(old=0,hours=[30,31],restore=True)
        self.assertFalse(team.month_safe([item],pair,115,12,before))
        self.assertTrue(team.month_safe([item],pair,115,12,after))

    def test_paid_rest_extension(self):
        plan=(23,"甲","隊員",{28:""},{28:[rt.RestEntry(28,28,16,28,19)]})
        item=dict(day=28,role="隊員",top="休2",lower="",old=2,hours=[16,17,18],original=[16,17,18],
                  repayment=True,changes=[[28,[18],"paid","救護","2026-12-22","2026-12-28"]])
        pair=("隊員",[""]*27+["休2"],[""]*28)
        rows=[rt.RestPopupRow(rt.RestEntry(28,28,16,28,18),2,Mock())]
        self.assertEqual(team.calendar_change(plan,pair,rows,item).entries,tuple(plan[4][28]))
        item["changes"][0][1]=[17]
        self.assertIsNone(team.calendar_change(plan,pair,rows,item))

    def test_restore_closed_calendar(self):
        src=rt.RestEntry(1,2,6,2,8)
        plan=(1,"甲","隊員",{1:""},{1:[src]})
        for old in (0,1):
            item=dict(day=1,role="隊員",top=f"休{old}",lower="",old=old,hours=[30,31],original=[30,31],
                      restore=True,changes=[[1,list(range(30+old,32)),"missed","火警","2026-12-02",""]])
            pair=("隊員",[item["top"]],[""])
            rows=[rt.RestPopupRow(rt.RestEntry(1,2,6,2,6+old),old,Mock())]
            self.assertEqual(team.calendar_change(plan,pair,rows,item).entries,(src,))
            item["hours"]=[30]
            self.assertIsNone(team.calendar_change(plan,pair,rows,item))

    def test_calendar_shortening(self):
        src=rt.RestEntry(1,2,6,2,8)
        plan=(1,"甲","隊員",{1:""},{1:[src]})
        item=dict(day=1,role="隊員",top="休2",lower="",old=2,hours=[],original=[30,31],
                  changes=[[1,[30,31],"missed","火警","2026-12-02","2026-12-05"]])
        def check():
            return team.calendar_change(plan,("隊員",["休2"],[""]),[rt.RestPopupRow(src,2,Mock())],item)
        self.assertEqual(check().entries[0].hours,0)
        item["hours"]=[31]
        self.assertIsNone(check())

    def test_calendar_preserves_unaffected_segment_and_verifies(self):
        keep = rt.RestPopupRow(rt.RestEntry(2,2,12,2,14),2,Mock())
        extra = rt.RestPopupRow(rt.RestEntry(2,2,18,2,20),2,Mock())
        plan = (15,"甲","隊員",{1:"",2:""},{2:[keep.entry,extra.entry]})
        pair = ("隊員",["","休4"],["",""],10,24)
        item = dict(day=2,role="隊員",top="休4",lower="",old=4,hours=[12,13],original=[12,13,18,19],
                    changes=[[2,[18,19],"return","救護","2026-11-27","2026-12-02"]],
                    total=24,workdays=10,floor=22)
        rows = [extra,keep]
        change = team.calendar_change(plan,pair,rows,item)
        self.assertEqual(change.entries,(keep.entry,))
        self.assertFalse(team.month_safe([item,item],pair))
        table = [["","休息","2","","","",""] for _ in rows]
        from contextlib import ExitStack
        with ExitStack() as stack:
            for name in ("close_current_popup","select_base_month","wait_for_alert_if_any"):
                stack.enter_context(patch.object(rt,name))
            stack.enter_context(patch("app_core.overtime_browser.table_rows",return_value=table))
            stack.enter_context(patch.object(team,"page_rows",return_value={"甲":pair}))
            stack.enter_context(patch.object(team,"popup",side_effect=[rows,[keep]]))
            stack.enter_context(patch.object(rt,"wait_for_rest_popup",return_value=[keep]))
            edit = stack.enter_context(patch.object(team,"edit_single_rest"))
            team.save_person(Mock(),Mock(),115,12,plan,[change],lambda:None,direct=True,review=[item])
            extra.delete_button.click.assert_called_once()
            keep.delete_button.click.assert_not_called()
            edit.assert_not_called()

    def test_stale_calendar_stops_before_browser(self):
        from qt_app import overtime_dialog as q
        task=dict(action="confirm",mode="rest",leader="乙",month="115-12",job="test",
                  lease="a",nasBook=True,restSheet="x"*25,review=[
                      dict(name="甲",day=1,role="隊員",changes=[[1,[29],"return","火警","2026-11-27","2026-12-02"]])])
        replies=[]
        import hashlib
        task["digest"]=hashlib.sha256(b"book").hexdigest()
        with patch("app_core.overtime_browser.read_changes"),patch.object(q,"receive_book",return_value=b"book"), \
                patch("app_core.overtime_browser.read_schedule") as read,patch.object(team,"background_driver") as browser:
            q.run_web_team(replies.append,task,{},lambda:False)
        read.assert_called_once()
        browser.assert_not_called()
        self.assertIn("未登打",replies[-1]["text"])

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

    @unittest.skipUnless(os.environ.get("SINPOSMART_FORM_TEST_CHROMEDRIVER"),"需本機 ChromeDriver")
    def test_rotation_popup_with_rest_memos(self):
        from urllib.parse import quote
        from selenium import webdriver
        from selenium.webdriver.chrome.service import Service
        options = webdriver.ChromeOptions()
        options.add_argument("--headless=new")
        driver=webdriver.Chrome(service=Service(os.environ["SINPOSMART_FORM_TEST_CHROMEDRIVER"]),options=options)
        self.addCleanup(driver.quit)
        driver.get("data:text/html;charset=utf-8,"+quote("""
          <select id="_selOFFTYPE"></select><button id="_btnInsert">新增</button>
          <table><tbody>
          <tr><td>日假</td><td>輪休</td><td>6</td><td>08</td><td>20</td><td>8</td><td></td><td><button>刪除</button></td></tr>
          <tr><td>小時假</td><td>停休</td><td>6</td><td>08</td><td>10</td><td>2</td><td>出勤</td><td>通過</td><td><button>刪除</button></td></tr>
          <tr><td>小時假</td><td>休息</td><td>6</td><td>08</td><td>08</td><td>0</td><td>出勤未休</td><td><button id="rest" onclick="this.closest('tr').remove()">刪除</button></td></tr>
          <tr><td>小時假</td><td>休息</td><td>11</td><td>04</td><td>08</td><td>4</td><td>補回</td><td><button>刪除</button></td></tr>
          </tbody></table>"""))
        pair=("隊員",[""]*5+["○休0停2"],[""]*5+["停2"])
        from app_core.overtime_browser import rest_check
        from app_core.overtime import Person
        self.assertEqual(rest_check(driver,115,12,Person("甲",*pair,"2")),"")
        before=team.protected_rows(driver,6)
        rows=rt.read_rest_popup(driver,115,12)
        item=team.candidate(2,"甲",pair,6,rows,before)
        self.assertIsNotNone(item)
        self.assertEqual(len(before),2)
        target,=[r for r in rows if r.key==item.key]
        self.assertEqual(target.delete_button.get_attribute("id"),"rest")
        target.delete_button.click()
        self.assertEqual(team.protected_rows(driver,6),before)
        self.assertEqual([r.entry.duty_day for r in rt.read_rest_popup(driver,115,12)],[11])

    def test_rest_note_does_not_change_day_hours_or_controls(self):
        driver=Mock()
        button=Mock()
        for times in (["06","08","08","0"],["06","06","08","06","08","0"]):
            driver.execute_script.return_value=[{"fields":times+["出勤未休"],"deleteButton":button}]
            row,=rt.read_rest_popup(driver,115,12)
            self.assertEqual((row.entry.duty_day,row.recorded_hours),(6,0))
            self.assertIs(row.delete_button,button)
        for fields in (["06","08","","0","出勤"],["06","08","08","0","2"],["06","08","08","0","11:30"]):
            driver.execute_script.return_value=[{"fields":fields,"deleteButton":button}]
            with self.assertRaises(RuntimeError):
                rt.read_rest_popup(driver,115,12)
        button.click.assert_not_called()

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

    def test_25_people_initial_preview_and_save(self):
        from contextlib import ExitStack
        from tempfile import TemporaryDirectory
        driver=Mock()
        people=[(i,chr(0x4e10+i),"幹部" if i<=5 else "A班") for i in range(1,28)]
        plans=[(no,name,kind,{1:"○",2:""},{2:[team.provisional(116,kind,2)]}) for no,name,kind in people]
        table={name:("小隊長" if kind=="幹部" else "隊員",["",""],["",""]) for _,name,kind in people[:25]}
        saved=[]
        entries={name:[] for name in table}
        def popup(driver,name,*_):
            driver.person=name
            return entries[name].copy()
        def insert(driver,entry):
            entries[driver.person].append(rt.RestPopupRow(entry,entry.hours,None))
        def wait(driver,year,month,expected):
            self.assertEqual(rt.rest_row_counts(entries[driver.person]),expected)
            return entries[driver.person]
        with TemporaryDirectory() as temp, ExitStack() as stack:
            stack.enter_context(patch.object(team,"source",return_value=(plans,[])))
            stack.enter_context(patch.object(team,"background_driver",return_value=driver))
            stack.enter_context(patch.object(team,"page_rows",return_value=table))
            stack.enter_context(patch.object(team,"popup",side_effect=popup))
            stack.enter_context(patch.object(team,"login"))
            sync = stack.enter_context(patch.object(team,"sync_attendance"))
            for k in ("open_duty_base_table","select_base_month","close_current_popup"):
                stack.enter_context(patch.object(rt,k))
            def read(name):
                return dict(enumerate(table[name][1],1))
            for k,fn in dict(read_monthly_base_row=lambda d,n,days:read(n),
                    fill_monthly_base_row=lambda d,n,leave,days:table[n][1].__setitem__(0,leave[1]),
                    click_person_row_save=lambda d,n:saved.append(n),
                    read_requeried_monthly_row=lambda d,plan:read(plan.name),
                    fill_and_insert_entry=insert,wait_for_rest_popup=wait).items():
                stack.enter_context(patch.object(rt,k,side_effect=fn))
            def run(approved):
                return team.run_team(("x","y"),None,116,1,False,approved,lambda _:None,
                                     lambda:None,Path(temp)/"test.db")
            changes,_=run(None)
            self.assertFalse(saved)
            self.assertEqual(len(changes),25)
            _,text=run(changes)
            self.assertIn("回查完成 25／25",text)
            self.assertEqual(sync.call_count,2)  # One preview and one confirmation, not 25 syncs per operation.
            self.assertEqual(saved,list(table))
            self.assertEqual([v[0].recorded_hours for v in entries.values()],[4]*5+[2]*20)

    def test_schedule_scoped_write_and_readback(self):
        from contextlib import ExitStack
        from app_core import overtime_browser
        from tempfile import TemporaryDirectory
        from io import BytesIO
        from openpyxl import Workbook
        book = Workbook()
        sheet = book.active
        sheet.title = "輪休基準表"
        sheet["D2"],sheet["E2"],sheet["G2"] = 115,12,31
        for col,values in enumerate((("番號",28),("姓名","甲"),("班表欄位","隊員")),37):
            for row,value in enumerate(values,5):
                sheet.cell(row,col).value = value
        for day in (26,27):
            sheet = book.create_sheet(f"{day}號")
            sheet["C5"] = "休息"
            for i in range(24):
                sheet.cell(10+i,2).value = f"{(8+i)%24}-{(9+i)%24}"
                sheet.cell(10+i,3).value = "28" if day==26 and i in (4,5) else "9"
        sheet = book.active
        sheet["C3"] = "115年12月份輪休基準表"
        sheet["E4"],sheet["E5"] = 28,"甲"
        for d in range(1,32):
            sheet.cell(5+d,3).value = d
        sheet["E32"] = "休"
        for case in ("swap","revision","future_swap","only26","only27","stale","conflict","excel","lost","wrong","other"):
            with self.subTest(case=case), TemporaryDirectory() as tmp, ExitStack() as stack:
                sheet["E32"] = None if case=="stale" else "休"
                buf = BytesIO()
                book.save(buf)
                def item(day,top,target,before,hours):
                    return dict(no=28,name="甲",role="隊員",day=day,top=top,lower="",target=target,
                                before=before,hours=hours,personId="a"*32)
                review = [item(26,"○","","none",[12,13]),item(27,"休2","○",[8,9],[])]
                if case=="excel":
                    review[0]["hours"] = [8,9]
                if case in ("only26","only27"):
                    review = [i for i in review if str(i["day"]) in case]
                cells = dict.fromkeys(range(1,32),"")
                cells.update({20:"休2",26:"○",27:"休2"})
                rests = {d:rt.build_entry(d,8,10,31) for d in (20,27)}
                writes = []
                def remove():
                    writes.append(("delete",27))
                    rests.pop(27)
                    cells[27] = ""
                    if case=="lost":
                        raise rt.TimeoutException()
                def rows(*_):
                    return [rt.RestPopupRow(e,e.hours,Mock(click=Mock(side_effect=remove)) if d==27 else None)
                            for d,e in rests.items()]
                def raw(_):
                    result = [["整日假","輪休",str(d),"08","20","8",""] for d,v in cells.items() if v=="○"]
                    result += [["小時假","休息",str(d),f"{e.start_hour:02}",f"{e.end_hour:02}",str(e.hours),""]
                               for d,e in rests.items()]
                    if case=="conflict":
                        result.append(["小時假","停休","27","10","12","2",""])
                    return result
                def fill(driver,name,values,days):
                    writes.append(("fill",values))
                    cells.update(values)
                    if case=="other":
                        cells[22] = "○"
                def insert(driver,e):
                    writes.append(("insert",e))
                    if case!="wrong":
                        rests[e.duty_day] = e
                        cells[e.duty_day] = "休2"
                def stub(module,name,**kw):
                    return stack.enter_context(patch.object(module,name,**kw))
                stub(rt,"download_monthly_base_csv",side_effect=AssertionError("不可使用 Google 登打"))
                stub(team,"login")
                stub(team,"sync_attendance")
                stub(team,"background_driver",return_value=Mock(current_window_handle="main"))
                stub(team,"page_rows",side_effect=lambda *_:{"甲":("隊員",list(cells.values()),[""]*31,15,30)})
                stub(team,"popup",side_effect=rows)
                stub(rt,"wait_for_rest_popup",side_effect=rows)
                stub(overtime_browser,"table_rows",side_effect=raw)
                for name in ("open_duty_base_table","select_base_month","close_current_popup","wait_for_alert_if_any"):
                    stub(rt,name)
                stub(rt,"read_monthly_base_row",side_effect=lambda *_:cells.copy())
                stub(rt,"fill_monthly_base_row",side_effect=fill)
                save = stub(rt,"click_person_row_save")
                stub(rt,"fill_and_insert_entry",side_effect=insert)
                verified = []
                if case=="future_swap":
                    from qt_app import overtime_dialog as q
                    stub(q,"__file__",new=str(Path(tmp)/"worker/qt_app/mod.py"))
                    table=[["115年12月份"],["","","28"],["日","星期","甲"]]+[
                        [str(i),"五","休" if i==27 else ""] for i in range(1,32)]
                    stub(q,"current_sheet",return_value=table)
                    original=team.revision_items
                    stub(team,"revision_items",side_effect=lambda *a:original(*a,today=20261201))
                    task=dict(job="future-test",mode="revision",smart=True,month="115-12",leader="乙",
                              lease="test",nasBook=False,revisionBook="",baseline={},officeRule={})
                    def send_task(selected=None):
                        send=Mock(return_value={"revisionBook":""})
                        q.run_web_team(send,dict(task,action="confirm" if selected else "preview",selected=selected),
                                       {"乙":("fake","fake")},lambda:False)
                        return send.call_args.args[0]
                    self.assertFalse(send_task()["ready"])
                    task["officeRule"]["allowFutureSwap"]=True
                    def choices():
                        preview=send_task()
                        self.assertTrue(preview["ready"],preview["text"])
                        self.assertNotIn("不能覆寫",preview["text"])
                        return {v["day"]:k for k,v in preview["smartRows"].items() if v["futureSwap"]}
                    picked=choices()
                    self.assertEqual(set(picked),{26,27})
                    rests[27]=rt.build_entry(27,10,12,31)
                    send_task([picked[27]])
                    self.assertEqual(set(choices()),{26})
                    rests[27]=rt.build_entry(27,8,10,31)
                    picked=choices()
                    task["officeRule"]["allowFutureSwap"]=False
                    send_task([picked[27]])
                    self.assertEqual(writes,[])
                    task["officeRule"]["allowFutureSwap"]=True
                    picked=choices()
                    result=send_task([picked[26]])
                    self.assertEqual(result.get("confirmedDays"),[["甲",26,[8,9]]],result["text"])
                    self.assertEqual((cells[26],cells[27]),("休2","休2"))
                    count=len(writes)
                    send_task([picked[27]])
                    self.assertEqual(len(writes),count)
                    result=send_task([choices()[27]])
                    self.assertEqual(result.get("confirmedDays"),[["甲",27,[]]],result["text"])
                    self.assertEqual((cells[20],cells[26],cells[27]),("休2","休2","○"))
                    self.assertEqual(save.call_count,2)
                    continue
                if case=="revision":
                    original=team.revision_items
                    stub(team,"revision_items",side_effect=lambda *a:original(*a,today=20261201))
                    def revise(approved=None):
                        return team.run_team(("",""),buf.getvalue(),115,12,"revision",approved,Mock(),lambda:None,
                                             Path(tmp)/"local.sqlite",baseline={"甲":{"26":["○","○",[]],
                                             "27":["","休2",[8,9]]}},check_source=Mock(),readback=report)
                    report={}
                    options,text=revise()
                    self.assertEqual(writes,[])
                    self.assertEqual([c.day for c in options[28,"甲"]],[26,27])
                    _,text=revise(options)
                    self.assertEqual(report.get("confirmedDays"),[["甲",26,[12,13]],["甲",27,[]]],text)
                    self.assertEqual((cells[20],cells[26],cells[27]),("休2","休2","○"))
                    save.assert_called_once()
                    continue
                _,text = team.run_team(("",""),buf.getvalue(),115,12,"schedule",{(28,"甲"):review},
                                       Mock(),lambda:None,Path(tmp)/"local.sqlite",verified=verified)
                if case in ("stale","conflict","excel","lost","wrong","other"):
                    self.assertEqual(verified,[])
                    if case in ("stale","conflict","excel"):
                        self.assertEqual(writes,[])
                    if case in ("lost","other"):
                        save.assert_not_called()
                    self.assertLessEqual(len([w for w in writes if w[0]=="delete"]),1)
                    self.assertLessEqual(len([w for w in writes if w[0]=="insert"]),1)
                    self.assertIn("勿重送",text)
                    continue
                self.assertEqual(verified,[[28,i["day"]] for i in review],text)
                self.assertEqual(cells[20],"休2")
                self.assertEqual(cells[26],"○" if case=="only27" else "休2")
                self.assertEqual(cells[27],"休2" if case=="only26" else "○")
                save.assert_called_once()
                self.assertIn(("fill",{i["day"]:i["target"] for i in review}),writes)
                self.assertEqual(len(writes),3 if case=="swap" else 2)

    def test_schedule_refresh(self):
        from qt_app import overtime_dialog as q
        from app_core import overtime_browser
        old = q.Person("甲","隊員",["○","休2","休2"]+[""]*28,[""]*31,"28")
        old.details = {1:[["輪休","08–20","8",""]],2:[["休息","08–10","2",""]]}
        old.warnings = ["保留", "歷史紀錄區與勤務系統整日假別不同：1、2 日（班表：上班、輪休）"]
        saved = dict(people=[q.snapshot(old,12,q.defaults(115))],queried="before",rule={},redDays=[3])
        fresh = q.Person("甲","隊員",["休2","○","○"]+[""]*28,[""]*31,"28")
        fresh.details = {1:[["休息","12–14","2",""]],2:[["輪休","08–20","8",""]]}
        fresh._excel_leave = {d:"○" if d==2 else "" for d in range(1,32)}
        task = dict(action="query",leader="甲",teamDays=[[28,"甲",1],[28,"甲",2]],month="115-12",
                    previous=saved,scheduleRefresh=True)
        calendar = [["115年12月份"],["","",""],["","","甲"]]+[
            [str(d),"","休" if d==2 else ""] for d in range(1,32)]
        with patch.object(q,"collect",return_value=[fresh]), patch.object(
                overtime_browser,"history_rows",return_value=calendar):
            from copy import deepcopy
            result = q.process(deepcopy(task),{"甲":("","")},None,lambda *_:b"x",lambda _:None,lambda:False)
            self.assertEqual(result["people"][0]["top"][:3],["休2","○","休2"])
            self.assertEqual(result["people"][0]["warnings"],["保留"])
            self.assertEqual(result["redDays"],[3])
            fresh.top[1]="連△"
            fresh.details[2]=[["連休(請休)","08–20","8",""]]
            mixed=dict(deepcopy(task),smartBoard=[["甲",1,"schedule"],["甲",2,"revision"]])
            result=q.process(mixed,{"甲":("","")},None,lambda *_:b"x",lambda _:None,lambda:False)
            self.assertEqual(result["people"][0]["top"][:2],["休2","連△"])
            fresh.top[1]="○"
            fresh.details[2]=[["輪休","08–20","8",""]]
            fresh.top[0] = ""
            with self.assertRaises(ValueError):
                q.process(task,{"甲":("","")},None,lambda *_:b"x",lambda _:None,lambda:False)
            fresh.top[0] = "休2"
            fresh.details[1].append(["停休","14–16","2",""])
            with self.assertRaises(ValueError):
                q.process(task,{"甲":("","")},None,lambda *_:b"x",lambda _:None,lambda:False)

    def test_selected_days_refresh_preserves_other_people_and_stops(self):
        from qt_app import overtime_dialog as q
        rule=q.defaults(115)
        old=q.Person("甲","隊員",["○休0停2","休2"]+[""]*29,[""]*31,"2")
        stop=["停休","08–10","2",""]
        old.details={1:[stop,["休息","08–08","0",""]],2:[["休息","08–10","2",""]]}
        second=q.Person("乙","隊員",[""]*31,[""]*31,"3")
        previous=dict(people=[q.snapshot(p,12,rule) for p in (old,second)],queried="before",rule=rule)
        current=q.Person("甲","隊員",["○停2","休4"]+[""]*29,[""]*31,"2")
        current.details={1:[stop]}
        task=dict(action="query",leader="甲",teamDays=[[2,"甲",1]],month="115-12",previous=previous)
        with patch.object(q,"collect",return_value=[current]) as fetch:
            result=q.process(task,{"甲":("","")},None,lambda *_:b"x",lambda _:None,lambda:False)
            self.assertEqual(fetch.call_args.args[-1],{"甲"})
            self.assertEqual(result["people"][0]["top"][:2],["○停2","休2"])
            self.assertEqual(result["people"][0]["details"][1],[stop])
            self.assertEqual(result["people"][1],previous["people"][1])
            current.details={1:[]}
            with self.assertRaises(ValueError):
                q.process(task,{"甲":("","")},None,lambda *_:b"x",lambda _:None,lambda:False)

    def test_midnight_edit_checks_calendar_without_resubmitting(self):
        from selenium.common.exceptions import TimeoutException
        driver = Mock()
        old = rt.RestPopupRow(rt.RestEntry(20,20,22,21,0),2,Mock())
        old.delete_button.find_elements.return_value = [Mock()]
        entry = rt.RestEntry(20,20,16,20,18)
        def fields(day,hour):
            return ["小時假","休息","20","20","22",day,hour,"2","","確定"]
        target = ["小時假","休息","20","20","16","20","18","2","","確定"]
        def once(test):
            if not test(driver):
                raise TimeoutException()
        for day,hour,valid in [("20","24",True),("21","00",True),("21","00時",True),
                               ("20","00",False),("21","24",False),("21","00:30",False)]:
            with self.subTest(day=day,hour=hour),patch.object(rt,"set_form_values") as fill, \
                    patch.object(rt,"js_click",return_value=True) as save, patch.object(rt,"WebDriverWait") as wait:
                wait.return_value.until.side_effect = once
                driver.execute_script.side_effect = [fields(day,hour),target]
                if valid:
                    team.edit_single_rest(driver,old,entry,lambda:None)
                    fill.assert_called_once_with(driver,entry)
                    save.assert_called_once_with(driver,"_btnUpdate")
                else:
                    with self.assertRaises(ValueError):
                        team.edit_single_rest(driver,old,entry,lambda:None)
                    fill.assert_not_called()
                    save.assert_not_called()

    def test_same_day_midnight_only_for_verified_original(self):
        from selenium.common.exceptions import TimeoutException
        def once(test):
            if not test(driver):
                raise TimeoutException()
        driver = Mock()
        midnight = ["小時假","休息","20","20","22","20","00","2","","確定"]
        target = ["小時假","休息","20","20","16","20","18","2","","確定"]
        old = rt.build_entry(20,22,0,31)
        new = rt.build_entry(20,16,18,31)
        for prior,hours,valid,wanted,original,after,allow in [
            (old,2,True,new,midnight,target,True),
            (old,2,False,new,midnight,target,False),
            (old,1,True,new,midnight,target,False),
            (rt.RestEntry(20,20,22,22,0),2,True,new,midnight,target,False),
            (old,2,True,new,midnight[:7]+["1","","確定"],target,False),
            (old,2,True,new,midnight[:8]+["事由","確定"],target,False),
            (new,2,True,old,target,midnight,False),
        ]:
            with self.subTest(prior=prior,hours=hours,valid=valid,original=original), \
                    patch.object(rt,"WebDriverWait") as wait,patch.object(rt,"set_form_values") as fill, \
                    patch.object(rt,"js_click",return_value=True) as save:
                row = rt.RestPopupRow(prior,hours,Mock(),valid)
                row.delete_button.find_elements.return_value = [Mock()]
                wait.return_value.until.side_effect = once
                driver.execute_script.side_effect = [original,after]
                consume = Mock()
                if allow:
                    team.edit_single_rest(driver,row,wanted,lambda:None,consume,month_days=31)
                    fill.assert_called_once_with(driver,new)
                    consume.assert_called_once_with()
                    save.assert_called_once_with(driver,"_btnUpdate")
                else:
                    with self.assertRaises(team.RestPreflightError):
                        team.edit_single_rest(driver,row,wanted,lambda:None,consume,month_days=31)
                    consume.assert_not_called()
                    save.assert_not_called()

    def test_inspection_is_offline_and_never_submits(self):
        from app_core import overtime_browser as browser
        row = rt.RestPopupRow(rt.RestEntry(20,20,22,21,0),2,Mock())
        button = Mock()
        row.delete_button.find_elements.return_value = [button]
        driver = Mock()
        with patch.object(rt,"set_form_values") as fill, patch.object(rt,"js_click") as save, \
                patch.object(browser,"table_rows",return_value=[["小時假","休息","20","22","00","2",""]]):
            driver.execute_script.return_value = False
            self.assertEqual(browser.inspect_rest_row(driver,[row],20)["code"],"networkBlocked")
            button.click.assert_not_called()
            driver.execute_script.side_effect = [True,["小時假","休息","20","20","22","20","24","2","","確定"]]
            self.assertEqual(browser.inspect_rest_row(driver,[row],20),
                             dict(day=20,code="midnight24",fields=[20,20,22,20,24,2]))
            button.click.assert_called_once()
            fill.assert_not_called()
            save.assert_not_called()

    @unittest.skipUnless(os.environ.get("SINPOSMART_FORM_TEST_CHROMEDRIVER"),"需本機 ChromeDriver")
    def test_disconnected_rest_inspection_in_chrome(self):
        from urllib.parse import quote
        from selenium import webdriver
        from selenium.webdriver.chrome.service import Service
        from app_core.overtime_browser import inspect_rest_row
        opts = webdriver.ChromeOptions()
        opts.add_argument("--headless=new")
        driver = webdriver.Chrome(service=Service(os.environ["SINPOSMART_FORM_TEST_CHROMEDRIVER"]),options=opts)
        self.addCleanup(driver.quit)
        fields = dict(_selOFFTYPE="小時假",_selLEAVETYPE="休息",_selTASKDATE="20",_selDATES="20",
                      _selTASKHOURS="22",_selDATEE="20",_selTASKHOURE="24",_txtSumHour="2",_txtNoqkMemo="")
        inputs = "".join(f'<input id="{key}" value="{val}">' for key,val in fields.items())
        html = """<meta charset="utf8"><script>window.edits=window.saves=0</script>
          <div id="form" hidden>""" + inputs + """<input type="button" id="_btnUpdate" value="確定" onclick="saves++"></div>
          <input type="button" id="_btnInsert" value="新增" onclick="saves++">
          <table><tr><td>小時假</td><td>休息</td><td>20</td><td>22</td><td>00</td><td>2</td><td></td>
          <td><input type="button" value="修改" onclick="if(!navigator.onLine){edits++;document.getElementById('form').hidden=false}">
          <input type="button" value="刪除" onclick="saves++"></td></tr></table>"""
        driver.get("data:text/html;charset=utf-8,"+quote(html))
        rows = rt.read_rest_popup(driver,115,12)
        self.assertEqual(inspect_rest_row(driver,rows,20),dict(day=20,code="midnight24",fields=[20,20,22,20,24,2]))
        self.assertEqual(driver.execute_script("return [edits,saves,navigator.onLine]"),[1,0,False])

    def test_inspect_task_does_not_refresh_person_or_workbook(self):
        from types import SimpleNamespace
        from qt_app import overtime_dialog as q
        p = q.Person("甲","隊員",["休2"]*31,[""]*31,"28")
        saved = SimpleNamespace(can_persist=True,invalid_file=False,accounts=[dict(name="甲",user_id="a",password="test")])
        roster = q.identity_map(saved.accounts,b"test")
        item = dict(q.snapshot(p,12,q.defaults(115)),personId=roster["甲"])
        task = dict(action="restInspect",month="115-12",days=[20,22],index=0,previous={"people":[item]},job="j",lease="l")
        replies = []
        def send(message):
            replies.append(message)
            return {"task":task} if message["action"]=="claim" else {}
        with patch("app_core.credential_repository.create_default_credential_repository") as repo, \
                patch.object(q,"staff_directory",return_value=roster),patch.object(q,"identity_seed",return_value=b"test"), \
                patch.object(q,"collect") as refresh, patch("app_core.overtime_browser.inspect_rest_forms") as inspect:
            repo.return_value.load.return_value = saved
            inspect.return_value = {"inspection":[dict(day=d,code="match") for d in task["days"]]}
            q.execute_one(send,{},None,None,lambda:False,channel="independent",directory=roster)
            self.assertEqual(replies[-1]["action"],"done")
            self.assertEqual(replies[-1]["result"],inspect.return_value)
            item["personId"] = "changed"
            q.execute_one(send,{},None,None,lambda:False,channel="independent",directory=roster)
            self.assertEqual(replies[-1]["code"],"identity")
            inspect.assert_called_once()
            refresh.assert_not_called()

    def test_first_day_preflight_does_not_submit_second_day(self):
        self.run_two_day_correction(timeout=True)

    def test_two_day_correction_accepts_original_midnight_and_verifies_both_days(self):
        self.run_two_day_correction(timeout=False)

    def run_two_day_correction(self, *, timeout):
        import sqlite3
        from contextlib import ExitStack
        from selenium.common.exceptions import TimeoutException
        pair = ("隊員",["休2"]*31,[""]*31)
        original = [rt.RestPopupRow(rt.build_entry(d,a,b,31),2,Mock()) for d,a,b in [(20,22,0),(22,8,10)]]
        for row in original:
            row.delete_button.find_elements.return_value = [Mock()]
        plan = (28,"甲","隊員",{20:"",22:""},
                {20:[rt.build_entry(20,16,18,31)],22:[rt.build_entry(22,20,22,31)]})
        review = [dict(day=d,role="隊員",top="休2",lower="",old=2,time=t,hours=h)
                  for d,t,h in [(20,"22–00",[16,17]),(22,"08–10",[20,21])]]
        with ExitStack() as stack:
            for name in ("open_duty_base_table","select_base_month","close_current_popup"):
                stack.enter_context(patch.object(rt,name))
            for name,value in [("source",([plan],[])),("page_rows",{"甲":pair}),("popup",original)]:
                stack.enter_context(patch.object(team,name,return_value=value))
            driver = stack.enter_context(patch.object(team,"background_driver")).return_value
            stack.enter_context(patch.object(team,"login"))
            stack.enter_context(patch.object(team,"sync_attendance"))
            db = sqlite3.connect(":memory:")
            stack.enter_context(patch.object(team.sqlite3,"connect",return_value=db))
            stack.enter_context(patch("app_core.overtime_browser.table_rows",return_value=[
                ["小時假","休息","20","22","00","2",""],["小時假","休息","22","08","10","2",""]]))
            wait = stack.enter_context(patch.object(rt,"WebDriverWait"))
            if timeout:
                wait.return_value.until.side_effect = TimeoutException()
            else:
                def once(test):
                    if not test(driver):
                        raise TimeoutException()
                wait.return_value.until.side_effect = once
            driver.execute_script.side_effect = [
                ["小時假","休息",d,d,a,d,b,"2","","確定"] for d,a,b in [
                    ("20","22","00"),("20","16","18"),("22","08","10"),("22","20","22")]]
            final = [rt.RestPopupRow(plan[4][day][0],2,Mock()) for day in (20,22)]
            team.popup.side_effect = [original,original,final]
            stack.enter_context(patch.object(rt,"wait_for_rest_popup",side_effect=[[final[0],original[1]],final]))
            fill = stack.enter_context(patch.object(rt,"set_form_values"))
            save = stack.enter_context(patch.object(rt,"js_click",return_value=True))
            verified = []
            _,text = team.run_team(("test","test"),None,115,12,"rest",{(28,"甲"):review},
                                   lambda *_:None,lambda:None,Path("isolated.db"),verified=verified)
            if not timeout:
                self.assertEqual(verified,[[28,20],[28,22]],text)
                self.assertEqual([call.args[1] for call in fill.call_args_list],[r.entry for r in final])
                self.assertEqual([call.args[1] for call in save.call_args_list],["_btnUpdate"]*2)
                return
            self.assertFalse(verified)
            fill.assert_not_called()
            self.assertIn("20 日",text)
            self.assertIn("未送出",text)
            self.assertIn("22 日尚未執行",text)
            original[1].delete_button.find_elements.assert_not_called()
            save.assert_not_called()

    def test_direct_edit_checks_original_and_uses_update(self):
        driver=Mock()
        old=rt.RestPopupRow(team.provisional(116,"幹部",1),4,Mock())
        old.delete_button.find_elements.return_value=[Mock()]
        new=rt.RestEntry(1,1,12,1,16)
        driver.execute_script.side_effect=[["小時假","休息","01","01",a,"01",b,"4","","確定"]
                                           for a,b in [("08","12"),("12","16")]]
        with patch.object(rt,"set_form_values"), patch.object(rt,"js_click",return_value=True) as save:
            team.edit_single_rest(driver,old,new,lambda:None)
        save.assert_called_once_with(driver,"_btnUpdate")
        old.delete_button.click.assert_not_called()

    def test_combined_accepts_both_sources_only_when_unchanged(self):
        first=team.provisional(115,"A班",1)
        entries=(rt.RestEntry(1,1,12,1,14),)
        plan=(1,"甲","A班",{1:""},{1:entries})
        pair=("隊員",["休2"],[""])
        rows=[rt.RestPopupRow(first,2,Mock())]
        for saved,action in [({},"manual"),({1:first},"replace")]:
            changes,_=team.compare(plan,pair,rows,saved,"rest")
            self.assertEqual([c.action for c in changes],[action])
            self.assertTrue(team.matches_review(changes[0],dict(top="休2",lower="",hours=[12,13],old=2)))
            self.assertFalse(team.matches_review(changes[0],dict(top="休2",lower="",hours=[13,14],old=2)))
            self.assertFalse(team.compare(plan,pair,rows,saved,"rest",[1])[0])

    def test_evening_review(self):
        old=rt.build_entry(14,18,20,31)
        target=rt.build_entry(14,16,18,31)
        plan=(25,"甲","A班",{14:""},{14:(target,)})
        pair=("隊員",[""]*13+["休2"],[""]*14)
        rows=[rt.RestPopupRow(old,2,Mock())]
        changes,_=team.compare(plan,pair,rows,{},"rest")
        self.assertEqual(len(changes),1)
        item=dict(top="休2",lower="",old=2,time="18–20",hours=[16,17])
        self.assertTrue(team.matches_review(changes[0],item))
        self.assertFalse(team.matches_review(changes[0],dict(item,time="08–10")))
        self.assertFalse(team.compare(plan,pair,rows,{},"rest",[14])[0])

    def test_shortening_review(self):
        for start in (4,8):
            old=rt.build_entry(9,start,start+4,31)
            target=rt.build_entry(9,6,8,31)
            plan=(8,"甲","A班",{9:""},{9:(target,)})
            pair=("隊員",[""]*8+["休4"],[""]*9)
            rows=[rt.RestPopupRow(old,4,Mock())]
            changes,_=team.compare(plan,pair,rows,{},"rest")
            self.assertEqual(len(changes),1)
            item=dict(top="休4",lower="",old=4,time=f"{start:02}–{start+4:02}",hours=[30,31],
                      floor=24,total=26,workdays=11)
            self.assertTrue(team.matches_review(changes[0],item))
            self.assertFalse(team.matches_review(changes[0],dict(item,time="12–16")))
            self.assertFalse(team.compare(plan,pair,rows,{},"rest",[9])[0])
            self.assertFalse(team.compare(plan,pair,rows,{},"manual")[0])
            self.assertTrue(team.month_safe([item],("隊員",[],[],11,26)))
            self.assertFalse(team.month_safe([item,item],("隊員",[],[],11,26)))
            self.assertFalse(team.month_safe([item],("隊員",[],[],12,26)))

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
            sync = stub("sync_attendance")
            stub("background_driver", driver)
            stub("popup", [])
            page = stub("page_rows", {"甲":pair})
            write = stub("save_person")
            for name in ("open_duty_base_table", "select_base_month", "close_current_popup"):
                stack.enter_context(patch.object(rt, name))

            def run(approved):
                return team.run_team(("demo","mock"), None, 115, 11, False, approved,
                                     lambda *_:None, lambda:None, Path(temp)/"test.db")
            from app_core.overtime_browser import BaseReadError
            sync.side_effect = BaseReadError("sync")
            with self.assertRaises(BaseReadError):
                run(None)
            page.assert_not_called()
            write.assert_not_called()
            sync.reset_mock(side_effect=True)
            preview, text = run(None)
            sync.assert_called_once()
            self.assertEqual(sync.call_args.args[:3], (driver,115,11))
            self.assertIn("共 2 人日", text)
            write.assert_not_called()
            page.return_value = {"甲":("隊員", ["", "休0"], ["", ""])}
            self.assertIn("跳過", run(preview)[1])
            self.assertEqual(sync.call_count,2)
            write.assert_not_called()
            page.return_value = {"甲":pair}
            write.side_effect = TimeoutError
            self.assertIn("勿重送", run(preview)[1])
            write.assert_called_once()

    def test_schedule_worker_requires_identity_and_confirmed_book(self):
        import hashlib
        from qt_app import overtime_dialog as q
        item = dict(no=28,name="甲",day=26,role="隊員",personId="a"*32)
        task = dict(action="confirm",mode="schedule",leader="乙",month="115-12",job="j",lease="a",
                    nasBook=True,digest=hashlib.sha256(b"book").hexdigest(),review=[item])
        for case in ("match","wrong","changed","preview"):
            sent = []
            def send(data):
                sent.append(data)
                return {"task":dict(task,action="preview" if case=="preview" else "confirm")}
            directory = {"甲":("b" if case=="wrong" else "a")*32}
            with patch.object(q,"receive_book",return_value=b"other" if case=="changed" else b"book"), \
                    patch.object(team,"run_team",return_value=({},"已回查")) as run:
                q.execute_one(send,{"乙":("","")},None,None,lambda:False,"independent",directory)
                self.assertTrue(sent[0]["scheduleReview"])
                self.assertEqual(sent[-1]["action"],"team_result")
                if case=="match":
                    run.assert_called_once()
                    self.assertEqual(run.call_args.args[4:6],("schedule",{(28,"甲"):[item]}))
                else:
                    run.assert_not_called()

    def test_verified_correction_receipt(self):
        from qt_app import overtime_dialog as q
        import hashlib
        task=dict(action="confirm",mode="rest",leader="乙",month="115-12",job="j",lease="a",
                  nasBook=True,digest=hashlib.sha256(b"book").hexdigest(),review=[dict(no=2,name="甲",day=d) for d in (1,2)])
        replies=[]
        def partial(*args,**kw):
            kw["verified"].append([2,1])
            raise TimeoutError
        with patch.object(q,"receive_book",return_value=b"book"),patch.object(team,"run_team",side_effect=partial):
            q.run_web_team(replies.append,task,{"乙":("x","y")},lambda:False)
        self.assertEqual(replies[-1]["verified"],[[2,1]])
        self.assertEqual(replies[-1]["outcome"],"partial")

    def test_preview_outcome_readonly_and_failure(self):
        from qt_app import overtime_dialog as q
        task=dict(action="preview",mode="initial",leader="甲",month="116-01",job="p",lease="a")
        sent=[]
        with patch.object(team,"run_team",side_effect=ValueError):
            q.run_web_team(sent.append,task,{"甲":None},lambda:False,lambda *args:Path("book"))
            self.assertEqual(sent[-1]["outcome"],"failed")
        q.run_web_team(sent.append,task,{"甲":None},lambda:False,lambda *args:None)
        self.assertEqual(sent[-1]["outcome"],"failed")
        for count in (0,1):
            def compare(*args,**kw):
                kw["readback"]["checkedPeople"]=count
                return {},"相同文字不能作為成功依據"
            with patch.object(team,"run_team",side_effect=compare):
                q.run_web_team(sent.append,task,{"甲":None},lambda:False,lambda *args:Path("book"))
                self.assertEqual(sent[-1]["outcome"],"unchanged" if count else "failed")
        for mode,func in (("sheet","sheet_preview"),("dutyView","duty_view")):
            for valid in (False,True):
                def read(*args):
                    if valid:
                        args[-1]["reference" if mode=="sheet" else "firstRows"]=[[1,"甲",[""]*31]]
                    return "核對說明"
                def send(message):
                    sent.append(message)
                    return dict(task=dict(task,mode=mode))
                with patch.object(q,func,side_effect=read):
                    q.execute_one(send,{"甲":None},None,None,lambda:False,channel="independent")
                    self.assertEqual(sent[-1]["outcome"],"read" if valid else "failed")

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

    def test_excel_initial(self):
        from io import BytesIO
        from openpyxl import Workbook
        book = Workbook()
        sheet = book.active
        sheet.title = "輪休基準表"
        sheet["D2"],sheet["E2"],sheet["G2"] = 115,12,31
        sheet["C3"] = "115年12月份輪休基準表"
        sheet["E4"],sheet["E5"] = 28,"甲"
        for d in range(1,32):
            sheet.cell(5+d,3).value = d
        sheet["E32"] = "休"
        for col,values in enumerate((("番號",28,7),("姓名","甲","乙"),("班表欄位","隊員","實習生")),37):
            for row,value in enumerate(values,5):
                sheet.cell(row,col).value = value
        def content():
            buf = BytesIO()
            book.save(buf)
            return buf.getvalue()
        def load():
            return team.source(content(),115,12,False)
        with patch.object(rt,"download_monthly_base_csv",side_effect=AssertionError):
            plans,skipped = load()
            self.assertEqual((len(plans),len(skipped)),(1,1))
            self.assertEqual((plans[0][3][26],plans[0][3][27]),("","○"))
            self.assertNotIn(27,plans[0][4])
            self.assertEqual(team.cleanup_members(content(),115,12)[28,"甲"][27],"○")
            plan = (28,"甲","隊員",{27:"○"},{27:[rt.build_entry(27,10,12,31)]})
            pair = ("隊員",["休2"]*31,[""]*31)
            row = rt.RestPopupRow(rt.build_entry(27,8,10,31),2,Mock())
            self.assertEqual(team.compare(plan,pair,[row],{},"rest")[0],())
            for cell,value in (("E32","未知"),("E32","=A1"),("F5","甲"),("E4",29),("C6",2),("C3","115年11月份")):
                original = sheet[cell].value
                sheet[cell] = value
                self.assertFalse(load()[0],cell)
                sheet[cell] = original

    def test_only_web_review_can_authorize_once(self):
        from qt_app.overtime_dialog import execute_one
        task = dict(action="preview", leader="甲", job="test", lease="a", month="115-12", mode="initial")
        plan={(1,"甲"):(team.Change(1,"insert","○",(),(),"",""),)}
        sent = []
        def send(payload):
            sent.append(payload)
            return {"task":task}
        def run():
            execute_one(send, {"甲":("demo","example")}, None, None, lambda:False)
        with patch("qt_app.overtime_dialog.fixed_workbook",return_value=Path("demo")), \
                patch.object(team,"run_team",return_value=(plan,"差異")) as job:
            run()
            self.assertTrue(sent[-1]["ready"])
            self.assertEqual(sent[-1]["auditCells"],[[1,"甲",1,"","","1日 ○"]])
            self.assertEqual(sent[-1]["auditTargets"],[[1,"甲",1,"○",[]]])
            self.assertIsNone(job.call_args.args[5])
            task.update(action="confirm",lease="b")
            run()
            self.assertEqual(job.call_args.args[5], plan)
            run()
            self.assertEqual(job.call_count,2)
            self.assertFalse(sent[-1]["ready"])
            task["job"]="another"
            run()
            self.assertEqual(job.call_count,2)
            self.assertNotIn("example",str(sent))
