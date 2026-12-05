package main

import (
	"crypto/rand"
	"crypto/sha256"
	"database/sql"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"log"
	"os"
	"path/filepath"
	"slices"
	"sync"
	"sync/atomic"
	"time"

	_ "modernc.org/sqlite"
)

var (
	errInvalid  = errors.New("请求参数无效")
	errAccess   = errors.New("此操作需要独立身份验证")
	errMissing  = errors.New("记录不存在")
	errConflict = errors.New("记录已改变，请刷新后重试")
	errPending  = errors.New("两地执行或配置发布尚待确认")
)

const grace = 48 * time.Hour
const linkLife = 7 * 24 * time.Hour
const (
	osaka      = 0
	losAngeles = 1
)

type Endpoint struct {
	ID, Name, Role, Host, SNI, BaseURL, Token, Fingerprint string
	PortBase                                               int
}
type Settings struct {
	EnableLongShares                                                                                                     bool
	GmailCredentialsFile                                                                                                 string
	Listen, Database, Admin, Pepper, PublicURL, MailHost, MailFrom, MailUser, MailPassword, RuleFile, RetirementEvidence string
	Nodes                                                                                                                []Endpoint
	Slots                                                                                                                int
}
type Grant struct {
	TermMode                                           string `json:",omitempty"`
	ID, Kind, Note, Holder, Invite, LastOp             string
	End                                                int64 `json:",omitempty"`
	Start, InviteEnd, BackupEnd, Changed, RecoverAfter int64
	Rev, Version, Slot, PublishedVersion               int
	PublishedDigest                                    string
	PublishedFiles                                     [2]Artifact
	PublishedAt, PublishedFor                          [2]int
	IssuedBy                                           [2]string
	Released                                           bool
	State                                              string
	Links                                              [2]string
	Order                                              []string
	Lines                                              map[string]Line
	EdgeRev                                            [2]int
}
type Line struct {
	Enabled                      bool
	Key                          string
	Rev, Version, RetiredVersion int
}

type Receipt struct {
	NodeID                                           string
	RetiredVersion, EdgeRev                          int
	ID                                               string
	Rev, Version                                     int
	Sequence                                         int64
	DisabledSaved, OldExited, PortReleased, NewReady bool
	Failed                                           bool
	Online                                           *int
	Digest                                           string
}
type Observation struct {
	Receipt
	Seen, Checked, LastPositive int64
}
type Action struct {
	TermMode                    string `json:",omitempty"`
	Op, ID, Request, Kind, Note string
	End                         int64
	Scope                       []string
	Node, Edge                  string
	Expected                    int
	Verified                    bool
}
type Service struct {
	longNodes sync.Map
	ruleFault atomic.Bool
	db        *sql.DB
	cfg       Settings
	now       func() time.Time
	mail      func(string, string) error
}

func randomToken() string {
	var b [32]byte
	rand.Read(b[:])
	return base64.RawURLEncoding.EncodeToString(b[:])
}
func digest(b []byte) string { h := sha256.Sum256(b); return hex.EncodeToString(h[:]) }

func openService(cfg Settings) (*Service, error) {
	if err := os.MkdirAll(filepath.Dir(cfg.Database), 0700); err != nil {
		return nil, err
	}
	f, err := os.OpenFile(cfg.Database, os.O_CREATE|os.O_RDWR, 0600)
	if err != nil {
		return nil, err
	}
	if err = f.Close(); err != nil {
		return nil, err
	}
	db, err := sql.Open("sqlite", cfg.Database)
	if err != nil {
		return nil, err
	}
	db.SetMaxOpenConns(1)
	_, err = db.Exec(`PRAGMA journal_mode=WAL; PRAGMA synchronous=FULL;
 CREATE TABLE IF NOT EXISTS grants(id TEXT PRIMARY KEY, slot INTEGER UNIQUE NOT NULL, body BLOB NOT NULL);
 CREATE TABLE IF NOT EXISTS grant_numbers(singleton INTEGER PRIMARY KEY CHECK(singleton=1), last_id INTEGER NOT NULL);
 INSERT INTO grant_numbers(singleton,last_id)
 SELECT 1,COALESCE(MAX(CAST(substr(id,4) AS INTEGER)),0) FROM grants WHERE 1
 ON CONFLICT(singleton) DO UPDATE SET last_id=MAX(last_id,excluded.last_id);
 CREATE TABLE IF NOT EXISTS requests(k TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, grantid TEXT NOT NULL);
 CREATE TABLE IF NOT EXISTS receipts(node TEXT NOT NULL,id TEXT NOT NULL,body BLOB NOT NULL, PRIMARY KEY(node,id));
 CREATE TABLE IF NOT EXISTS node_activity(node TEXT PRIMARY KEY, seen INTEGER NOT NULL, boot TEXT NOT NULL, process TEXT NOT NULL, event TEXT NOT NULL, changed INTEGER NOT NULL);
 CREATE TABLE IF NOT EXISTS codes(email TEXT PRIMARY KEY,hash TEXT,expires INTEGER,attempts INTEGER,sent INTEGER);
 CREATE TABLE IF NOT EXISTS sessions(hash TEXT PRIMARY KEY,email TEXT NOT NULL,verified INTEGER,expires INTEGER);
 CREATE TABLE IF NOT EXISTS mailbudget(window INTEGER PRIMARY KEY, n INTEGER);
 `)
	if err != nil {
		db.Close()
		return nil, err
	}
	s := &Service{db: db, cfg: cfg, now: time.Now}
	tx, err := db.Begin()
	if err == nil {
		var existing []Grant
		existing, err = grants(tx)
		for _, g := range existing {
			if g.Released {
				continue
			}
			if len(g.Lines) == 0 {
				err = errors.New("已有订阅缺少节点身份，请核对数据库路径")
				break
			}
			for id := range g.Lines {
				if _, ok := s.node(id); !ok {
					err = errors.New("已有订阅仍引用配置中缺少的节点")
					break
				}
			}
			for _, ep := range cfg.Nodes {
				if role := roleIndex(ep.Role); role >= 0 && g.IssuedBy[role] != ep.ID {
					err = errors.New("现有订阅仍依赖原下载节点，请先完成入口隔离")
					break
				}
			}
			if err != nil {
				break
			}
		}
		tx.Rollback()
	}
	if err != nil {
		db.Close()
		return nil, err
	}
	s.mail = s.sendMail
	if cfg.GmailCredentialsFile != "" {
		sender, err := openGmailSender(cfg)
		if err != nil {
			db.Close()
			return nil, err
		}
		s.mail = sender.send
	}
	return s, nil
}

// 单条期限字段损坏时仍保留节点身份与修订，以便撤销该条授权。
func (g *Grant) UnmarshalJSON(b []byte) error {
	type body Grant
	var w struct {
		*body
		TermMode json.RawMessage
		End      json.RawMessage
	}
	*g = Grant{}
	w.body = (*body)(g)
	if err := json.Unmarshal(b, &w); err != nil {
		return err
	}
	valid := true
	if w.TermMode != nil {
		valid = json.Unmarshal(w.TermMode, &g.TermMode) == nil && (g.TermMode == "open" || g.TermMode == "fixed")
	}
	if g.TermMode == "open" {
		valid = valid && g.Kind == "share" && w.End == nil
	} else {
		valid = valid && json.Unmarshal(w.End, &g.End) == nil && g.End > 0
	}
	if !valid {
		g.TermMode = "invalid"
		g.End = 0
	}
	return nil
}
func loadGrant(tx *sql.Tx, id string) (Grant, error) {
	var b []byte
	var g Grant
	err := tx.QueryRow("SELECT body FROM grants WHERE id=?", id).Scan(&b)
	if errors.Is(err, sql.ErrNoRows) {
		return g, errMissing
	}
	if err != nil {
		return g, err
	}
	err = json.Unmarshal(b, &g)
	return g, err
}
func saveGrant(tx *sql.Tx, g Grant) error {
	b, err := json.Marshal(g)
	if err != nil {
		return err
	}
	slot := g.Slot
	if g.Released {
		var serial int
		if _, err = fmt.Sscanf(g.ID, "RG-%d", &serial); err != nil {
			return err
		}
		slot = -serial
	}
	_, err = tx.Exec("INSERT INTO grants VALUES(?,?,?) ON CONFLICT(id) DO UPDATE SET slot=excluded.slot,body=excluded.body", g.ID, slot, b)
	return err
}
func grants(tx *sql.Tx) ([]Grant, error) {
	rows, err := tx.Query("SELECT body FROM grants ORDER BY slot")
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	out := []Grant{}
	for rows.Next() {
		var b []byte
		var g Grant
		if err = rows.Scan(&b); err != nil {
			return nil, err
		}
		if err = json.Unmarshal(b, &g); err != nil {
			return nil, err
		}
		out = append(out, g)
	}
	return out, rows.Err()
}
func (g Grant) longTerm() bool { return g.Kind == "share" && g.TermMode == "open" && g.End == 0 }
func (g Grant) validAt(now int64) bool {
	return g.longTerm() || ((g.TermMode == "" || g.TermMode == "fixed") && g.End > now)
}
func (g Grant) limit(until int64) int64 {
	if g.longTerm() {
		return until
	}
	return min(g.End, until)
}

func (s *Service) canCreateLong(scope []string) bool {
	if !s.cfg.EnableLongShares {
		return false
	}
	for _, ep := range s.cfg.Nodes {
		if ep.Role == "" && !slices.Contains(scope, ep.ID) {
			continue
		}
		t, ok := s.longNodes.Load(ep.ID)
		if !ok || s.now().Sub(t.(time.Time)) > 30*time.Second {
			return false
		}
	}
	return true
}

func expire(tx *sql.Tx, now int64) error {
	list, err := grants(tx)
	if err != nil {
		return err
	}
	for _, g := range list {
		if g.State == "active" && !g.validAt(now) {
			if g.TermMode == "invalid" {
				log.Printf("订阅期限字段异常，已停止授权：%s", g.ID)
			}
			g.disable("expired", now)
			if err = saveGrant(tx, g); err != nil {
				return err
			}
		}
	}
	return nil
}
func (s *Service) change(a Action) (Grant, error) {
	var g Grant
	if len(a.Request) < 12 || len(a.Request) > 128 || len(a.Note) > 500 {
		return g, errInvalid
	}
	tx, err := s.db.Begin()
	if err != nil {
		return g, err
	}
	defer tx.Rollback()
	now := s.now().Unix()
	if err = expire(tx, now); err != nil {
		return g, err
	}
	if a.TermMode != "" && (a.Op != "create" || (a.TermMode != "open" && a.TermMode != "fixed")) {
		return g, errInvalid
	}
	if a.TermMode == "fixed" {
		a.TermMode = ""
	}
	raw, _ := json.Marshal(a)
	fp := digest(raw)
	var prior, id string
	err = tx.QueryRow("SELECT fingerprint,grantid FROM requests WHERE k=?", a.Request).Scan(&prior, &id)
	if err == nil {
		if fp != prior {
			return g, errConflict
		}
		g, err = loadGrant(tx, id)
		if err != nil {
			return g, err
		}
		return g, tx.Commit()
	}
	if !errors.Is(err, sql.ErrNoRows) {
		return g, err
	}
	if a.Op == "create" {
		if a.TermMode == "open" {
			if a.Kind != "share" || a.End != 0 {
				return g, errInvalid
			}
			if !s.canCreateLong(a.Scope) {
				return g, errPending
			}
		} else if (a.Kind != "personal" && a.Kind != "share") || a.End <= now || a.End > now+10*365*86400 {
			return g, errInvalid
		}
		list, e := grants(tx)
		if e != nil {
			return g, e
		}
		used := make(map[int]bool)
		for _, old := range list {
			if !old.Released {
				used[old.Slot] = true
			}
		}
		slot := 0
		for slot < s.cfg.Slots && used[slot] {
			slot++
		}
		if slot == s.cfg.Slots {
			return g, fmt.Errorf("%w：预留端口已用尽", errConflict)
		}
		if a.Kind == "personal" {
			for _, old := range list {
				if old.Kind == "personal" && old.State == "active" {
					return g, errConflict
				}
			}
		}
		// 报失编号与节点端口分开分配。清理历史记录后，旧编号仍不能指向另一份授权。
		var serial int
		err = tx.QueryRow("UPDATE grant_numbers SET last_id=last_id+1 WHERE singleton=1 AND last_id<99999999 RETURNING last_id").Scan(&serial)
		if errors.Is(err, sql.ErrNoRows) {
			return g, fmt.Errorf("%w：订阅编号已用尽", errConflict)
		}
		if err != nil {
			return g, err
		}
		g = Grant{TermMode: a.TermMode, ID: fmt.Sprintf("RG-%04d", serial), Kind: a.Kind, Note: a.Note, State: "active", Start: now, End: a.End, Rev: 1, Version: 1, Slot: slot}
		if a.Verified {
			if a.Kind != "share" {
				return g, errInvalid
			}
			g.Invite = randomToken()
			g.InviteEnd = g.limit(now + 86400)
		}
		g.Lines = make(map[string]Line)
		if len(a.Scope) == 0 {
			return g, errInvalid
		}
		for _, id := range a.Scope {
			if _, ok := s.node(id); !ok || g.Lines[id].Enabled {
				return g, errInvalid
			}
			g.enable(id)
			g.Order = append(g.Order, id)
		}
		g.issueLinks(now)
		for _, ep := range s.cfg.Nodes {
			if role := roleIndex(ep.Role); role >= 0 {
				g.IssuedBy[role] = ep.ID
			}
		}
	} else {
		g, err = loadGrant(tx, a.ID)
		if err != nil {
			return g, err
		}
		if a.Expected != g.Rev || g.State != "active" {
			return g, errConflict
		}
		switch a.Op {
		case "scope":
			if err = s.updateScope(tx, &g, a.Scope, now); err != nil {
				return g, err
			}
		case "rotate":
			targets := a.Scope
			if a.Node != "" {
				if len(targets) > 0 {
					return g, errInvalid
				}
				targets = []string{a.Node}
			}
			specific := len(targets) > 0
			chosen := map[string]bool{}
			for _, id := range targets {
				if chosen[id] || !g.Lines[id].Enabled {
					return g, errInvalid
				}
				chosen[id] = true
			}
			g.Rev++
			for id, line := range g.Lines {
				if line.Enabled && (!specific || chosen[id]) {
					g.enable(id)
				}
			}
			g.reissue(now, s.now().UnixNano())
		case "revoke":
			g.disable("revoked", now)
		case "extend":
			if g.longTerm() || a.End <= g.End || a.End > now+10*365*86400 {
				return g, errInvalid
			}
			g.End = a.End
			g.Rev++
			for id, line := range g.Lines {
				if line.Enabled {
					line.Rev = g.Rev
					g.Lines[id] = line
				}
			}
			for i := range g.EdgeRev {
				g.EdgeRev[i] = g.Rev
			}
		case "note":
			g.Note = a.Note
			g.Rev++
		case "backup", "replace-link":
			role := 1
			if a.Op == "replace-link" {
				g.RecoverAfter = s.now().UnixNano()
				switch a.Edge {
				case "primary":
					role = 0
				case "backup":
					role = 1
				default:
					return g, errInvalid
				}
			}
			if role == 1 {
				g.BackupEnd = g.limit(now + int64(linkLife/time.Second))
			}
			g.Rev++
			g.Links[role] = randomToken()
			g.EdgeRev[role] = g.Rev
		default:
			return g, errInvalid
		}
	}
	g.Changed = now
	g.LastOp = a.Op
	for i := range g.PublishedFiles {
		if g.PublishedAt[i] != g.EdgeRev[i] || g.State != "active" {
			g.PublishedFiles[i] = Artifact{}
		}
	}
	if err = saveGrant(tx, g); err != nil {
		return g, err
	}
	_, err = tx.Exec("INSERT INTO requests VALUES(?,?,?)", a.Request, fp, g.ID)
	if err != nil {
		return g, err
	}
	return g, tx.Commit()
}
func (s *Service) node(id string) (Endpoint, bool) {
	for _, ep := range s.cfg.Nodes {
		if ep.ID == id {
			return ep, true
		}
	}
	return Endpoint{}, false
}
func roleIndex(role string) int {
	switch role {
	case "primary":
		return 0
	case "backup":
		return 1
	}
	return -1
}
func (g *Grant) enable(id string) {
	old := g.Lines[id]
	g.Lines[id] = Line{Enabled: true, Key: randomToken(), Rev: g.Rev,
		Version: old.Version + 1, RetiredVersion: old.Version}
}
func (g *Grant) issueLinks(now int64) {
	g.Links = [2]string{randomToken(), randomToken()}
	g.EdgeRev = [2]int{g.Rev, g.Rev}
	g.BackupEnd = g.limit(now + int64(linkLife/time.Second))
}
func (g *Grant) reissue(now, verifiedAfter int64) {
	g.Version++
	g.issueLinks(now)
	g.RecoverAfter = verifiedAfter
	if g.Invite != "" && g.Holder == "" {
		g.Invite = randomToken()
		g.InviteEnd = g.limit(now + 86400)
	}
}
func (g *Grant) remove(id string) {
	line := g.Lines[id]
	line.Enabled = false
	line.Key = ""
	line.Rev = g.Rev
	line.RetiredVersion = line.Version
	g.Lines[id] = line
}
func (g *Grant) disable(state string, now int64) {
	g.State = state
	g.Rev++
	g.Changed = now
	g.Links = [2]string{}
	g.EdgeRev = [2]int{g.Rev, g.Rev}
	for id, line := range g.Lines {
		if line.Enabled {
			g.remove(id)
		}
	}
}
func (s *Service) updateScope(tx *sql.Tx, g *Grant, ids []string, now int64) error {
	if len(ids) == 0 {
		return errInvalid
	}
	wanted := make(map[string]bool, len(ids))
	for _, id := range ids {
		if _, ok := s.node(id); !ok || wanted[id] {
			return errInvalid
		}
		wanted[id] = true
	}
	added, removed := false, false
	for _, id := range ids {
		old, known := g.Lines[id]
		if old.Enabled {
			continue
		}
		added = true
		if g.longTerm() {
			t, capable := s.longNodes.Load(id)
			if !capable || s.now().Sub(t.(time.Time)) > 30*time.Second {
				return errPending
			}
		}
		if known {
			status, _, _, e := s.inspect(tx, *g)
			if e != nil {
				return e
			}
			if !status.Isolated {
				return errPending
			}
			r, e := receipt(tx, g.ID, id)
			if e != nil {
				return e
			}
			if !executed(old, r.Receipt) {
				return errPending
			}
		}
	}
	for id, line := range g.Lines {
		if line.Enabled && !wanted[id] {
			removed = true
		}
	}
	if !added && !removed {
		return errInvalid
	}
	g.Rev++
	for id, line := range g.Lines {
		if line.Enabled && !wanted[id] {
			g.remove(id)
		}
	}
	for _, id := range ids {
		if !g.Lines[id].Enabled {
			g.enable(id)
		}
	}
	// 保留已交付配置中的顺序，新增加的线路按这次明确选择的先后追加。
	order := make([]string, 0, len(ids))
	for _, id := range g.Order {
		if wanted[id] {
			order = append(order, id)
		}
	}
	for _, id := range ids {
		if !slices.Contains(order, id) {
			order = append(order, id)
		}
	}
	g.Order = order
	if added {
		g.reissue(now, s.now().UnixNano())
	} else {
		g.EdgeRev = [2]int{g.Rev, g.Rev}
	}
	return nil
}
func (s *Service) claim(invite, email string) (string, error) {
	if invite == "" || email == "" {
		return "", errAccess
	}
	tx, err := s.db.Begin()
	if err != nil {
		return "", err
	}
	defer tx.Rollback()
	list, err := grants(tx)
	if err != nil {
		return "", err
	}
	for _, g := range list {
		if g.Invite != invite {
			continue
		}
		if g.State != "active" || !g.validAt(s.now().Unix()) {
			return "", errMissing
		}
		if g.Holder == email {
			return g.ID, nil
		}
		if g.Holder != "" {
			return "", errConflict
		}
		if s.now().Unix() >= g.InviteEnd {
			return "", errMissing
		}
		g.Holder = email
		if err = saveGrant(tx, g); err != nil {
			return "", err
		}
		return g.ID, tx.Commit()
	}
	return "", errMissing
}
