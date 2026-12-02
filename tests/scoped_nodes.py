"""三节点七种范围、独立交付、离线撤点和节点重排在真实回环 Hysteria 端点上验收。"""
import contextlib
import itertools
import json
import os
import signal
import socket
import socketserver
import subprocess
import threading
import time

import isolated_nodes as lab

IDS = ("osaka", "los-angeles", "singapore")
NAMES = ("大阪", "洛杉矶", "新加坡")
NODE = dict(zip(IDS, NAMES))


def main():
    os.environ["RELAYGRANT_LAB_THREE"] = "1"
    lab.NAMES[:] = ["osaka", "losangeles", "singapore"]
    with contextlib.ExitStack() as stack:
        ports = []
        for cls, handler in ((lab.TCP, lab.Echo), (socketserver.UDPServer, lab.Datagram)):
            srv = stack.enter_context(cls(("127.0.0.1", 0), handler))
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            stack.callback(srv.shutdown)
            ports.append(srv.server_address[1])
        manager = lab.launch_lab(stack, ports)
        user = lab.Browser()
        user.login(lab.OWNER)
        end = int(time.time()) + 4*86400

        def create(ids, verified=False):
            return user.change("create", Scope=list(ids), End=end, Kind="share", Verified=verified)

        def reject(action, gid, **fields):
            user.call("change", dict(Op=action, ID=gid, Expected=user.grant(gid)["Rev"] if gid else 0,
                                     Request=os.urandom(16).hex(), **fields), expected=409 if gid else 400)

        def profile(person, gid, ids):
            d = person.delivery(gid)
            lab.wait(lambda: bool(person.call("delivery?id=" + gid).get("Backup")), 40)
            d = person.call("delivery?id=" + gid)
            if not d["Primary"] or not d["Backup"]:
                d = lab.wait(lambda: both_urls(person, gid), 40)
            a, b = (person.call(d[k]) for k in ("Primary", "Backup"))
            assert a == b
            wanted = list(map(NODE.get, ids))
            assert [p["name"] for p in a["proxies"]] == wanted
            for group in a["proxy-groups"][:2]:
                assert group["proxies"] == wanted
            assert set(d["Scope"]) == set(wanted)
            return d, {p["name"]: p for p in a["proxies"]}

        def restart_registry():
            nonlocal manager
            manager.terminate()
            manager.wait(8)
            path = lab.ROOT / "fixture.json"
            settings = json.loads(path.read_text())
            settings["Nodes"] = settings["Nodes"][1:] + settings["Nodes"][:1]
            path.write_text(json.dumps(settings))
            manager = subprocess.Popen([str(lab.TOOLS/"controller.test"), "-test.run", "^TestLoopbackFixture$", "-test.timeout=0"],
                                       env={**os.environ, "RELAYGRANT_TEST_DIR": str(lab.ROOT)}, stdout=subprocess.DEVNULL)
            stack.callback(manager.kill)
            lab.wait(lambda: lab.available(lab.BASE))

        reject("create", "", Kind="share", End=end, Scope=[])
        fail = []
        gid = create([IDS[0]])
        d1, p1 = profile(user, gid, [IDS[0]])
        # 只下载配置和节点自身鉴权探针均不能形成订阅者正样本。
        time.sleep(2.5)
        observation = next(n for n in user.grant(gid)["Nodes"] if n["Granted"])
        assert observation["Online"] == 0 and not observation["LastPositive"]
        # 只停实验中的大阪下载和代理单元；洛杉矶可交付文件但没有此订阅的代理权限。
        lab.system("stop","relaygrant-osaka")
        lab.system("stop","relaygrant-grant-osaka@"+gid)
        assert not lab.available(d1["Primary"])
        from_backup=user.call(d1["Backup"])["proxies"]
        assert from_backup==[p1["大阪"]]
        # 节点恢复前结束拒绝探针，避免持有有效密钥的探针重试后成为真实在线用户。
        with contextlib.ExitStack() as offline_probe:
            lab.denied(offline_probe,p1["大阪"],ports)
        lab.system("start","relaygrant-osaka")
        lab.wait(lambda:lab.available(d1["Primary"]))
        with contextlib.ExitStack() as short:
            flow=lab.Flow(short,p1["大阪"],ports)
            lab.wait(lambda:any(n["LastPositive"]>0 for n in user.grant(gid)["Nodes"]))
        lab.wait(lambda:any(n["Online"]==0 and n["LastPositive"]>0 for n in user.grant(gid)["Nodes"]),90)
        print("A19/A20 单线跨地取回、探针与只下载无正样本、真实采样下线后保留通过",flush=True)
        os_flow = lab.Flow(stack, p1["大阪"], ports)
        control = create([IDS[0]])
        _, cp = profile(user, control, [IDS[0]])
        control_flow = lab.Flow(stack, cp["大阪"], ports)
        def observer():
            while not finish.wait(.15):
                try: control_flow.check()
                except (OSError, AssertionError):
                    fail.append("对照原连接断开")
                    return
        finish = threading.Event()
        observer_thread = threading.Thread(target=observer, daemon=True)
        observer_thread.start()
        stack.callback(observer_thread.join, 4)
        stack.callback(finish.set)

        user.change("scope", gid, Scope=list(IDS[:2]))
        os_flow.check()
        lab.wait(lambda:user.grant(gid)["Ready"])
        user.call("delivery?id="+gid, expected=403)
        lab.offset(65)
        user.login(lab.OWNER)
        d2, p2 = profile(user, gid, IDS[:2])
        assert p1["大阪"] == p2["大阪"] and d2["End"] == end
        for k in ["Primary","Backup"]:
            assert d1[k] != d2[k]
            user.call(d1[k], expected=410)
        la_flow = lab.Flow(stack,p2["洛杉矶"],ports)

        lab.disconnect("osaka")
        user.change("scope",gid,Scope=[IDS[1]])
        lab.wait(lambda:(v:=user.grant(gid))["Scope"]==["洛杉矶"] and not v["Complete"])
        debt=next(n for n in user.grant(gid)["Nodes"] if n["ID"]==IDS[0])
        assert debt["StopAt"]>0 and debt["LastPositive"]>0
        reject("scope",gid,Scope=list(IDS[:2]))
        os_flow.check()
        la_flow.check()
        restart_registry()
        assert {n["ID"] for n in user.grant(gid)["Nodes"] if not n["Granted"]}=={IDS[0]}
        lab.disconnect("osaka",False)
        lab.wait(lambda:user.grant(gid)["Complete"],45)
        os_flow.check(False)
        la_flow.check()
        d3,p3=profile(user,gid,[IDS[1]])
        assert all(d2[k]==d3[k] for k in ["Primary","Backup"]) and p2["洛杉矶"]==p3["洛杉矶"]
        lab.denied(stack,p2["大阪"],ports)
        assert not fail
        print("A13–A16 范围、在用原连接、撤点未确认时重加被拒、重排和定点回执通过",flush=True)

        user.change("replace-link",gid,Edge="primary")
        lab.wait(lambda:user.grant(gid)["Complete"])
        user.call("delivery?id="+gid,expected=403)
        lab.offset(132)
        user.login(lab.OWNER)
        d4,p4=profile(user,gid,[IDS[1]])
        assert d4["Primary"]!=d3["Primary"] and d4["Backup"]==d3["Backup"] and p4==p3
        user.call(d3["Primary"],expected=410)
        la_flow.check()
        user.change("scope",gid,Scope=list(IDS))
        lab.wait(lambda:user.grant(gid)["Complete"])
        lab.offset(198)
        user.login(lab.OWNER)
        # 已有洛杉矶排第一，新增的节点随后出现。
        order=(IDS[1],IDS[0],IDS[2])
        before,three=profile(user,gid,order)
        os_again=lab.Flow(stack,three["大阪"],ports)
        sg_flow=lab.Flow(stack,three["新加坡"],ports)
        user.change("rotate",gid,Node=IDS[0])
        lab.wait(lambda:user.grant(gid)["Complete"],45)
        os_again.check(False)
        lab.denied(stack,three["大阪"],ports)
        la_flow.check()
        sg_flow.check()
        for k in ("Primary","Backup"):user.call(before[k],expected=410)
        lab.offset(264)
        user.login(lab.OWNER)
        _,rotated=profile(user,gid,order)
        assert rotated["大阪"]!=three["大阪"] and rotated["新加坡"]==three["新加坡"] and rotated["洛杉矶"]==three["洛杉矶"]
        user.change("scope",gid,Scope=[IDS[1],IDS[2]])
        lab.wait(lambda:user.grant(gid)["Complete"])
        la_flow.check()
        sg_flow.check()
        print("A17/A18 作废单地址、单节点换密与三线撤一保二通过",flush=True)
        for size in (1,2,3):
            for ids in itertools.combinations(IDS,size):
                for verified in (False,True):
                    sample=create(ids,verified)
                    consumer=user
                    if verified:
                        invite=user.delivery(sample)["Invite"].split("invite=")[1]
                        consumer=lab.Browser()
                        email=sample.lower()+"@example.invalid"
                        consumer.login(email,invite)
                        consumer.call("claim",dict(Invite=invite))
                    _,profiles=profile(consumer,sample,ids)
                    with contextlib.ExitStack() as active:
                        for proxy in profiles.values():
                            lab.Flow(active,proxy,ports).check()
                        for excluded in set(IDS)-set(ids):
                            wrong=dict(next(iter(profiles.values())))
                            base=23100+100*IDS.index(excluded)
                            wrong["port"]=base+(wrong["port"]%100)
                            lab.denied(active,wrong,ports)
                    user.change("revoke",sample)
                    lab.wait(lambda:user.grant(sample)["Contained"],40)
                print("A12/A26 两种交付和双入口实际验密",len(ids),",".join(ids),flush=True)
        assert not fail
        print("三节点独立验收完成",flush=True)


def both_urls(person,gid):
    d=person.call("delivery?id="+gid)
    return d if d["Primary"] and d["Backup"] else None


if __name__=="__main__":
    os.umask(0o077)
    main()
