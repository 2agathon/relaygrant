"""供 v1.0.0 的测试二进制与冻结图册使用。当前版本的浏览器入口为 scoped_browser.py。"""
import argparse
import hashlib
import http.cookiejar
import json
import os
from pathlib import Path
import secrets
import sys
import threading
import http.server
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"node"))
sys.dont_write_bytecode=True
import agent
import subprocess
import tempfile
import time
import urllib.error
import urllib.request

from playwright.sync_api import sync_playwright, expect

BASE="http://127.0.0.1:21510"
OWNER="owner@example.invalid"
READER="holder@example.invalid"
ATLAS=Path(__file__).resolve().parents[1]/"archive"/"v1"/"design"/"atlas.html"


class Walk:
    def __init__(self, pw, binary, artifacts, width):
        global BASE
        base_port=22510 if width<680 else 21510
        BASE=f"http://127.0.0.1:{base_port}"
        self.temp=tempfile.TemporaryDirectory()
        self.root=Path(self.temp.name)
        self.server=subprocess.Popen([str(binary),"-test.run","^TestLoopbackFixture$","-test.timeout=0"],
               env={**os.environ,"RELAYGRANT_TEST_DIR":str(self.root),"RELAYGRANT_TEST_PORT":str(base_port)},stdout=subprocess.DEVNULL)
        self.browser=pw.chromium.launch(channel="chrome",args=["--disable-background-networking"])
        self.context=self.browser.new_context(viewport={"width":width,"height":850})
        self.page=self.context.new_page()
        self.page.set_default_timeout(4500)
        self.ref=self.context.new_page();self.ref.goto(ATLAS.as_uri());self.page.bring_to_front()
        self.artifacts=artifacts/str(width);self.artifacts.mkdir(parents=True,exist_ok=True)
        self.records={}
        self.edgecfg={"directory":str(self.root/"edge"),"manager":BASE}
        agent.init(self.edgecfg)
        self.edge=http.server.ThreadingHTTPServer(("127.0.0.1",base_port+2),agent.edge_handler(self.edgecfg))
        threading.Thread(target=self.edge.serve_forever,daemon=True).start()
        self.cfg=json.loads((self.root/"fixture.json").read_text())
        self.offset=0
        self.mobile=width<680
        self.cd=self.context.new_cdp_session(self.page)
        self.errors=[]
        self.page.on("pageerror",lambda error:self.errors.append(str(error)))

    def close(self):
        self.edge.shutdown();self.edge.server_close();self.browser.close();self.server.kill();self.server.wait(5);self.temp.cleanup()

    def capture(self, number, text, action):
        self.page.get_by_text(text,exact=False).and_(self.page.locator(":visible")).first.wait_for(state="visible")
        ref=self.ref.locator("#sheet-"+number)
        screen=ref.locator(".screen").first
        screen.wait_for()
        # 对照产品视口内的可见结构；图册导航、注释和示例账号不属于应用。
        if number=="01" and not self.mobile:
            for side in (screen,self.page):
                columns=side.locator(".authlayout").evaluate(
                    "e=>Array.from(e.children,c=>c.getBoundingClientRect().width/e.getBoundingClientRect().width)")
                assert abs(columns[0]-.425)<.01,columns
            for selector in (".authbar",".authleft",".authform"):
                for prop in ("backgroundImage","paddingTop"):
                    expected=screen.locator(selector).evaluate("(e,p)=>getComputedStyle(e)[p]",prop)
                    actual=self.page.locator(selector).evaluate("(e,p)=>getComputedStyle(e)[p]",prop)
                    assert actual==expected,(number,selector,prop,expected,actual)
        if number=="08" and not self.mobile:
            assert self.page.locator(".listpage .skeleton:visible").count()==screen.locator(".skeleton").count()==2
        if number=="14":
            assert self.page.locator("dialog .pick small:visible").count()==screen.locator(".pick small").count()==2
        if number=="19":
            assert self.page.locator(".inlinefeedback.blocked textarea:visible").count()==1
            assert self.page.locator(".detail .refnum:visible").count()==1
        if number=="27":
            actions=self.page.locator(".public .actions button:visible")
            assert actions.count()==2 and self.page.locator(".public .refnum:visible").count()==1
            for box in actions.all():
                assert box.bounding_box()["width"]>=self.page.locator(".public").bounding_box()["width"]-40
        widths=self.page.evaluate("({viewport:innerWidth, body:document.documentElement.scrollWidth})")
        assert widths["body"]<=widths["viewport"]+1,(number,widths)
        self.page.screenshot(path=self.artifacts/(number+".png"))
        desk_reference=not self.mobile and number in {"01","08","11","14","30","31","37","41"}
        phone_reference=self.mobile and number in {"12","19","27","51","53","55"}
        if desk_reference or phone_reference:
            # 用画稿里产品视口的同一宽高留存两张截图，避免图册页边距或设备比例影响对比。
            size=screen.bounding_box()
            viewport=self.page.viewport_size
            pair=self.artifacts/"pairs"
            pair.mkdir(exist_ok=True)
            screen.screenshot(path=pair/(number+"-design.png"),animations="disabled")
            try:
                self.page.set_viewport_size({"width":round(size["width"]),"height":round(size["height"])})
                self.page.screenshot(path=pair/(number+"-site.png"),animations="disabled")
            finally:
                self.page.set_viewport_size(viewport)
        self.records[number]=dict(reference=ref.locator("h2").first.inner_text(), action=action, observed=text,
                                  result="通过", screen=widths)
        (self.artifacts/"walk.json").write_text(json.dumps(self.records,ensure_ascii=False,indent=2),encoding="utf8")

    def click(self,action):
        if action in ("rotate","revoke"):
            self.page.locator(f'#leak-choice input[value="{action}"]').check()
            self.submit("leak-choice")
            return
        if self.mobile and action in ("personal","shares"):
            self.page.locator(f'[data-action="{action}"]:visible,[data-action="back"]:visible').first.wait_for()
            if not self.page.locator(f'[data-action="{action}"]:visible').count():self.click("back")
        if self.mobile and action in ("legacy","logout"):
            self.page.locator(f'[data-action="{action}"]:visible,[data-action="back"]:visible').first.wait_for()
            if not self.page.locator(f'[data-action="{action}"]:visible').count():
                self.page.locator('[data-action="back"]:visible').click()
        candidate=self.page.locator(f'[data-action="{action}"]')
        if not candidate.and_(self.page.locator(":visible")).count() and self.page.locator(f'details.more-actions:not([open]) [data-action="{action}"]').count():
            self.page.locator(".more-actions summary").click()
        candidate.and_(self.page.locator(":visible")).first.click()

    def submit(self,form):
        self.page.locator(f"#{form} button:not([type=button])").click()

    def advance(self,amount=61):
        self.offset+=amount;(self.root/"offset").write_text(str(self.offset))

    def code(self,email):
        path=self.root/(hashlib.sha256(email.encode()).hexdigest()+".mail")
        return path.read_text()

    def login(self,email,ids=None):
        ids=ids or {}
        self.page.locator("#email").fill(email);self.submit("auth")
        self.page.locator("#code").wait_for()
        if "code" in ids:self.capture(ids["code"],"验证码已发送至","向隔离邮箱发送登录或恢复验证码")
        if "wrong" in ids:
            self.page.locator("#code").fill("XXXXXX");self.submit("auth")
            self.capture(ids["wrong"],"验证码无效","提交错误验证码")
        if "resend" in ids:
            self.advance();self.click("resend")
            self.capture(ids["resend"],"验证码已重新发送","冷却到期后重发")
        if ids.get("ready"):
            pending=[]
            self.page.route("**/api/list",lambda route:pending.append(route))
        self.page.locator("#code").fill(self.code(email));self.submit("auth")
        if ids.get("ready"):
            self.capture("06","登录成功","邮箱验证成功，正在进入工作台")
            self.page.wait_for_timeout(200)
            for route in pending:route.continue_()
            self.page.unroute("**/api/list")

    def api(self,method,path,body=None,node=None):
        headers={"Content-Type":"application/json"}
        if node is None:
            cookies=self.context.cookies(BASE)
            headers["Cookie"]="; ".join(c["name"]+"="+c["value"] for c in cookies)
        else:headers["Authorization"]="Bearer "+self.cfg["Nodes"][node]["Token"]
        q=urllib.request.Request(BASE+path,method=method,headers=headers,data=None if body is None else json.dumps(body).encode())
        with urllib.request.urlopen(q,timeout=3) as r:return json.load(r)

    def nodes(self,failed=None,skip=None):
        for _ in range(3):
            for n in range(2):
                if n==skip:continue
                snap=self.api("GET","/node/v1/sync",node=n);reports=[]
                for d in snap["Decisions"]:
                    reports.append(dict(ID=d["ID"],Rev=d["Rev"],Version=d["Version"],Sequence=snap["Sequence"],
                         Failed=n==failed,DisabledSaved=True,OldExited=True,PortReleased=True,
                         NewReady=d["State"]=="active",Online=0,Digest=(d["Artifact"] or {}).get("Digest","")))
                self.api("POST","/node/v1/sync",reports,node=n)

    def detail(self,gid):
        self.page.locator('dialog').wait_for(state='hidden')
        self.page.reload()
        self.click("personal" if self.kind(gid)=="personal" else "shares")
        self.page.locator('[data-id="'+gid+'"]').click()

    def kind(self,gid):
        return next(x for x in self.api("GET","/api/list")["Grants"] if x["ID"]==gid)["Kind"]

    def create(self,kind,verified=False,initial=False):
        self.click("personal" if kind=="personal" else "shares")
        if kind=="personal":
            expect(self.page.locator(".listpage")).to_contain_text("原来共用的配置")
            expect(self.page.locator(".listpage .field")).to_contain_text("大阪、洛杉矶")
        if kind=="share" and self.page.locator('[data-action="create-share"]:visible').count():self.click("create-share")
        else:self.click("create")
        if initial:
            self.capture("14","使用截止","打开创建表单")
            self.page.locator("#end").fill("2000-01-01T12:00");self.submit("edit")
            self.capture("15","请选择未来","提交过去的截止时间")
            self.page.locator("#end").fill("2027-08-01T12:00")
        if verified:
            self.page.locator('[value=verified]').check()
            self.capture("22","生成领取邀请","选择验证领取后核对提交动作")
        self.submit("edit")
        self.page.locator("dialog").wait_for(state="hidden")
        g=self.api("GET","/api/list")["Grants"][-1]
        if initial:self.capture("16","生成结果尚未确认","创建成功但尚无节点回执")
        self.nodes()
        self.page.locator(".refnum").filter(has_text=g["ID"]).wait_for(timeout=10000)
        action="copy-invite" if verified else "copy-pack"
        expect(self.page.locator(f'[data-action="{action}"]:visible')).to_have_count(1)
        self.click("return")
        return g["ID"]

    def set_clipboard(self,allow):
        self.cd.send("Browser.setPermission",{"permission":{"name":"clipboard-write","allowWithoutGesture":False},"setting":"granted" if allow else "denied","origin":BASE,"browserContextId":self.cd.send("Target.getTargetInfo")["targetInfo"]["browserContextId"]})

    def copies(self,cases):
        for action,num,ok in cases:
            self.set_clipboard(ok)
            self.click("copy-"+action)
            if num in ("31A","34A","55E"):
                self.page.get_by_role("dialog").get_by_text("所有副本",exact=False).wait_for()
                if num=="31A":self.capture("31","所有副本","复制个人地址前核对转发影响")
                self.click("confirm-personal-copy")
            if ok:
                self.capture(num,"已复制","在交付页复制"+action)
                if action=="invite":
                    self.context.grant_permissions(["clipboard-read","clipboard-write"],origin=BASE)
                    copied=self.page.evaluate("navigator.clipboard.readText()").splitlines()
                    assert len(copied)==2
                    data=self.api("GET","/api/delivery?id="+self.page.locator(".detail .refnum").inner_text())
                    assert copied==[data["ID"],data["Invite"]]
            else:
                self.capture(num,"未能写入剪贴板","由浏览器拒绝写入剪贴板，核对手动取回")
                assert self.page.locator("textarea").input_value()
            self.click("deliver")
        self.set_clipboard(True)

    def step(self, text):
        self.page.get_by_text(text,exact=False).first.wait_for(state="visible")

    def mutation(self,op):
        self.click("leak");self.click(op);self.click("confirm")
        self.page.locator("dialog").wait_for(state="hidden")

    def run(self):
        p=self.page
        p.goto(BASE)
        self.capture("01","登录 Relaygrant","从空会话打开管理端")
        p.locator("#email").fill("wrong@");self.submit("auth")
        self.capture("02","邮箱地址格式不正确","提交无效邮箱")
        self.login(OWNER,dict(code="03",wrong="05",resend="04",ready=True))
        self.capture("09","暂无订阅" if not self.mobile else "我分享的订阅","首次进入空工作台")
        pending=[]
        p.route("**/api/list",lambda route:pending.append(route))
        p.reload(wait_until="domcontentloaded")
        self.capture("08","读取分享列表","已有会话重新读取工作台")
        for route in pending:route.continue_()
        p.unroute("**/api/list")
        # 用浏览器的真实网络中断验证读取失败与重试。
        p.route("**/api/list",lambda route:route.abort())
        p.reload();self.capture("10","读取失败","阻断列表请求")
        p.unroute("**/api/list");self.click("retry")
        share=self.create("share",initial=True)
        self.capture("11","两地已就绪","查看已就绪的分享")
        if self.mobile:
            self.click("back");self.capture("12","历史共享凭据","手机返回分享列表")
            p.locator('[data-id="'+share+'"]').click();expect(p.locator(".detail .ticket")).to_be_visible()
        self.click("deliver");self.capture("17","报失编号","首次交付匿名分享")
        if self.mobile:self.capture("17D","交付信息","手机交付整页")
        self.copies([("pack","17A",True),("pack","17B",False),("primary","17C",True),
                     ("pack","18",True),("pack","19",False),("primary","20",True)])
        self.click("return");self.click("deliver");self.capture("17E","报失编号","重新打开已有交付")
        self.click("return")
        self.click("note");self.capture("35","编辑分享备注","打开备注")
        p.locator("#note").fill("课程分享");self.submit("edit");self.capture("36","备注已保存","保存备注并回到详情")
        expect(p.locator(".detail .field",has_text="管理备注")).to_contain_text("课程分享")
        self.click("rules");self.capture("37","公共规则版本","同时核对真实规则版本、凭据版本和截止时间")
        expect(p.locator(".detail .field",has_text="凭据版本")).to_contain_text("V01");expect(p.locator(".detail .field",has_text="使用截止")).to_be_visible();self.click("return")
        self.click("extend");self.capture("38","延长使用期限","打开续期")
        self.submit("edit");self.nodes();self.detail(share);self.capture("39","续期已生效","已验证两地续期回执")
        self.click("deliver");self.capture("39A","使用截止","从续期成功页再开交付")
        self.copies([("pack","39B",True),("primary","39C",True),("pack","39D",False)]);self.click("return")
        invite_gid=self.create("share",verified=True);self.click("deliver")
        self.capture("23","邀请已生成","生成一次性邀请")
        self.copies([("invite","23A",True),("invite","24",True)])
        invitation=self.api("GET","/api/delivery?id="+invite_gid)["Invite"]
        self.click("return")
        personal=self.create("personal");self.capture("30","个人订阅","打开个人详情")
        self.click("deliver")
        self.click("return");self.click("personal-copy")
        self.capture("31","所有副本","从个人详情直接复制时显示边界")
        self.click("confirm-personal-copy");self.capture("31A","个人订阅地址已复制","在个人详情原位取得复制反馈");self.click("return")
        self.click("leak");self.capture("32","更换个人订阅","确认个人换密范围");self.click("confirm")
        self.capture("33","换密中","单节点仍在等待执行")
        self.nodes(failed=0);self.detail(personal);self.capture("33A","节点执行失败","大阪明确返回失败")
        self.nodes();self.detail(personal);self.capture("34","已换密","两地确认个人换密")
        self.click("deliver");self.capture("34B","验证管理身份","取回新地址要求重新验证")
        self.advance();self.login(OWNER,dict(code="34C",wrong="34D",resend="34E"))
        self.copies([("primary","34A",True)]);self.click("return")
        self.detail(share);self.click("leak");self.capture("41","合法使用者","选择泄露处置")
        p.locator('#leak-choice input[value="rotate"]').check()
        self.capture("41A","核对换密范围","保留授权分支");self.click("rotate")
        self.capture("45","恢复方式","核对匿名恢复渠道");self.click("confirm")
        self.capture("46","换密中","目标分享换密待执行");self.nodes(failed=0);self.detail(share)
        self.capture("47","节点执行失败","目标分享的一地执行失败")
        self.nodes();self.detail(share);self.capture("48","等待重新交付","收齐新版确认")
        self.click("deliver");self.capture("59","验证管理身份","管理者再次取回")
        self.advance();self.login(OWNER,dict(code="59A",wrong="59B",resend="59C"))
        self.capture("49","新交付信息已就绪","重新验证取得新交付");self.copies([("pack","49A",True)]);self.click("return")
        self.detail(share);self.click("leak");self.click("revoke");self.capture("42","永久停用","永久停用前复核目标");self.click("confirm")
        self.nodes(skip=0);self.detail(share);self.capture("43","收回待确认","洛杉矶先回执，大阪待确认")
        if self.mobile:self.capture("13","旧凭据已拒绝","手机显示收回执行与最近连接两组状态")
        self.nodes(failed=0);self.detail(share);self.capture("47A","节点执行失败","永久停用时大阪执行失败")
        self.nodes();self.detail(share);self.capture("44","两地已完成收回","两地回执已匹配")
        anonymous=self.api("POST","/api/change",dict(Op="create",Request=secrets.token_hex(16),Kind="share",End=int(time.time())+self.offset+20*86400))
        self.nodes()
        anonymous_path=urllib.parse.urlsplit(self.api("GET","/api/delivery?id="+anonymous)["Backup"]).path
        self.click("legacy");self.capture("57","待确认","历史凭据仍在过渡")
        (self.root/"legacy.json").write_text("[true,true]");self.click("return");self.click("legacy")
        self.capture("58","历史入口已退出","读取两地退役的夹具记录");self.click("return")
        self.click("logout") if not self.mobile else (self.click("back"),self.click("logout"))
        self.capture("60","已退出管理账号","主动退出")
        p.goto(invitation);self.capture("25","领取分享","接收方打开匿名邀请链接")
        self.click("claim-start");self.capture("26","账号邮箱","打开验证领取")
        self.login(READER,dict(code="26A",wrong="26B",resend="26C"));self.capture("27","已领取分享","完成领取")
        self.set_clipboard(True);self.click("holder-copy");self.capture("27A","订阅地址已复制","从领取结果直接复制，结果留在同一页")
        expect(p.get_by_role("heading",name="已领取分享",exact=False)).to_be_visible()
        self.click("holder-backup");self.copies([("backup","54A",True)])
        self.capture("54","洛杉矶备用地址","查看独立备用取回信息");self.click("return")
        self.click("logout")
        # 管理者为已领取的分享换密，恢复页必须取回新版本。
        p.goto(BASE);self.advance();self.login(OWNER);self.detail(invite_gid);self.mutation("rotate");self.nodes()
        p.goto(BASE);self.click("logout")
        p.goto(invitation);self.capture("29","此邀请已被领取","再次打开已领取的邀请")
        p.goto(BASE+"/?recover="+invite_gid);self.capture("51","取回分享","打开独立身份恢复")
        self.advance();self.login(READER,dict(code="51A",wrong="51B",resend="51C"))
        self.capture("53","新订阅已可取回","原领取账号取回已换密的配置")
        holder_path=urllib.parse.urlsplit(self.api("GET","/api/delivery?id="+invite_gid)["Backup"]).path
        self.click("holder-copy");self.capture("53A","新订阅地址已复制","在恢复结果页直接复制新版主地址")
        self.click("return");p.goto(BASE);self.capture("07","没有管理权限","领取账号打开管理工作台")
        p.goto(BASE+"/?recover="+personal);self.capture("52","无权取回","同一账号访问另一份订阅")
        p.goto(BASE+"/?recover="+invite_gid)
        self.advance(8*86400)
        self.nodes()
        p.reload();self.capture("51D","当前会话已到期","越过会话期限后重新访问恢复入口")
        resp=p.goto(BASE+anonymous_path);assert resp.status==410
        self.capture("55","备用地址已过期","匿名接收者在已过期备用地址取得报失编号")
        expect(p.locator(".refnum")).to_have_text(anonymous)
        p.get_by_role("button",name="复制报失编号").click();self.capture("21","报失编号已复制","匿名接收者在过期备用页复制编号")
        resp=p.goto(BASE+holder_path);assert resp.status==410
        self.capture("55A","验证身份并取回备用地址","已领取订阅的现有备用地址到期")
        p.get_by_role("button",name="验证身份并取回备用地址").click();assert p.url==BASE+"/?recover="+invite_gid
        self.login(READER);self.click("holder-backup")
        expect(p.get_by_role("heading",name="备用地址已过期")).to_be_visible()
        self.click("backup");self.capture("55B","更新备用地址","已验证领取身份后补发");self.click("confirm")
        p.locator("dialog").wait_for(state="hidden");self.nodes();p.reload();self.click("holder-backup")
        self.capture("56","备用地址已更新","恢复领取账号的新备用地址");self.copies([("backup","56A",True)])
        p.goto(BASE);self.click("logout");self.click("sign-in");self.login(OWNER)
        self.detail(personal);self.click("deliver")
        expect(p.get_by_role("heading",name="备用地址已过期")).to_be_visible()
        self.click("backup");self.capture("55C","更新备用地址","管理者按订阅编号补发");self.click("confirm")
        p.locator("dialog").wait_for(state="hidden");self.nodes();self.detail(personal);self.click("deliver")
        self.capture("55D","备用地址已更新","管理者取得新备用入口");self.copies([("backup","55E",True)]);self.click("return")
        pending_id=self.api("POST","/api/change",dict(Op="create",Request=secrets.token_hex(16),Kind="share",End=int(time.time())+self.offset+3*86400,Verified=True))
        short=self.api("POST","/api/change",dict(Op="create",Request=secrets.token_hex(16),Kind="share",End=int(time.time())+self.offset+120))
        self.nodes();expired_link=self.api("GET","/api/delivery?id="+pending_id)["Invite"]
        self.advance(86401);p.goto(expired_link);self.capture("28","领取邀请已过期","未领取的邀请越过期限")
        p.goto(self.cfg["Nodes"][1]["BaseURL"]+"/d/"+secrets.token_urlsafe(32))
        self.capture("50","订阅地址已失效","浏览器打开失效入口获得 HTTP 410 取回页")
        p.goto(BASE);self.login(OWNER);self.nodes();self.detail(short);self.capture("40","授权已到期","已终止授权经两地执行")
        self.click("create");self.capture("40A","确认新授权","在已结束订阅上重新分享")
        self.page.locator("#end").fill("2027-10-01T12:00")
        self.submit("edit");p.locator("dialog").wait_for(state="hidden")
        new=self.api("GET","/api/list")["Grants"][-1]["ID"];assert new!=short
        self.nodes();expect(p.locator(".detail .field",has_text="原分享")).to_contain_text(short,timeout=10000)
        self.capture("40B","原分享","新授权自动进入交付，保留原分享已结束的说明")
        self.copies([("pack","40C",True),("primary","40D",True),("pack","40E",False)])
        expected=set(self.ref.locator("section.plate[id^=sheet-]").evaluate_all("els=>els.map(e=>e.id.slice(6))"))
        if not self.mobile:expected-= {"12","13","17D"}
        assert set(self.records)==expected,(expected-set(self.records),set(self.records)-expected)
        assert not self.errors,self.errors


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("binary",type=Path);parser.add_argument("artifacts",type=Path);parser.add_argument("--width",type=int,default=1200)
    args=parser.parse_args()
    with sync_playwright() as pw:
        walk=Walk(pw,args.binary,args.artifacts,args.width)
        try:
            walk.run()
            print("浏览器已走查",len(walk.records),"张画稿",args.width,flush=True)
        finally:walk.close()
