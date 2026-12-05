package main

import (
	"bytes"
	"maps"

	"encoding/json"
	"errors"
	"fmt"
	"net"
	"net/http"
	"net/http/cookiejar"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"testing"
	"time"
)

func testSettings(dir string) Settings {
	return Settings{Admin: "owner@example.invalid", Database: filepath.Join(dir, "manager.db"), PublicURL: "http://127.0.0.1:21510", Listen: "127.0.0.1:21510", Slots: 24, Pepper: randomToken(), Nodes: []Endpoint{
		{ID: "osaka", Name: "大阪", Role: "primary", Host: "127.0.0.1", SNI: "localhost", PortBase: 23100, BaseURL: "http://127.0.0.1:21511", Token: randomToken()},
		{ID: "los-angeles", Name: "洛杉矶", Role: "backup", Host: "127.0.0.1", SNI: "localhost", PortBase: 23200, BaseURL: "http://127.0.0.1:21512", Token: randomToken()}}}
}
func serviceTest(t *testing.T) (*Service, *time.Time) {
	t.Helper()
	cfg := testSettings(t.TempDir())
	s, e := openService(cfg)
	if e != nil {
		t.Fatal(e)
	}
	t.Cleanup(func() { s.db.Close() })
	now := time.Now()
	s.now = func() time.Time { return now }
	return s, &now
}
func mustGrant(t *testing.T, s *Service, a Action) Grant {
	t.Helper()
	g, e := s.change(a)
	if e != nil {
		t.Fatal(e)
	}
	return g
}
func TestLongShareTerms(t *testing.T) {
	s, now := serviceTest(t)
	a := Action{Op: "create", Scope: []string{"osaka"}, Kind: "share", TermMode: "open", Request: randomToken(), Verified: true}
	if _, err := s.change(a); !errors.Is(err, errPending) {
		t.Fatal("默认开关未关闭")
	}
	s.cfg.EnableLongShares = true
	s.longNodes.Store("osaka", *now)
	if _, err := s.change(a); !errors.Is(err, errPending) {
		t.Fatal("未核实备用入口")
	}
	s.longNodes.Store("los-angeles", *now)
	g := mustGrant(t, s, a)
	if g.End != 0 || g.InviteEnd != now.Add(24*time.Hour).Unix() || g.BackupEnd != now.Add(linkLife).Unix() {
		t.Fatal("三个期限未分离")
	}
	for _, i := range []int{0, 1} {
		snap, err := s.snapshot(i)
		if err != nil || len(snap.Decisions) != 1 || snap.Decisions[0].End != now.Add(grace).Unix() {
			t.Fatal("节点许可不正确", err)
		}
		old, err := s.snapshotFor(i, false)
		if err != nil || len(old.Decisions) != 0 {
			t.Fatal("旧节点收到了长期许可", err)
		}
	}
	primary, backup := s.artifact(g, 0, "fixture"), s.artifact(g, 1, "fixture")
	*now = now.Add(72 * time.Hour)
	if !g.validAt(now.Unix()) || !g.longTerm() || s.artifact(g, 0, "fixture") != primary || s.artifact(g, 1, "fixture") != backup || backup.Until != g.BackupEnd {
		t.Fatal("正常同步改变了文件身份或截止")
	}
	if _, e := s.claim(g.Invite, "reader@example.invalid"); e == nil {
		t.Fatal("过期邀请仍可领取")
	}
	if _, e := s.change(Action{Op: "extend", ID: g.ID, Expected: g.Rev, End: now.Add(linkLife).Unix(), Request: randomToken()}); e == nil {
		t.Fatal("长期授权可以续期")
	}
	a.Request = randomToken()
	if _, e := s.change(a); !errors.Is(e, errPending) {
		t.Fatal("使用了过时的能力凭证")
	}
	a.TermMode = ""
	a.End = now.Add(24 * time.Hour).Unix()
	fixed := mustGrant(t, s, a)
	a.TermMode = "fixed"
	if mustGrant(t, s, a).ID != fixed.ID {
		t.Fatal("旧定期请求幂等失败")
	}
	a.TermMode = "open"
	a.End = 0
	if _, e := s.change(a); !errors.Is(e, errConflict) {
		t.Fatal("重试改变了期限类型")
	}
	a = Action{Op: "create", Scope: []string{"osaka"}, Kind: "share", End: now.Add(linkLife).Unix(), Request: randomToken()}
	other := mustGrant(t, s, a)
	_, err := s.db.Exec("update grants set body=json_set(body,'$.End','broken') where id=?", other.ID)
	if err != nil {
		t.Fatal(err)
	}
	snap, err := s.snapshot(0)
	if err != nil {
		t.Fatal(err)
	}
	states := map[string]string{}
	for _, d := range snap.Decisions {
		states[d.ID] = d.State
	}
	if states[other.ID] != "expired" || states[fixed.ID] != "active" || states[g.ID] != "active" {
		t.Fatal("异常期限未隔离", states)
	}
	for _, raw := range []string{`{"Kind":"share","End":99,"TermMode":""}`, `{"Kind":"share","TermMode":"open","End":0}`, `{"Kind":"personal","TermMode":"open"}`, `{"Kind":"share","TermMode":null,"End":99}`} {
		var bad Grant
		if json.Unmarshal([]byte(raw), &bad) != nil || bad.validAt(1) {
			t.Fatal("异常记录被放行", raw)
		}
	}
}
func TestExpiredBackupPageOnlyIdentifiesCurrentExpiredBackup(t *testing.T) {
	s, now := serviceTest(t)
	g := mustGrant(t, s, Action{Op: "create", Scope: []string{"osaka", "los-angeles"}, Request: randomToken(), Kind: "share", End: now.Add(24 * 24 * time.Hour).Unix()})
	check := func(token string, known bool) {
		t.Helper()
		req := httptest.NewRequest(http.MethodGet, "/d/"+token, nil)
		rec := httptest.NewRecorder()
		s.routes().ServeHTTP(rec, req)
		html := rec.Body.String()
		if rec.Code != http.StatusGone || strings.Contains(html, g.ID) != known || strings.Contains(html, "复制报失编号") != known {
			t.Fatal("失效页面的状态、编号或恢复方式错误")
		}
		for _, private := range []string{g.Lines["osaka"].Key, g.Lines["los-angeles"].Key, g.Links[0], g.Links[1]} {
			if strings.Contains(html, private) {
				t.Fatal("失效页面输出了私用配置")
			}
		}
	}
	check(g.Links[losAngeles], false)
	*now = time.Unix(g.BackupEnd, 0)
	check(g.Links[losAngeles], true)
	check(g.Links[osaka], false)
	check(randomToken(), false)
	mustGrant(t, s, Action{Op: "rotate", ID: g.ID, Expected: g.Rev, Request: randomToken()})
	check(g.Links[losAngeles], false)
}

func TestIdentityAndSingleClaim(t *testing.T) {
	s, now := serviceTest(t)
	codes := map[string]string{}
	s.mail = func(email, code string) error { codes[email] = code; return nil }
	a := Action{Op: "create", Scope: []string{"osaka", "los-angeles"}, Request: randomToken(), Kind: "share", End: now.Add(12 * 24 * time.Hour).Unix(), Verified: true}
	g := mustGrant(t, s, a)
	if mustGrant(t, s, a).ID != g.ID {
		t.Fatal("创建重试改变编号")
	}
	srv := httptest.NewServer(s.routes())
	defer srv.Close()
	request := func(client *http.Client, path string, v any) (int, string) {
		t.Helper()
		b, _ := json.Marshal(v)
		resp, e := client.Post(srv.URL+"/api/"+path, "application/json", bytes.NewReader(b))
		if e != nil {
			t.Error(e)
			return 0, ""
		}
		defer resp.Body.Close()
		var str string
		_ = json.NewDecoder(resp.Body).Decode(&str)
		return resp.StatusCode, str
	}
	users := []string{"first@example.invalid", "second@example.invalid"}
	var clients []*http.Client
	for _, email := range users {
		jar, _ := cookiejar.New(nil)
		c := &http.Client{Jar: jar}
		clients = append(clients, c)
		if code, _ := request(c, "code", authInput{Email: email, Invite: g.Invite}); code != 200 || codes[email] == "" {
			t.Fatal("领取邮件未投递")
		}
		if code, _ := request(c, "login", authInput{Email: email, Code: "invalid"}); code != 403 {
			t.Fatal("接受了无效验证码")
		}
		if code, _ := request(c, "login", authInput{Email: email, Code: codes[email]}); code != 200 {
			t.Fatal("邮箱登录失败")
		}
		if code, _ := request(c, "login", authInput{Email: email, Code: codes[email]}); code != 403 {
			t.Fatal("验证码被重复使用")
		}
	}
	type outcome struct {
		i, code int
		id      string
	}
	ch := make(chan outcome, 2)
	for i, c := range clients {
		go func() { code, id := request(c, "claim", authInput{Invite: g.Invite}); ch <- outcome{i, code, id} }()
	}
	one, two := <-ch, <-ch
	if two.code == 200 {
		one, two = two, one
	}
	if one.code != 200 || one.id != g.ID || two.code != 409 {
		t.Fatal("并发邀请的绑定数有误")
	}
	if code, id := request(clients[one.i], "claim", authInput{Invite: g.Invite}); code != 200 || id != g.ID {
		t.Fatal("领取重试未返回原结果")
	}
	if code, _ := request(clients[one.i], "change", Action{Op: "revoke", ID: g.ID, Request: randomToken(), Expected: g.Rev}); code != 403 {
		t.Fatal("领取账号可管理订阅")
	}
	*now = now.Add(25 * time.Hour)
	if _, e := s.claim(g.Invite, users[one.i]); e != nil {
		t.Fatal("已领取重试失败", e)
	}
	a.Request = randomToken()
	other := mustGrant(t, s, a)
	*now = now.Add(25 * time.Hour)
	if _, e := s.claim(other.Invite, users[one.i]); !errors.Is(e, errMissing) {
		t.Fatal("过期邀请可领取")
	}
	resp, e := clients[one.i].Get(srv.URL + "/api/list")
	if e != nil {
		t.Fatal(e)
	}
	resp.Body.Close()
	if resp.StatusCode != 403 {
		t.Fatal("过期会话仍可用")
	}
}
func TestReceiptsVersionAndRecovery(t *testing.T) {
	s, now := serviceTest(t)
	g := mustGrant(t, s, Action{Op: "create", Scope: []string{"osaka", "los-angeles"}, Request: randomToken(), Kind: "share", End: now.Add(10 * 24 * time.Hour).Unix()})
	sess := Session{Email: s.cfg.Admin, Verified: now.UnixNano()}
	report := func(n int, digest string, failed bool) Receipt {
		*now = now.Add(time.Millisecond)
		ep := s.cfg.Nodes[n]
		line := g.Lines[ep.ID]
		r := Receipt{ID: g.ID, NodeID: ep.ID, RetiredVersion: line.RetiredVersion, EdgeRev: g.EdgeRev[roleIndex(ep.Role)], Version: line.Version, Rev: line.Rev, Sequence: now.UnixNano(), DisabledSaved: true, OldExited: true, PortReleased: true, NewReady: g.State == "active", Digest: digest, Failed: failed}
		if e := s.record(n, r); e != nil {
			t.Fatal(e)
		}
		return r
	}
	publish := func() {
		for n := range s.cfg.Nodes {
			report(n, "", false)
		}
		for n := range s.cfg.Nodes {
			v, e := s.snapshot(n)
			if e != nil || v.Decisions[0].Artifact == nil {
				t.Fatal("缺少发布内容", e)
			}
			report(n, v.Decisions[0].Artifact.Digest, false)
		}
	}
	if _, e := s.deliver(sess, g.ID); !errors.Is(e, errPending) {
		t.Fatal("提前签发")
	}
	report(0, "", false)
	if _, e := s.deliver(sess, g.ID); !errors.Is(e, errPending) {
		t.Fatal("单地确认即交付")
	}
	publish()
	original, e := s.deliver(sess, g.ID)
	if e != nil {
		t.Fatal(e)
	}
	const holder = "reader@example.invalid"
	tx, _ := s.db.Begin()
	old, _ := loadGrant(tx, g.ID)
	old.Holder = holder
	if e = saveGrant(tx, old); e != nil {
		t.Fatal(e)
	}
	if e = tx.Commit(); e != nil {
		t.Fatal(e)
	}
	originalKeys := g.Lines
	stale := report(0, "old", false)
	g = mustGrant(t, s, Action{Op: "rotate", Request: randomToken(), ID: g.ID, Expected: g.Rev})
	publish()
	if e = s.record(0, stale); !errors.Is(e, errConflict) {
		t.Fatal("迟到修订被接受")
	}
	if _, e = s.deliver(sess, g.ID); !errors.Is(e, errAccess) {
		t.Fatal("换密后未要求重新验证")
	}
	sess.Verified = now.Add(time.Second).UnixNano()
	next, e := s.deliver(sess, g.ID)
	if e != nil || next.Primary == original.Primary || next.Backup == original.Backup || next.End != original.End || g.Lines["osaka"].Key == originalKeys["osaka"].Key || g.Lines["los-angeles"].Key == originalKeys["los-angeles"].Key {
		t.Fatal("换密或截止错误")
	}
	if _, e = s.deliver(Session{Email: holder, Verified: sess.Verified}, g.ID); e != nil {
		t.Fatal(e)
	}
	if _, e = s.deliver(Session{Email: "outsider@example.invalid", Verified: sess.Verified}, g.ID); !errors.Is(e, errAccess) {
		t.Fatal("第三方取回新密钥")
	}
	g = mustGrant(t, s, Action{Op: "revoke", Request: randomToken(), ID: g.ID, Expected: g.Rev})
	report(0, "", false)
	summary := func() Summary {
		tx, _ := s.db.Begin()
		defer tx.Rollback()
		m, _, _, e := s.inspect(tx, g)
		if e != nil {
			t.Fatal(e)
		}
		return m
	}
	if summary().Contained || summary().Nodes[1].Execution != "待确认" {
		t.Fatal("单地收回被标记完成")
	}
	oldFail := report(1, "", true)
	if summary().Nodes[1].Execution != "执行失败" {
		t.Fatal("明确失败未显示")
	}
	report(1, "", false)
	_ = s.record(1, oldFail)
	if !summary().Contained {
		t.Fatal("重复旧回执覆盖了新结果")
	}
}
func TestGrantNumberSurvivesUpgradeAndPruning(t *testing.T) {
	s, now := serviceTest(t)
	create := func(svc *Service) Grant {
		return mustGrant(t, svc, Action{Op: "create", Scope: []string{"osaka", "los-angeles"}, Kind: "share", Request: randomToken(), End: now.Add(time.Hour).Unix()})
	}
	first, kept, last := create(s), create(s), create(s)
	// 还原旧版数据库，再以已有记录的最大编号初始化新版。
	if _, err := s.db.Exec("DROP TABLE grant_numbers"); err != nil {
		t.Fatal(err)
	}
	upgraded, err := openService(s.cfg)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := upgraded.db.Exec("DELETE FROM grants WHERE id IN (?,?)", first.ID, last.ID); err != nil {
		t.Fatal(err)
	}
	upgraded.db.Close()
	restarted, err := openService(s.cfg)
	if err != nil {
		t.Fatal(err)
	}
	defer restarted.db.Close()
	next := create(restarted)
	if next.ID != "RG-0004" || next.Slot != first.Slot {
		t.Fatal("清理后应复用空闲端口，订阅编号必须继续递增")
	}
	tx, err := restarted.db.Begin()
	if err != nil {
		t.Fatal(err)
	}
	defer tx.Rollback()
	retained, err := loadGrant(tx, kept.ID)
	if err != nil || !maps.Equal(retained.Lines, kept.Lines) || retained.Links != kept.Links {
		t.Fatal("保留的订阅发生变化")
	}
}

func TestServiceRestart(t *testing.T) {
	cfg := testSettings(t.TempDir())
	s, e := openService(cfg)
	if e != nil {
		t.Fatal(e)
	}
	g := mustGrant(t, s, Action{Op: "create", Scope: []string{"osaka", "los-angeles"}, Request: randomToken(), Kind: "share", End: time.Now().Add(time.Hour).Unix()})
	g = mustGrant(t, s, Action{Op: "revoke", ID: g.ID, Request: randomToken(), Expected: g.Rev})
	s.db.Close()
	reopened, e := openService(cfg)
	if e != nil {
		t.Fatal(e)
	}
	defer reopened.db.Close()
	snap, e := reopened.snapshot(1)
	if e != nil || len(snap.Decisions) != 1 || snap.Decisions[0].State != "revoked" || snap.Decisions[0].Key != "" {
		t.Fatal("恢复数据库复活了已禁用的凭据")
	}
}

// 仅测试二进制含隔离邮箱和时钟入口。所有接口绑定回环，生产程序不包含此函数。
func TestLoopbackFixture(t *testing.T) {
	dir := os.Getenv("RELAYGRANT_TEST_DIR")
	if dir == "" {
		t.Skip("仅由隔离联调启动")
	}
	cfg := testSettings(dir)
	cfg.EnableLongShares = true
	if os.Getenv("RELAYGRANT_LAB_THREE") == "1" {
		cfg.Nodes = append(cfg.Nodes, Endpoint{ID: "singapore", Name: "新加坡", Host: "127.0.0.1", SNI: "localhost", PortBase: 23300, Token: randomToken()})
	}
	if value := os.Getenv("RELAYGRANT_TEST_PORT"); value != "" {
		port, e := strconv.Atoi(value)
		if e != nil || port < 1024 || port > 65000 {
			t.Fatal("测试端口无效")
		}
		cfg.Listen = fmt.Sprintf("127.0.0.1:%d", port)
		cfg.PublicURL = "http://" + cfg.Listen
		for i := range cfg.Nodes {
			cfg.Nodes[i].BaseURL = fmt.Sprintf("http://127.0.0.1:%d", port+1+i)
		}
	}
	cfg.RuleFile = filepath.Join(dir, "rules.json")
	cfg.RetirementEvidence = filepath.Join(dir, "legacy.json")
	mustWrite := func(name string, v any) {
		b, _ := json.Marshal(v)
		if e := os.WriteFile(filepath.Join(dir, name), b, 0600); e != nil {
			t.Fatal(e)
		}
	}
	if _, e := os.Stat(cfg.RuleFile); errors.Is(e, os.ErrNotExist) {
		mustWrite("rules.json", []string{"DOMAIN-SUFFIX,cn,国内服务", "MATCH,线路选择"})
		mustWrite("legacy.json", [2]bool{})
	}
	// 令测试夹具可在保留同一数据库和节点身份的情况下重启。
	if b, e := os.ReadFile(filepath.Join(dir, "fixture.json")); e == nil {
		if e = json.Unmarshal(b, &cfg); e != nil {
			t.Fatal(e)
		}
	} else {
		mustWrite("fixture.json", cfg)
	}
	s, e := openService(cfg)
	if e != nil {
		t.Fatal(e)
	}
	defer s.db.Close()
	s.now = func() time.Time {
		b, _ := os.ReadFile(filepath.Join(dir, "offset"))
		v, _ := strconv.ParseInt(strings.TrimSpace(string(b)), 10, 64)
		return time.Now().Add(time.Duration(v) * time.Second)
	}
	s.mail = func(email, code string) error {
		return os.WriteFile(filepath.Join(dir, digest([]byte(email))+".mail"), []byte(code), 0600)
	}
	listener, e := net.Listen("tcp4", cfg.Listen)
	if e != nil {
		t.Fatal(e)
	}
	defer listener.Close()
	fmt.Println("本机隔离管理端已就绪")
	t.Fatal(http.Serve(listener, s.routes()))
}
