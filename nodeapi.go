package main

import (
	"crypto/subtle"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"log"
	"net/http"
	"os"
	"strings"
	"time"
)

type Artifact struct {
	Mode                   string `json:",omitempty"`
	Token, Content, Digest string
	Until                  int64
}
type Decision struct {
	ID, State, Key, NodeID  string
	RetiredVersion, EdgeRev int
	Rev, Version, Port      int
	End, Verified           int64
	Artifact                *Artifact
	PreserveArtifact        bool `json:",omitempty"`
}
type Snapshot struct {
	Sequence  int64
	Decisions []Decision
}
type Status struct {
	Node, ID, Role       string
	Granted              bool
	Version              int
	LastPositive, StopAt int64
	Execution            string
	LastSeen             int64
	Online               *int
}
type Summary struct {
	TermMode                                       string
	ID, Kind, Note, State, LastOp                  string
	End, BackupEnd, InviteEnd                      int64
	Rev, Version                                   int
	Bound, Verified, Ready, Contained, BackupReady bool
	Nodes                                          []Status
	Scope                                          []string
	Complete, PrimaryReady, Isolated               bool
	BackupExpired                                  bool
}
type Delivery struct {
	TermMode                    string
	ID, Primary, Backup, Invite string
	Scope                       []string
	End, BackupEnd              int64
}

func (s *Service) config(g Grant) (string, error) {
	type proxy struct {
		Name        string `json:"name"`
		Type        string `json:"type"`
		Server      string `json:"server"`
		Port        int    `json:"port"`
		Password    string `json:"password"`
		SNI         string `json:"sni"`
		Fingerprint string `json:"fingerprint,omitempty"`
	}
	type group struct {
		Name    string   `json:"name"`
		Type    string   `json:"type"`
		Proxies []string `json:"proxies"`
	}
	type profile struct {
		Mode    string   `json:"mode"`
		Proxies []proxy  `json:"proxies"`
		Groups  []group  `json:"proxy-groups"`
		Rules   []string `json:"rules"`
	}
	rules := []string{"DOMAIN-SUFFIX,localhost,DIRECT", "IP-CIDR,127.0.0.0/8,DIRECT,no-resolve", "IP-CIDR,10.0.0.0/8,DIRECT,no-resolve", "IP-CIDR,172.16.0.0/12,DIRECT,no-resolve", "IP-CIDR,192.168.0.0/16,DIRECT,no-resolve", "IP-CIDR6,fc00::/7,DIRECT,no-resolve", "DOMAIN-SUFFIX,cn,国内服务", "GEOIP,CN,国内服务", "MATCH,线路选择"}
	if s.cfg.RuleFile != "" {
		b, e := os.ReadFile(s.cfg.RuleFile)
		if e != nil {
			return "", e
		}
		if e = json.Unmarshal(b, &rules); e != nil {
			return "", e
		}
		if len(rules) == 0 || !strings.HasPrefix(rules[len(rules)-1], "MATCH,") {
			return "", errInvalid
		}
	}
	p := profile{Mode: "rule", Rules: rules}
	// 已交付配置按分享保存的线路顺序排列；机房列表重排不改变已有文件。
	names := []string{}
	for _, id := range g.Order {
		ep, exists := s.node(id)
		if !exists {
			return "", errInvalid
		}
		line := g.Lines[ep.ID]
		if !line.Enabled {
			continue
		}
		names = append(names, ep.Name)
		p.Proxies = append(p.Proxies, proxy{ep.Name, "hysteria2", ep.Host, ep.PortBase + g.Slot, "subscriber:" + line.Key, ep.SNI, ep.Fingerprint})
	}
	p.Groups = []group{{"线路选择", "select", names}, {"固定出口", "select", names}, {"国内服务", "select", []string{"DIRECT", "线路选择"}}}
	b, e := json.MarshalIndent(p, "", "  ")
	return string(b), e
}
func (s *Service) artifact(g Grant, n int, content string) Artifact {
	until := g.End
	if n == losAngeles {
		until = g.BackupEnd
	}
	a := Artifact{Token: g.Links[n], Until: until, Content: content}
	a.Digest = digest([]byte(fmt.Sprintf("%s\n%d\n%s", a.Token, a.Until, content)))
	if g.longTerm() {
		a.Mode = "primary-lease"
		if n == losAngeles {
			a.Mode = "backup-fixed"
		}
		a.Digest = digest([]byte(fmt.Sprintf("open-v1/%s\n%s\n%d\n%s", a.Mode, a.Token, a.Until, content)))
	}
	return a
}
func receipt(tx *sql.Tx, id string, n string) (Observation, error) {
	var o Observation
	var b []byte
	err := tx.QueryRow("SELECT body FROM receipts WHERE node=? AND id=?", n, id).Scan(&b)
	if errors.Is(err, sql.ErrNoRows) {
		return o, nil
	}
	if err != nil {
		return o, err
	}
	err = json.Unmarshal(b, &o)
	return o, err
}
func executed(l Line, r Receipt) bool {
	return r.Rev == l.Rev && r.Version == l.Version && r.RetiredVersion == l.RetiredVersion &&
		!r.Failed && r.DisabledSaved && r.OldExited && r.PortReleased && (!l.Enabled || r.NewReady)
}
func (s *Service) inspect(tx *sql.Tx, g Grant) (Summary, [2]Artifact, bool, error) {
	sm := Summary{TermMode: g.TermMode, ID: g.ID, Kind: g.Kind, LastOp: g.LastOp, Note: g.Note, State: g.State, Rev: g.Rev, Version: g.Version, End: g.End, BackupEnd: g.BackupEnd, InviteEnd: g.InviteEnd,
		Verified: g.Invite != "", Bound: g.Holder != "", Scope: []string{}, Nodes: []Status{}, Isolated: true}
	var arts [2]Artifact
	targetReady, allExecuted := true, true
	content := ""
	if g.State == "active" {
		var compileErr error
		content, compileErr = s.config(g)
		if compileErr != nil && !s.ruleFault.Swap(true) {
			log.Print("分流规则不可读，仅使用已核实且修订相符的交付文件")
		} else if compileErr == nil && s.ruleFault.Swap(false) {
			log.Print("分流规则已恢复")
		}
	}
	now := s.now().Unix()
	sm.BackupExpired = now >= g.BackupEnd
	for _, id := range g.Order {
		if ep, ok := s.node(id); ok && g.Lines[id].Enabled {
			sm.Scope = append(sm.Scope, ep.Name)
		}
	}
	for _, ep := range s.cfg.Nodes {
		line, known := g.Lines[ep.ID]
		role := roleIndex(ep.Role)
		if !known && role < 0 {
			continue
		}
		r, e := receipt(tx, g.ID, ep.ID)
		if e != nil {
			return sm, arts, false, e
		}
		ok := known && executed(line, r.Receipt)
		status := Status{ID: ep.ID, Node: ep.Name, Role: ep.Role, Granted: line.Enabled, Version: line.Version, Execution: "待确认", LastSeen: r.Seen, LastPositive: r.LastPositive}
		if r.Checked > 0 {
			status.StopAt = g.limit(r.Checked + int64(grace/time.Second))
		}
		fresh := status.StopAt > now
		if known {
			allExecuted = allExecuted && ok
			if line.Enabled {
				targetReady = targetReady && ok && fresh
			}
			switch {
			case r.Failed && r.Rev == line.Rev && r.Version == line.Version:
				status.Execution = "执行失败"
			case ok && (!line.Enabled || fresh):
				status.Execution = "已确认"
			case status.StopAt > 0 && !fresh:
				status.Execution = "已过本地停用时限，待节点确认"
			}
			if ok && fresh && now-r.Seen < 30 {
				status.Online = r.Online
			}
			sm.Nodes = append(sm.Nodes, status)
		}
		if role < 0 {
			continue
		}
		if g.State == "active" && content != "" {
			arts[role] = s.artifact(g, role, content)
		} else if g.State == "active" && g.PublishedFor[role] == g.Version && g.PublishedAt[role] == g.EdgeRev[role] {
			old := g.PublishedFiles[role]
			if old.Content != "" && old.Token == g.Links[role] && old == s.artifact(g, role, old.Content) {
				arts[role] = old
			}
		}
		expected := arts[role].Digest
		isolated := !r.Failed && r.EdgeRev == g.EdgeRev[role] && r.Digest == expected && (g.State != "active" || expected != "")
		sm.Isolated = sm.Isolated && isolated
		available := isolated && expected != "" && (arts[role].Mode == "primary-lease" || now < arts[role].Until) && now < r.Seen+int64(grace/time.Second)
		if role == 0 {
			sm.PrimaryReady = available
		} else {
			sm.BackupReady = available
		}
	}
	// 已经发布并核实的同一文件，可在未过期的独立入口重新取回。
	published := g.PublishedVersion == g.Version && ((sm.PrimaryReady && g.PublishedDigest == digest([]byte(arts[0].Content))) || (sm.BackupReady && g.PublishedDigest == digest([]byte(arts[1].Content))))
	sm.Ready = g.State == "active" && len(sm.Scope) > 0 && (targetReady || published) && (sm.PrimaryReady || sm.BackupReady)
	sm.Contained = g.State != "active" && allExecuted && sm.Isolated
	sm.Complete = allExecuted && sm.Isolated
	return sm, arts, targetReady && len(sm.Scope) > 0, nil
}
func (s *Service) snapshot(n int) (Snapshot, error) { return s.snapshotFor(n, true) }
func (s *Service) snapshotFor(n int, supportsLong bool) (Snapshot, error) {
	tx, e := s.db.Begin()
	if e != nil {
		return Snapshot{}, e
	}
	defer tx.Rollback()
	now := s.now()
	if e = expire(tx, now.Unix()); e != nil {
		return Snapshot{}, e
	}
	list, e := grants(tx)
	if e != nil {
		return Snapshot{}, e
	}
	ep := s.cfg.Nodes[n]
	role := roleIndex(ep.Role)
	out := Snapshot{Sequence: now.UnixNano(), Decisions: []Decision{}}
	for _, g := range list {
		if g.Released || (g.longTerm() && g.State == "active" && !supportsLong) {
			continue
		}
		l, known := g.Lines[ep.ID]
		if !known && role < 0 {
			continue
		}
		d := Decision{ID: g.ID, NodeID: ep.ID, Port: ep.PortBase + g.Slot, End: g.End, Verified: now.Unix(), State: "edge", Rev: 1, Version: 1}
		if g.longTerm() {
			d.End = now.Add(grace).Unix()
		}
		if known {
			d.Rev, d.Version, d.RetiredVersion = l.Rev, l.Version, l.RetiredVersion
			d.State = "removed"
			if l.Enabled {
				d.State = "active"
				d.Key = l.Key
			}
		}
		if g.State != "active" {
			d.State = g.State
		}
		if role >= 0 {
			d.EdgeRev = g.EdgeRev[role]
			_, arts, ready, err := s.inspect(tx, g)
			if err != nil {
				return out, err
			}
			a := arts[role]
			if a.Content != "" && (ready || g.PublishedVersion == g.Version && g.PublishedDigest == digest([]byte(a.Content))) {
				d.Artifact = &a
			}
		}
		out.Decisions = append(out.Decisions, d)
	}
	return out, tx.Commit()
}
func (s *Service) record(n int, r Receipt) error {
	ep := s.cfg.Nodes[n]
	if r.NodeID != ep.ID {
		return errConflict
	}
	tx, e := s.db.Begin()
	if e != nil {
		return e
	}
	defer tx.Rollback()
	g, e := loadGrant(tx, r.ID)
	if e != nil {
		return e
	}
	l, known := g.Lines[ep.ID]
	role := roleIndex(ep.Role)
	if !known && role < 0 {
		return errConflict
	}
	if known && (r.Rev != l.Rev || r.Version != l.Version || r.RetiredVersion != l.RetiredVersion) {
		return errConflict
	}
	if role >= 0 && r.EdgeRev != g.EdgeRev[role] {
		return errConflict
	}
	if r.Sequence <= 0 || r.Sequence > s.now().Add(2*time.Second).UnixNano() {
		return errInvalid
	}
	old, e := receipt(tx, g.ID, ep.ID)
	if e != nil {
		return e
	}
	if r.Sequence <= old.Sequence {
		return nil
	}
	o := Observation{Receipt: r, Seen: time.Unix(0, r.Sequence).Unix(), Checked: old.Checked, LastPositive: old.LastPositive}
	if known && l.Enabled && executed(l, r) {
		o.Checked = o.Seen
		if r.Online != nil && *r.Online > 0 {
			o.LastPositive = o.Seen
		}
	}
	b, e := json.Marshal(o)
	if e != nil {
		return e
	}
	_, e = tx.Exec("INSERT INTO receipts VALUES(?,?,?) ON CONFLICT(node,id) DO UPDATE SET body=excluded.body", ep.ID, g.ID, b)
	if e != nil {
		return e
	}
	if !g.Released {
		sm, arts, _, e := s.inspect(tx, g)
		if e != nil {
			return e
		}
		if sm.Contained {
			g.Released = true
		}
		if sm.Ready && role >= 0 && arts[role].Content != "" && !r.Failed && r.Digest == arts[role].Digest {
			g.PublishedVersion = g.Version
			g.PublishedDigest = digest([]byte(arts[role].Content))
			g.PublishedFiles[role], g.PublishedAt[role], g.PublishedFor[role] = arts[role], g.EdgeRev[role], g.Version
		}
		if e = saveGrant(tx, g); e != nil {
			return e
		}
	}
	return tx.Commit()
}
func (s *Service) nodeAPI(w http.ResponseWriter, r *http.Request) {
	n := -1
	for i, ep := range s.cfg.Nodes {
		if subtle.ConstantTimeCompare([]byte("Bearer "+ep.Token), []byte(r.Header.Get("Authorization"))) == 1 {
			n = i
		}
	}
	if n < 0 {
		fail(w, errAccess)
		return
	}
	if r.Method == "GET" || r.Method == "POST" {
		boot, process := r.Header.Get("X-Relaygrant-Boot"), r.Header.Get("X-Relaygrant-Process")
		if len(boot) > 64 || len(process) > 32 {
			fail(w, errInvalid)
			return
		}
		now := s.now().Unix()
		_, err := s.db.Exec(`INSERT INTO node_activity(node,seen,boot,process,event,changed) VALUES(?,?,?,?,?,?)
          ON CONFLICT(node) DO UPDATE SET seen=MAX(seen,excluded.seen), boot=excluded.boot, process=excluded.process,
          event=CASE WHEN excluded.boot='' THEN '启动身份待核实' WHEN boot!=excluded.boot THEN '整机已重新启动' WHEN process!=excluded.process THEN '同步程序已重新启动' ELSE event END,
          changed=CASE WHEN boot!=excluded.boot OR process!=excluded.process THEN excluded.changed ELSE changed END`,
			s.cfg.Nodes[n].ID, now, boot, process, "首次同步", now)
		if err != nil {
			fail(w, err)
			return
		}
	}
	switch r.Method {
	case "GET":
		ep := s.cfg.Nodes[n]
		capable := r.Header.Get("X-Relaygrant-Term") == "open-v1/"+ep.Role
		if capable {
			s.longNodes.Store(ep.ID, s.now())
		} else {
			s.longNodes.Delete(ep.ID)
		}
		result, e := s.snapshotFor(n, capable)
		reply(w, result, e)
	case "POST":
		var reports []Receipt
		if e := decode(w, r, &reports); e != nil || len(reports) > s.cfg.Slots {
			fail(w, errInvalid)
			return
		}
		for _, v := range reports {
			if e := s.record(n, v); e != nil && !errors.Is(e, errConflict) {
				fail(w, e)
				return
			}
		}
		reply(w, true, nil)
	default:
		w.WriteHeader(405)
	}
}
