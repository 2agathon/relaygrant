package main

import (
	"crypto/hmac"
	"crypto/rand"
	"crypto/sha256"
	"crypto/subtle"
	"crypto/tls"
	"database/sql"
	"encoding/hex"
	"errors"
	"fmt"
	"math/big"
	"net"
	"net/mail"
	"net/smtp"
	"strings"
	"time"
)

type Session struct {
	Email    string
	Verified int64
}

func emailAddress(input string) (string, error) {
	address := strings.ToLower(strings.TrimSpace(input))
	parsed, e := mail.ParseAddress(address)
	if e != nil || len(address) > 254 || address != parsed.Address || strings.ContainsAny(address, "\r\n") {
		return "", errInvalid
	}
	return address, nil
}
func (s *Service) mac(email, code string) string {
	h := hmac.New(sha256.New, []byte(s.cfg.Pepper))
	h.Write([]byte(email + "\x00" + code))
	return hex.EncodeToString(h.Sum(nil))
}
func (s *Service) issue(input, invite, id string) error {
	email, e := emailAddress(input)
	if e != nil {
		return e
	}
	tx, e := s.db.Begin()
	if e != nil {
		return e
	}
	defer tx.Rollback()
	now := s.now().Unix()
	allowed := email == s.cfg.Admin
	if !allowed {
		list, e := grants(tx)
		if e != nil {
			return e
		}
		for _, g := range list {
			if g.State != "active" || !g.validAt(now) {
				continue
			}
			claiming := invite != "" && g.Invite == invite && (g.Holder == email || (g.Holder == "" && g.InviteEnd > now))
			recovering := g.ID == id && g.Holder == email
			known := invite == "" && id == "" && g.Holder == email
			if claiming || recovering || known {
				allowed = true
				break
			}
		}
	}
	if !allowed {
		return nil
	}
	var sent int64
	e = tx.QueryRow("SELECT sent FROM codes WHERE email=?", email).Scan(&sent)
	if e != nil && !errors.Is(e, sql.ErrNoRows) {
		return e
	}
	if now-sent < 60 {
		return fmt.Errorf("%w：请稍后再发送", errConflict)
	}
	window := now / 3600
	if _, e = tx.Exec("DELETE FROM mailbudget WHERE window<?", window); e != nil {
		return e
	}
	if _, e = tx.Exec("INSERT INTO mailbudget VALUES(?,1) ON CONFLICT(window) DO UPDATE SET n=n+1", window); e != nil {
		return e
	}
	var count int
	if e = tx.QueryRow("SELECT n FROM mailbudget WHERE window=?", window).Scan(&count); e != nil {
		return e
	}
	if count > 60 {
		return errConflict
	}
	num, e := rand.Int(rand.Reader, big.NewInt(1000000))
	if e != nil {
		return e
	}
	code := fmt.Sprintf("%06d", num.Int64())
	_, e = tx.Exec("INSERT INTO codes VALUES(?,?,?,0,?) ON CONFLICT(email) DO UPDATE SET hash=excluded.hash,expires=excluded.expires,attempts=0,sent=excluded.sent", email, s.mac(email, code), now+600, now)
	if e != nil {
		return e
	}
	if e = tx.Commit(); e != nil {
		return e
	}
	if e = s.mail(email, code); e != nil {
		_, _ = s.db.Exec("DELETE FROM codes WHERE email=? AND hash=?", email, s.mac(email, code))
		return errors.New("邮件暂未发出")
	}
	return nil
}
func (s *Service) login(input, code string) (string, error) {
	email, e := emailAddress(input)
	if e != nil {
		return "", e
	}
	tx, e := s.db.Begin()
	if e != nil {
		return "", e
	}
	defer tx.Rollback()
	var hash string
	var end int64
	var attempts int
	e = tx.QueryRow("SELECT hash,expires,attempts FROM codes WHERE email=?", email).Scan(&hash, &end, &attempts)
	if errors.Is(e, sql.ErrNoRows) {
		return "", errAccess
	}
	if e != nil {
		return "", e
	}
	now := s.now()
	if end <= now.Unix() || attempts >= 5 {
		return "", errAccess
	}
	if subtle.ConstantTimeCompare([]byte(hash), []byte(s.mac(email, code))) != 1 {
		if _, e = tx.Exec("UPDATE codes SET attempts=attempts+1 WHERE email=?", email); e != nil {
			return "", e
		}
		if e = tx.Commit(); e != nil {
			return "", e
		}
		return "", errAccess
	}
	if _, e = tx.Exec("DELETE FROM codes WHERE email=?", email); e != nil {
		return "", e
	}
	if _, e = tx.Exec("DELETE FROM sessions WHERE expires<=?", now.Unix()); e != nil {
		return "", e
	}
	token := randomToken()
	_, e = tx.Exec("INSERT INTO sessions VALUES(?,?,?,?)", digest([]byte(token)), email, now.UnixNano(), now.Add(8*time.Hour).Unix())
	if e != nil {
		return "", e
	}
	return token, tx.Commit()
}
func (s *Service) session(token string) (Session, error) {
	var v Session
	e := s.db.QueryRow("SELECT email,verified FROM sessions WHERE hash=? AND expires>?", digest([]byte(token)), s.now().Unix()).Scan(&v.Email, &v.Verified)
	if errors.Is(e, sql.ErrNoRows) {
		e = errAccess
	}
	return v, e
}
func (s *Service) sendMail(to, code string) error {
	host, _, e := net.SplitHostPort(s.cfg.MailHost)
	if e != nil {
		return e
	}
	conn, e := net.DialTimeout("tcp", s.cfg.MailHost, 8*time.Second)
	if e != nil {
		return e
	}
	defer conn.Close()
	if e = conn.SetDeadline(time.Now().Add(12 * time.Second)); e != nil {
		return e
	}
	c, e := smtp.NewClient(conn, host)
	if e != nil {
		return e
	}
	defer c.Close()
	if e = c.StartTLS(&tls.Config{ServerName: host, MinVersion: tls.VersionTLS12}); e != nil {
		return e
	}
	if s.cfg.MailUser != "" {
		if e = c.Auth(smtp.PlainAuth("", s.cfg.MailUser, s.cfg.MailPassword, host)); e != nil {
			return e
		}
	}
	if e = c.Mail(s.cfg.MailFrom); e != nil {
		return e
	}
	if e = c.Rcpt(to); e != nil {
		return e
	}
	w, e := c.Data()
	if e != nil {
		return e
	}
	_, e = fmt.Fprintf(w, "From: %s\r\nTo: %s\r\nSubject: Relaygrant verification code\r\nContent-Type: text/plain; charset=UTF-8\r\n\r\nRelaygrant 验证码 %s，有效期 10 分钟。\r\n", s.cfg.MailFrom, to, code)
	if e != nil {
		return e
	}
	if e = w.Close(); e != nil {
		return e
	}
	return c.Quit()
}
