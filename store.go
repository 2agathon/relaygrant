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
	"os"
	"path/filepath"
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

var locations = [2]string{"大阪", "洛杉矶"}

type Endpoint struct {
	Host, SNI, BaseURL, Token, Fingerprint string
	PortBase                               int
}
type Settings struct {
	GmailCredentialsFile                                                                                                 string
	Listen, Database, Admin, Pepper, PublicURL, MailHost, MailFrom, MailUser, MailPassword, RuleFile, RetirementEvidence string
	Nodes                                                                                                                [2]Endpoint
	Slots                                                                                                                int
}
type Grant struct {
	ID, Kind, Note, Holder, Invite, LastOp                  string
	Start, End, InviteEnd, BackupEnd, Changed, RecoverAfter int64
	Rev, Version, Slot, OsakaRevision, PublishedVersion     int
	PublishedDigest                                         string
	Released                                                bool
	State                                                   string
	Keys, Links                                             [2]string
}
type Receipt struct {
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
	Seen int64
}
type Action struct {
	Op, ID, Request, Kind, Note string
	End                         int64
	Expected                    int
	Verified                    bool
}
type Service struct {
	db   *sql.DB
	cfg  Settings
	now  func() time.Time
	mail func(string, string) error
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
 CREATE TABLE IF NOT EXISTS receipts(node INTEGER,id TEXT,body BLOB NOT NULL, PRIMARY KEY(node,id));
 CREATE TABLE IF NOT EXISTS codes(email TEXT PRIMARY KEY,hash TEXT,expires INTEGER,attempts INTEGER,sent INTEGER);
 CREATE TABLE IF NOT EXISTS sessions(hash TEXT PRIMARY KEY,email TEXT NOT NULL,verified INTEGER,expires INTEGER);
 CREATE TABLE IF NOT EXISTS mailbudget(window INTEGER PRIMARY KEY, n INTEGER);
 `)
	if err != nil {
		db.Close()
		return nil, err
	}
	s := &Service{db: db, cfg: cfg, now: time.Now}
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
func expire(tx *sql.Tx, now int64) error {
	list, err := grants(tx)
	if err != nil {
		return err
	}
	for _, g := range list {
		if g.State == "active" && now >= g.End {
			g.State = "expired"
			g.OsakaRevision = 0
			g.Rev++
			g.Changed = now
			g.Keys = [2]string{}
			g.Links = [2]string{}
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
		if (a.Kind != "personal" && a.Kind != "share") || a.End <= now || a.End > now+10*365*86400 {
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
		g = Grant{ID: fmt.Sprintf("RG-%04d", serial), Kind: a.Kind, Note: a.Note, State: "active", Start: now, End: a.End, Rev: 1, Version: 1, Slot: slot}
		if a.Verified {
			if a.Kind != "share" {
				return g, errInvalid
			}
			g.Invite = randomToken()
			g.InviteEnd = min(a.End, now+86400)
		}
		g.newKeys(now)
	} else {
		g, err = loadGrant(tx, a.ID)
		if err != nil {
			return g, err
		}
		if a.Expected != g.Rev || g.State != "active" {
			return g, errConflict
		}
		switch a.Op {
		case "rotate":
			g.OsakaRevision = 0
			if g.Invite != "" && g.Holder == "" {
				g.Invite = randomToken()
				g.InviteEnd = min(g.End, now+86400)
			}
			g.Version++
			g.Rev++
			g.newKeys(now)
			g.RecoverAfter = s.now().UnixNano()
		case "revoke":
			g.OsakaRevision = 0
			g.State = "revoked"
			g.Rev++
			g.Keys = [2]string{}
			g.Links = [2]string{}
		case "extend":
			if a.End <= g.End || a.End > now+10*365*86400 {
				return g, errInvalid
			}
			g.OsakaRevision = 0
			g.End = a.End
			g.Rev++
		case "note":
			g.Note = a.Note
		case "backup":
			if g.Version != g.PublishedVersion {
				return g, errPending
			}
			if g.OsakaRevision == 0 {
				g.OsakaRevision = g.Rev
			}
			g.BackupEnd = min(g.End, now+int64(linkLife/time.Second))
			g.Links[losAngeles] = randomToken()
			g.Rev++
		default:
			return g, errInvalid
		}
	}
	g.Changed = now
	g.LastOp = a.Op
	if err = saveGrant(tx, g); err != nil {
		return g, err
	}
	_, err = tx.Exec("INSERT INTO requests VALUES(?,?,?)", a.Request, fp, g.ID)
	if err != nil {
		return g, err
	}
	return g, tx.Commit()
}
func (g Grant) nodeRev(n int) int {
	if n == osaka && g.OsakaRevision > 0 {
		return g.OsakaRevision
	}
	return g.Rev
}
func (g *Grant) newKeys(now int64) {
	for n := range g.Keys {
		g.Keys[n] = randomToken()
		g.Links[n] = randomToken()
	}
	g.BackupEnd = min(g.End, now+int64(linkLife/time.Second))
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
		if g.State != "active" || s.now().Unix() >= g.End {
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
