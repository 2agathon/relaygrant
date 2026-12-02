package main

import (
	"errors"
	"path/filepath"
	"testing"
	"time"
)

func TestReviewInviteRotationAndPortReuse(t *testing.T) {
	s, now := serviceTest(t)
	s.cfg.Slots = 1
	create := func() Action {
		return Action{Op: "create", Scope: []string{"osaka", "los-angeles"}, Kind: "share", End: now.Add(12 * 24 * time.Hour).Unix(), Request: randomToken(), Verified: true}
	}
	g := mustGrant(t, s, create())
	rotated := mustGrant(t, s, Action{Op: "rotate", ID: g.ID, Expected: g.Rev, Request: randomToken()})
	if _, err := s.claim(g.Invite, "old@example.invalid"); !errors.Is(err, errMissing) {
		t.Fatal("旧邀请可被领取")
	}
	if _, err := s.claim(rotated.Invite, "new@example.invalid"); err != nil {
		t.Fatal(err)
	}
	closed := mustGrant(t, s, Action{Op: "revoke", ID: g.ID, Expected: rotated.Rev, Request: randomToken()})
	for n := range s.cfg.Nodes {
		if _, err := s.change(create()); !errors.Is(err, errConflict) {
			t.Fatal("两地尚未确认便释放端口")
		}
		ep := s.cfg.Nodes[n]
		l := closed.Lines[ep.ID]
		if err := s.record(n, Receipt{ID: g.ID, NodeID: ep.ID, EdgeRev: closed.EdgeRev[roleIndex(ep.Role)], RetiredVersion: l.RetiredVersion, Rev: closed.Rev, Version: closed.Version, Sequence: now.UnixNano(), DisabledSaved: true, OldExited: true, PortReleased: true}); err != nil {
			t.Fatal(err)
		}
	}
	another := mustGrant(t, s, create())
	if another.ID == g.ID || another.Slot != g.Slot || another.Lines["osaka"].Key == g.Lines["osaka"].Key {
		t.Fatal("端口复用未隔离历史订阅")
	}
	snap, err := s.snapshot(osaka)
	if err != nil || len(snap.Decisions) != 1 || snap.Decisions[0].ID != another.ID {
		t.Fatal("已释放的记录仍争用新监听")
	}
}
func TestReviewLeaseAndLosAngelesRecovery(t *testing.T) {
	s, now := serviceTest(t)
	g := mustGrant(t, s, Action{Op: "create", Scope: []string{"osaka", "los-angeles"}, Kind: "personal", Request: randomToken(), End: now.Add(14 * 24 * time.Hour).Unix()})
	send := func(n int) {
		*now = now.Add(time.Millisecond)
		snap, e := s.snapshot(n)
		if e != nil {
			t.Fatal(e)
		}
		d := snap.Decisions[0]
		r := Receipt{ID: g.ID, NodeID: d.NodeID, EdgeRev: d.EdgeRev, RetiredVersion: d.RetiredVersion, Rev: d.Rev, Version: d.Version, Sequence: snap.Sequence, DisabledSaved: true, OldExited: true, PortReleased: true, NewReady: true}
		if d.Artifact != nil {
			r.Digest = d.Artifact.Digest
		}
		if e = s.record(n, r); e != nil {
			t.Fatal(e)
		}
	}
	send(0)
	send(1)
	send(0)
	send(1)
	who := Session{Email: s.cfg.Admin, Verified: now.UnixNano()}
	before, e := s.deliver(who, g.ID)
	if e != nil {
		t.Fatal(e)
	}
	// 规则文件短暂不可读时，两个节点仍可交付已经核实的本版文件。
	s.cfg.RuleFile = filepath.Join(t.TempDir(), "missing-rules")
	for i := range s.cfg.Nodes {
		snap, err := s.snapshot(i)
		if err != nil || snap.Decisions[0].Artifact == nil {
			t.Fatal("未保住已验证的入口", i, err)
		}
	}
	s.cfg.RuleFile = ""
	*now = now.Add(8 * 24 * time.Hour)
	if _, err := s.deliver(who, g.ID); !errors.Is(err, errPending) {
		t.Fatal("两地已过本地截止仍显示就绪")
	}
	send(1)
	g = mustGrant(t, s, Action{Op: "backup", ID: g.ID, Expected: g.Rev, Request: randomToken()})
	send(1)
	after, e := s.deliver(who, g.ID)
	if e != nil || after.Primary != "" || after.Backup == "" || after.Backup == before.Backup {
		t.Fatal("离线补发未成功", e)
	}
	g = mustGrant(t, s, Action{Op: "revoke", ID: g.ID, Expected: g.Rev, Request: randomToken()})
	tx, e := s.db.Begin()
	if e != nil {
		t.Fatal(e)
	}
	defer tx.Rollback()
	view, _, _, e := s.inspect(tx, g)
	if e != nil || view.Contained || view.Nodes[0].Execution != "已过本地停用时限，待节点确认" {
		t.Fatal("失联撤销状态错误", e)
	}
}

func TestKeepOriginalPublishersUntilConfirmed(t *testing.T) {
	s, now := serviceTest(t)
	g := mustGrant(t, s, Action{Op: "create", Kind: "share", Scope: []string{"osaka"}, End: now.Add(14 * 24 * time.Hour).Unix(), Request: randomToken()})
	cfg := s.cfg
	cfg.Nodes = append([]Endpoint(nil), cfg.Nodes...)
	cfg.Nodes[0], cfg.Nodes[1] = cfg.Nodes[1], cfg.Nodes[0]
	reordered, err := openService(cfg)
	if err != nil {
		t.Fatal("排序改变了在用分享", err)
	}
	reordered.db.Close()
	cfg.Nodes[0].Role, cfg.Nodes[1].Role = cfg.Nodes[1].Role, cfg.Nodes[0].Role
	if _, err = openService(cfg); err == nil {
		t.Fatal("仍有发布义务时允许替换下载节点", g.ID)
	}
}
