"""按首发图册在桌面和窄屏 Chromium 操作产品。真实控制面；故障和节点回执由隔离夹具控制。"""
import argparse
import contextlib
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
from playwright.sync_api import sync_playwright, expect

ATLAS = Path(__file__).resolve().parents[1] / "design" / "atlas.html"
OWNER = "owner@example.invalid"


class Fixture:
    def __init__(self,root,binary,port,three):
        self.root=root
        self.base=f"http://127.0.0.1:{port}"
        self.proc=subprocess.Popen([binary,"-test.run","^TestLoopbackFixture$","-test.timeout=0"],
            env={**os.environ,"RELAYGRANT_TEST_DIR":str(root),"RELAYGRANT_TEST_PORT":str(port),
                 "RELAYGRANT_LAB_THREE":"1" if three else "0"},stdout=subprocess.DEVNULL)
        for _ in range(125):
            if (root/"fixture.json").exists():break
            time.sleep(.04)
        try:
            self.nodes=json.loads((root/"fixture.json").read_text(encoding="utf-8"))["Nodes"]
        except BaseException:
            self.proc.terminate()
            self.proc.wait(5)
            raise
        self.blocked=set()
        self.failed=set()
        self.stop=threading.Event()
        self.errors=[]
        self.thread=threading.Thread(target=self.pump,daemon=True)
        self.thread.start()
        self.offset=0

    def advance(self,seconds=65):
        self.offset+=seconds
        (self.root/"offset").write_text(str(self.offset))

    def sync(self,ep,body=None):
        req=urllib.request.Request(self.base+"/node/v2/sync",data=None if body is None else json.dumps(body).encode(),
                                   headers={"X-Relaygrant-Term":"open-v1/"+ep.get("Role",""),"Authorization":"Bearer "+ep["Token"],"Content-Type":"application/json"})
        with urllib.request.urlopen(req,timeout=4) as res:return json.load(res)

    def pump(self):
        while not self.stop.wait(.12):
            for ep in self.nodes:
                id=ep["ID"]
                if id in self.blocked:continue
                try:
                    snap=self.sync(ep)
                    reports=[]
                    for d in snap["Decisions"]:
                        a=d.get("Artifact")
                        reports.append({**{k:d[k] for k in ("NodeID","ID","Rev","Version","RetiredVersion","EdgeRev")},
                            "Failed":id in self.failed,"Sequence":snap["Sequence"],"DisabledSaved":True,
                            "OldExited":True,"PortReleased":True,"NewReady":d["State"]=="active","Online":0,
                            "Digest":a["Digest"] if a else ""})
                    self.sync(ep,reports)
                except OSError as exc:
                    self.errors.append(type(exc).__name__)

    def close(self):
        self.stop.set()
        self.thread.join(7)
        self.proc.terminate()
        self.proc.wait(7)
        assert not self.errors,self.errors


def button(page,name):
    return page.get_by_role("button",name=name,exact=True).filter(visible=True).last


def click(page,name):
    button(page,name).click()


def login(page,fixture,email=OWNER,at_code=None):
    page.locator("#email").fill(email)
    page.locator("#auth button").first.click()
    path=fixture.root/(hashlib.sha256(email.encode()).hexdigest()+".mail")
    page.locator("#code").wait_for()
    if at_code:at_code()
    page.locator("#code").fill(path.read_text())
    page.locator("#auth button").first.click()


def run(pw,binary,folder,width,three):
    with tempfile.TemporaryDirectory() as temp,contextlib.ExitStack() as stack:
        fixture=Fixture(Path(temp),binary,25510 if three else 25410,three)
        stack.callback(fixture.close)
        browser=pw.chromium.launch(channel="chrome",args=["--disable-background-networking","--disable-renderer-backgrounding","--disable-background-timer-throttling"])
        stack.callback(browser.close)
        context=browser.new_context(viewport={"width":width,"height":880})
        page=context.new_page()
        page.set_default_timeout(8500)
        ref=context.new_page()
        ref.goto(ATLAS.as_uri())
        page.bring_to_front()
        errors=[]
        page.on("pageerror",lambda e:errors.append(str(e)))
        shots=folder/str(width);shots.mkdir(parents=True,exist_ok=True)
        def capture(id,screen=page):
            a=ref.locator('article[id="'+id+'"] .product')
            assert a.count()==1,id
            assert screen.evaluate("document.documentElement.scrollWidth<=innerWidth+1"),id
            screen.screenshot(path=shots/(id+".png"),full_page=True)
        def refresh():
            page.reload()
            expect(button(page,"工作台")).to_be_visible()
        def open_grant(gid):
            click(page,"订阅")
            try:
                page.locator('button[data-action="open/'+gid+'"]').click()
            except Exception:
                print("订阅列表跳转诊断",page.locator("h1").all_text_contents(),page.locator(".tab.on").all_text_contents(),errors,flush=True)
                raise
        def grant(gid):
            return next(g for g in page.request.get(fixture.base+"/api/list").json()["Grants"] if g["ID"]==gid)
        def wait_state(gid,field):
            for _ in range(125):
                if grant(gid)[field]:return
                page.wait_for_timeout(80)
            raise AssertionError((gid,field))
        page.goto(fixture.base)
        capture("login")
        page.locator("#email").fill("broken")
        page.locator("#auth button").first.click()
        expect(page.get_by_text("邮箱地址格式不正确，请检查后重新填写。")).to_be_visible()
        capture("bad-email")
        page.route("**/api/code",lambda route:route.fulfill(status=503,json={"Error":"验证邮件暂未发出，请重试。"}),times=1)
        page.locator("#email").fill(OWNER);page.locator("#auth button").first.click()
        expect(page.get_by_text("验证邮件暂未发出，请重试。")).to_be_visible();capture("mail-error")
        page.locator("#email").fill(OWNER);page.locator("#auth button").first.click()
        expect(page.locator("#code")).to_be_visible();capture("code")
        correct=(fixture.root/(hashlib.sha256(OWNER.encode()).hexdigest()+".mail")).read_text()
        page.locator("#code").fill("000001" if correct!="000001" else "000002")
        page.locator("#auth button").first.click()
        expect(page.get_by_text("验证码无效或已过期。")).to_be_visible();capture("bad-code")
        fixture.advance();click(page,"重新发送");capture("resent")
        page.locator("#code").fill((fixture.root/(hashlib.sha256(OWNER.encode()).hexdigest()+".mail")).read_text())
        page.locator("#auth button").first.click()
        expect(button(page,"生成独立分享")).to_be_visible()
        capture("home")
        click(page,"订阅");expect(page.get_by_text("还没有订阅。")).to_be_visible();capture("empty")
        page.route("**/api/list",lambda route:route.fulfill(status=503,json={"Error":"测试中的短暂失联"}),times=1)
        page.reload();expect(button(page,"重试")).to_be_visible();capture("load-error");click(page,"重试")
        expect(button(page,"生成独立分享")).to_be_visible()
        for verified in (False,True):
            for mask in range(1<<len(fixture.nodes)):
                click(page,"生成独立分享")
                for i,n in enumerate(fixture.nodes):
                    if mask & (1<<i):page.get_by_label(n["Name"],exact=False).check()
                if verified:page.get_by_role("radio",name=re.compile("验证账号后领取")).check()
                suffix=f"{len(fixture.nodes)}-{mask}-"+("v" if verified else "d")
                capture("choose"+suffix)
                date=page.locator("#scope-end").input_value()
                page.get_by_role("radio",name=re.compile("长期有效")).check()
                expect(page.locator("#scope-end")).to_have_count(0)
                capture("long-choose"+suffix)
                if mask:
                    click(page,"核对分享")
                    expect(page.get_by_text("长期有效",exact=True)).to_be_visible()
                    capture("long-review"+suffix)
                    click(page,"返回选择")
                page.get_by_role("radio",name=re.compile("指定截止日期")).check()
                expect(page.locator("#scope-end")).to_have_value(date)
                if mask:
                    click(page,"核对分享")
                    capture("review"+suffix)
                    click(page,"返回选择")
                    assert page.locator('input[name=node]:checked').count()==mask.bit_count()
                else:expect(button(page,"核对分享")).to_be_disabled()
                click(page,"取消")
        click(page,"生成独立分享")
        expect(button(page,"核对分享")).to_be_disabled()
        page.get_by_label("大阪",exact=False).check()
        capture("choose3-1-d" if three else "choose2-1-d")
        click(page,"核对分享");capture("review3-1-d" if three else "review2-1-d")
        click(page,"返回选择")
        page.get_by_role("radio",name=re.compile("长期有效")).check()
        click(page,"核对分享")
        inflight=[]
        page.route("**/api/change",lambda route:inflight.append(route),times=1)
        click(page,"确认生成")
        expect(button(page,"正在生成分享…")).to_be_disabled()
        capture("sending3-1-d" if three else "sending2-1-d")
        assert len(inflight)==1
        inflight.pop().continue_()
        gid="RG-0001";wait_state(gid,"Ready")
        # 直接由 UI 打开交付页，覆盖自动进入和手动进入两种时序。
        if not page.get_by_role("button",name="复制交付信息",exact=True).is_visible():
            open_grant(gid);click(page,"查看交付信息")
        expect(button(page,"复制交付信息")).to_be_visible()
        capture("ready3-1-d" if three else "ready2-1-d")
        context.grant_permissions(["clipboard-read","clipboard-write"],origin=fixture.base)
        click(page,"复制交付信息")
        expect(page.locator(".inlinefeedback")).to_contain_text("交付信息已复制")
        assert gid in page.evaluate("navigator.clipboard.readText()") and "长期有效" in page.evaluate("navigator.clipboard.readText()")
        capture("copy3-1-d" if three else "copy2-1-d")
        page.evaluate("Object.defineProperty(navigator,'clipboard',{configurable:true,value:{writeText:async()=>{throw new Error('fixture')}}})")
        click(page,"复制交付信息")
        expect(page.get_by_role("textbox",name="手动复制内容")).to_be_visible()
        capture("manual3-1-d" if three else "manual2-1-d")
        pack=page.get_by_role("textbox",name="手动复制内容").input_value()
        guide=re.search(r"使用说明 (\S+)",pack).group(1)
        pub=context.new_page();pub.goto(guide)
        click(pub,"已经导入 · 连接不上")
        expect(pub.get_by_role("heading",name="暂时没有可切换的线路")).to_be_visible()
        click(pub,"返回使用说明");click(pub,"新手机 · 需要重新导入");click(pub,"凭编号联系管理者")
        expect(pub.get_by_text(gid,exact=True)).to_be_visible();capture("report",pub);pub.close();page.bring_to_front()
        old_address=page.request.get(fixture.base+"/api/delivery?id="+gid).json()["Primary"]
        open_grant(gid);capture("grant");click(page,"查看与调整线路");capture("expand")
        page.get_by_label("洛杉矶",exact=False).check()
        fixture.blocked.add("los-angeles")
        click(page,"预览影响");capture("expand-confirm");click(page,"确认执行")
        expect(page.get_by_text(re.compile("线路调整待确认"))).to_be_visible();capture("expand-wait")
        fixture.blocked.clear();wait_state(gid,"Complete");open_grant(gid)
        assert len(grant(gid)["Scope"])==2
        expect(page.get_by_text("线路调整已完成",exact=True)).to_be_visible();capture("expand-issue")
        click(page,"查看交付信息")
        expect(page.locator("#auth")).to_be_visible()
        fixture.advance();login(page,fixture)
        expect(button(page,"复制交付信息")).to_be_visible()
        open_grant(gid);capture("two-health")
        retired=context.new_page()
        response=retired.goto(fixture.base+re.search(r'(/d/[\w-]+)$',old_address).group(1))
        assert response.status==410
        expect(retired.get_by_role("heading",name="订阅地址已失效")).to_be_visible();capture("old-link",retired)
        retired.close();page.bring_to_front()
        fixture.blocked.add("osaka")
        click(page,"查看与调整线路");capture("remove")
        page.get_by_label("大阪",exact=False).uncheck();click(page,"预览影响");click(page,"确认执行")
        expect(page.get_by_text("无",exact=True)).to_have_count(0)
        assert not grant(gid)["Complete"]
        capture("remove-wait")
        click(page,"节点");page.locator('button.task[data-action="maint/osaka"]').click()
        expect(page.get_by_text(re.compile("尚欠执行确认 · 1 份"))).to_be_visible();capture("maint")
        with contextlib.closing(sqlite3.connect(json.loads((fixture.root/"fixture.json").read_text(encoding="utf-8"))["Database"])) as activity, activity:
            activity.execute("UPDATE node_activity SET seen=? WHERE node='osaka'",(int(time.time())-60,))
        page.reload();click(page,"节点");page.locator('button.task[data-action="maint/osaka"]').click()
        expect(page.get_by_text(re.compile("管理通信中断"))).to_be_visible();capture("offline")
        open_grant(gid)
        click(page,"查看与调整线路")
        expect(page.get_by_label("大阪",exact=False)).to_be_disabled()
        click(page,"取消");fixture.failed.add("osaka");fixture.blocked.remove("osaka")
        for _ in range(75):
            if any(n["Execution"]=="执行失败" for n in grant(gid)["Nodes"]):break
            page.wait_for_timeout(80)
        open_grant(gid);expect(page.get_by_text(re.compile("线路调整执行失败"))).to_be_visible();capture("remove-fail")
        fixture.failed.clear();wait_state(gid,"Complete");open_grant(gid);capture("removed")
        open_grant(gid);click(page,"处理泄露");capture("incident")
        click(page,"只作废一个下载地址 阻止该地址再次下载。已有文件仍可用 选择地址 ›")
        page.locator('[data-action="edge/primary"]').click();capture("address");fixture.blocked.add("osaka")
        click(page,"确认执行");expect(page.get_by_text(re.compile("地址作废待确认"))).to_be_visible();capture("address-wait")
        fixture.blocked.clear();wait_state(gid,"Complete");open_grant(gid)
        expect(page.get_by_text("地址作废已完成",exact=True)).to_be_visible();capture("address-done");click(page,"处理泄露")
        page.locator('[data-action="new-rotate"]').click();capture("rotate")
        page.get_by_label("洛杉矶",exact=False).check();click(page,"预览影响");capture("rot-confirm")
        fixture.blocked.add("los-angeles");click(page,"确认执行")
        expect(page.get_by_text(re.compile("凭据轮换待确认"))).to_be_visible();capture("rot-wait")
        fixture.blocked.clear();wait_state(gid,"Complete");open_grant(gid)
        expect(page.get_by_text("凭据轮换已完成",exact=True)).to_be_visible();capture("rot-done")
        click(page,"使用记录");capture("activity")
        click(page,"节点");capture("pool-three" if three else "pool")
        page.locator('button.task[data-action="maint/los-angeles"]').click();capture("maint-la")
        click(page,"工作台");click(page,"生成独立分享")
        page.get_by_label("大阪",exact=False).check()
        if three:
            page.get_by_label("洛杉矶",exact=False).check()
            page.get_by_label("新加坡",exact=False).check()
        page.get_by_role("radio",name=re.compile("验证账号后领取")).check()
        page.get_by_role("radio",name=re.compile("长期有效")).check()
        click(page,"核对分享");click(page,"确认生成");wait_state("RG-0002","Ready")
        open_grant("RG-0002")
        if three:
            assert len(grant("RG-0002")["Scope"])==3;capture("three-detail")
        click(page,"查看交付信息")
        page.evaluate("Object.defineProperty(navigator,'clipboard',{configurable:true,value:{writeText:async()=>{throw new Error('fixture')}}})")
        click(page,"复制领取邀请")
        inv=page.get_by_role("textbox",name="手动复制内容").input_value().splitlines()[-1]
        reader=browser.new_context(viewport={"width":390,"height":844});rec=reader.new_page()
        rec.goto(inv);capture("claim",rec);click(rec,"验证账号并领取")
        login(rec,fixture,"reader@example.invalid",lambda:capture("claim-otp-7" if three else "claim-otp-1",rec))
        expect(rec.get_by_role("heading",name=re.compile("已领取"))).to_be_visible()
        expect(rec.get_by_text("长期有效",exact=True)).to_be_visible()
        other=browser.new_context();second=other.new_page();second.goto(inv)
        expect(second.get_by_role("heading",name="此邀请已被领取")).to_be_visible();capture("invite-taken",second)
        other.close()
        capture("claim-done-1",rec);click(rec,"如何继续使用？");capture("help",rec)
        click(rec,"已导入配置");capture("installed" if three else "single-down",rec);click(rec,"换机取回");capture("handset",rec)
        click(rec,"查看导入方法");expect(rec.get_by_role("heading",name="在客户端添加远程订阅")).to_be_visible()
        capture("import-7" if three else "import-1",rec);click(rec,"返回订阅");click(rec,"如何继续使用？");click(rec,"在新手机取回")
        click(rec,"查看备用地址");expect(button(rec,"复制备用地址")).to_be_visible();capture("backup",rec)
        rec.goto(fixture.base+"/?recover=RG-0002");expect(rec.get_by_text("可用线路",exact=True)).to_be_visible();expect(rec.get_by_text("长期有效",exact=True)).to_be_visible()
        page.bring_to_front()
        open_grant(gid);click(page,"查看与调整线路");page.get_by_label("洛杉矶",exact=False).uncheck()
        click(page,"预览影响");expect(button(page,"确认永久停用")).to_be_visible();capture("last")
        click(page,"取消");assert grant(gid)["State"]=="active"
        open_grant(gid);click(page,"处理泄露");page.locator('[data-action="new-stop"]').click()
        capture("stop");fixture.blocked.add("los-angeles");click(page,"确认永久停用")
        expect(page.get_by_text(re.compile("整份停用待确认"))).to_be_visible();capture("stop-wait")
        fixture.blocked.clear();wait_state(gid,"Contained");open_grant(gid);capture("stop-done")
        click(page,"管理账号");click(page,"个人订阅");capture("personal");click(page,"生成个人订阅")
        page.get_by_label("大阪",exact=False).check();click(page,"核对分享");click(page,"确认生成")
        wait_state("RG-0003","Ready");open_grant("RG-0003");click(page,"复制个人订阅地址")
        expect(page.locator('dialog[open]')).to_be_visible();capture("personal-warn")
        click(page,"生成独立分享");expect(page.locator("#scope-form")).to_be_visible()
        click(page,"取消");open_grant("RG-0003");click(page,"延长期限");capture("renew");click(page,"取消")
        click(page,"管理账号");click(page,"历史共享入口");capture("legacy");click(page,"返回订阅")
        click(page,"管理账号");click(page,"退出登录");expect(button(page,"返回登录")).to_be_visible()
        fixture.blocked.add("osaka");fixture.advance(8*86400)
        rec.goto(fixture.base+"/?recover=RG-0002");expect(rec.locator("#email")).to_be_visible();capture("restore-mail",rec)
        login(rec,fixture,"reader@example.invalid")
        expect(button(rec,"取得新备用地址")).to_be_visible();capture("backup-exp",rec)
        click(rec,"取得新备用地址");click(rec,"签发新备用地址")
        expect(button(rec,"查看备用入口")).to_be_visible(timeout=12000)
        click(rec,"查看备用入口");expect(button(rec,"复制备用地址")).to_be_visible();capture("restored",rec)
        rec.goto(fixture.base+"/?recover=RG-0001")
        expect(rec.get_by_role("heading",name="无权取回当前配置")).to_be_visible();capture("no-access",rec)
        reader.close()
        assert not errors,errors
        print(f"真实浏览器 {width}px、{len(fixture.nodes)} 个节点，直接/验证交付、增撤线路、处置、双角色取回、窄屏与退出通过",flush=True)


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("binary")
    parser.add_argument("folder",type=Path)
    args=parser.parse_args()
    with sync_playwright() as pw:
        run(pw,args.binary,args.folder,1360,False)
        run(pw,args.binary,args.folder,390,True)
    atlas_ids=set(re.findall(r'<article id="([^"]+)" data-ch="[^"]+" class="draw"',ATLAS.read_text(encoding="utf-8")))
    rendered={screen.stem for screen in args.folder.glob("*/*.png")}
    assert atlas_ids and atlas_ids<=rendered,sorted(atlas_ids-rendered)
    print(f"图册 {len(atlas_ids)} 张主稿均有对应运行时画面",flush=True)
