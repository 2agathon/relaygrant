package main

import (
	"crypto/subtle"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"os"
	"strings"
	"time"
)

type Artifact struct {
	Token, Content, Digest string
	Until                  int64
}
type Decision struct {
	ID, State, Key     string
	Rev, Version, Port int
	End, Verified      int64
	Artifact           *Artifact
	PreserveArtifact   bool `json:",omitempty"`
}
type Snapshot struct {
	Sequence  int64
	Decisions []Decision
}
type Status struct {
	Node      string
	Execution string
	LastSeen  int64
	Online    *int
}
type Summary struct {
	ID, Kind, Note, State, LastOp                  string
	End, BackupEnd, InviteEnd                      int64
	Rev, Version                                   int
	Bound, Verified, Ready, Contained, BackupReady bool
	Nodes                                          [2]Status
}
type Delivery struct {
	ID, Primary, Backup, Invite string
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
	p := profile{Mode: "rule", Rules: rules, Groups: []group{{"线路选择", "select", locations[:]}, {"固定出口", "select", locations[:]}, {"国内服务", "select", []string{"DIRECT", "线路选择"}}}}
	for n, ep := range s.cfg.Nodes {
		p.Proxies = append(p.Proxies, proxy{locations[n], "hysteria2", ep.Host, ep.PortBase + g.Slot, g.Keys[n], ep.SNI, ep.Fingerprint})
	}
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
	return a
}
func receipt(tx *sql.Tx, id string, n int) (Observation, error) {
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
func executed(g Grant, n int, r Receipt) bool {
	return r.Rev == g.nodeRev(n) && r.Version == g.Version && !r.Failed && r.DisabledSaved && r.OldExited && r.PortReleased && (g.State != "active" || r.NewReady)
}
func (s *Service) inspect(tx *sql.Tx, g Grant) (Summary, [2]Artifact, bool, error) {
	sm := Summary{ID: g.ID, LastOp: g.LastOp, Note: g.Note, Kind: g.Kind, State: g.State, Rev: g.Rev, Version: g.Version, End: g.End, BackupEnd: g.BackupEnd, InviteEnd: g.InviteEnd, Verified: g.Invite != "", Bound: g.Holder != ""}
	var arts [2]Artifact
	both, published := true, true
	var content string
	if g.State == "active" {
		content, _ = s.config(g)
	}
	freshBoth := true
	now := s.now().Unix()
	for n := range locations {
		r, e := receipt(tx, g.ID, n)
		if e != nil {
			return sm, arts, false, e
		}
		ok := executed(g, n, r.Receipt)
		within := r.Seen > 0 && now < min(g.End, r.Seen+int64(grace/time.Second))
		freshBoth = freshBoth && within
		both = both && ok
		status := Status{Node: locations[n], Execution: "待确认", LastSeen: r.Seen}
		if r.Rev == g.nodeRev(n) && r.Version == g.Version && r.Failed {
			status.Execution = "执行失败"
		}
		if ok {
			status.Execution = "已确认"
		}
		if !within && r.Seen > 0 && (!ok || g.State == "active") && !r.Failed {
			status.Execution = "已过本地停用时限，待节点确认"
		}
		if ok && now-r.Seen < 30 && within {
			status.Online = r.Online
		}
		sm.Nodes[n] = status
		if g.State == "active" {
			if content != "" {
				arts[n] = s.artifact(g, n, content)
			}
			matches := content != "" && arts[n].Digest == r.Digest
			published = published && matches
			if n == losAngeles {
				sm.BackupReady = ok && within && matches && g.PublishedVersion == g.Version && g.PublishedDigest == digest([]byte(content))
			}
		} else {
			published = published && r.Digest == ""
		}
	}
	sm.Ready = g.State == "active" && s.now().Unix() < g.End && both && published && freshBoth
	sm.Contained = g.State != "active" && both && published
	return sm, arts, both, nil
}
func (s *Service) snapshot(n int) (Snapshot, error) {
	tx, err := s.db.Begin()
	if err != nil {
		return Snapshot{}, err
	}
	defer tx.Rollback()
	now := s.now()
	if err = expire(tx, now.Unix()); err != nil {
		return Snapshot{}, err
	}
	list, err := grants(tx)
	if err != nil {
		return Snapshot{}, err
	}
	out := Snapshot{Sequence: now.UnixNano(), Decisions: []Decision{}}
	for _, g := range list {
		if g.Released {
			continue
		}
		_, art, both, e := s.inspect(tx, g)
		if e != nil {
			return out, e
		}
		d := Decision{ID: g.ID, State: g.State, Rev: g.nodeRev(n), Version: g.Version, Key: g.Keys[n], Port: s.cfg.Nodes[n].PortBase + g.Slot, End: g.End, Verified: now.Unix()}
		if g.State == "active" {
			a := art[n]
			switch {
			case a.Content == "":
				d.PreserveArtifact = true
			case both || (n == losAngeles && g.OsakaRevision != 0 && g.PublishedVersion == g.Version && g.PublishedDigest == digest([]byte(a.Content))):
				d.Artifact = &a
			}
		}
		out.Decisions = append(out.Decisions, d)
	}
	return out, tx.Commit()
}
func (s *Service) record(n int, r Receipt) error {
	tx, e := s.db.Begin()
	if e != nil {
		return e
	}
	defer tx.Rollback()
	g, e := loadGrant(tx, r.ID)
	if e != nil {
		return e
	}
	if r.Rev != g.nodeRev(n) || r.Version != g.Version {
		return errConflict
	}
	old, e := receipt(tx, g.ID, n)
	if e != nil {
		return e
	}
	if r.Sequence <= 0 || r.Sequence > s.now().Add(2*time.Second).UnixNano() {
		return errInvalid
	}
	if r.Sequence <= old.Sequence {
		return nil
	}
	// 延迟的观测只代表采样时刻，不刷新当前在线状态。
	o := Observation{Receipt: r, Seen: time.Unix(0, r.Sequence).Unix()}
	b, e := json.Marshal(o)
	if e != nil {
		return e
	}
	_, e = tx.Exec("INSERT INTO receipts VALUES(?,?,?) ON CONFLICT(node,id) DO UPDATE SET body=excluded.body", n, g.ID, b)
	if e != nil {
		return e
	}
	if !g.Released {
		sm, art, _, err := s.inspect(tx, g)
		if err != nil {
			return err
		}
		if sm.Contained {
			g.Released = true
			if err = saveGrant(tx, g); err != nil {
				return err
			}
		}
		if sm.Ready {
			hash := digest([]byte(art[n].Content))
			if g.PublishedVersion != g.Version || g.PublishedDigest != hash {
				g.PublishedVersion = g.Version
				g.PublishedDigest = hash
				if err = saveGrant(tx, g); err != nil {
					return err
				}
			}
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
	switch r.Method {
	case "GET":
		result, e := s.snapshot(n)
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
