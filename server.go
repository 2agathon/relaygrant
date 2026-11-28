package main

import (
	"embed"
	"encoding/json"
	"errors"
	"fmt"
	"html/template"
	"io"
	"log"
	"net"
	"net/http"
	"net/url"
	"os"
	"strings"
	"time"
)

//go:embed web/*
var assets embed.FS

func fail(w http.ResponseWriter, e error) {
	code := 500
	msg := "服务暂时不可用"
	switch {
	case errors.Is(e, errAccess):
		code = 403
		msg = errAccess.Error()
	case errors.Is(e, errInvalid):
		code = 400
		msg = e.Error()
	case errors.Is(e, errMissing):
		code = 404
		msg = errMissing.Error()
	case errors.Is(e, errConflict), errors.Is(e, errPending):
		code = 409
		msg = e.Error()
	}
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.WriteHeader(code)
	_ = json.NewEncoder(w).Encode(struct{ Error string }{msg})
}
func reply(w http.ResponseWriter, body any, e error) {
	if e != nil {
		fail(w, e)
		return
	}
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	_ = json.NewEncoder(w).Encode(body)
}
func decode(w http.ResponseWriter, r *http.Request, v any) error {
	dec := json.NewDecoder(http.MaxBytesReader(w, r.Body, 512*1024))
	dec.DisallowUnknownFields()
	if err := dec.Decode(v); err != nil {
		return errInvalid
	}
	if e := dec.Decode(new(any)); e != io.EOF {
		return errInvalid
	}
	return nil
}
func (s *Service) summaryList(sess Session) ([]Summary, error) {
	tx, e := s.db.Begin()
	if e != nil {
		return nil, e
	}
	defer tx.Rollback()
	if e = expire(tx, s.now().Unix()); e != nil {
		return nil, e
	}
	list, e := grants(tx)
	if e != nil {
		return nil, e
	}
	out := []Summary{}
	for _, g := range list {
		if sess.Email != s.cfg.Admin && g.Holder != sess.Email {
			continue
		}
		sm, _, _, e := s.inspect(tx, g)
		if e != nil {
			return nil, e
		}
		if sess.Email != s.cfg.Admin {
			sm.Note = ""
			sm.Nodes = [2]Status{}
			if sm.LastOp != "backup" {
				sm.LastOp = ""
			}
		}
		out = append(out, sm)
	}
	return out, tx.Commit()
}
func (s *Service) deliver(sess Session, id string) (Delivery, error) {
	tx, e := s.db.Begin()
	if e != nil {
		return Delivery{}, e
	}
	defer tx.Rollback()
	g, e := loadGrant(tx, id)
	if e != nil {
		return Delivery{}, e
	}
	if sess.Email != s.cfg.Admin && g.Holder != sess.Email {
		return Delivery{}, errAccess
	}
	if g.State != "active" || g.End <= s.now().Unix() {
		return Delivery{}, errMissing
	}
	if sess.Verified <= g.RecoverAfter {
		return Delivery{}, fmt.Errorf("%w：请重新验证邮箱", errAccess)
	}
	sm, _, _, e := s.inspect(tx, g)
	if e != nil {
		return Delivery{}, e
	}
	if !sm.Ready && !sm.BackupReady {
		return Delivery{}, errPending
	}
	out := Delivery{ID: g.ID, End: g.End, BackupEnd: g.BackupEnd}
	if g.Invite != "" && g.Holder == "" {
		if s.now().Unix() >= g.InviteEnd {
			return out, errMissing
		}
		out.Invite = s.cfg.PublicURL + "/?invite=" + url.QueryEscape(g.Invite)
	} else {
		if sm.Ready {
			out.Primary = s.cfg.Nodes[osaka].BaseURL + "/d/" + g.Links[osaka]
		}
		if s.now().Unix() < g.BackupEnd {
			out.Backup = s.cfg.Nodes[losAngeles].BaseURL + "/d/" + g.Links[losAngeles]
		}
	}
	return out, nil
}

type authInput struct{ Email, Code, Invite, ID string }

// 洛杉矶下载服务已返回 410 后才展示此页。只在当前备用地址确已过期且使用授权仍有效时给出具体取回方式。
var expiredPage = template.Must(template.New("expired").Parse(`<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>{{.Title}} · Relaygrant</title><link rel="stylesheet" href="/style.css"><script type="module" src="/app.js"></script></head><body><main id="app" data-expiry><header class="mobilehead"><span class="brand"><i class="mark" aria-hidden="true"></i>relaygrant</span><small>订阅领取与取回</small></header><section class="public"><h1>{{.Title}}</h1><p class="lead">{{.Lead}}</p>{{if and .ID (not .Anonymous)}}<div class="refnum">{{.ID}}</div>{{end}}
{{if .Anonymous}}<p class="notice">这份分享为匿名交付。换机导入请向管理者提供分享编号，请管理者补发备用地址。</p><div class="actions"><button type="button" class="btn" id="report-copy">复制报失编号 <span class="refnum">{{.ID}}</span></button></div><div id="copy-result" role="status"></div>
{{else}}<form action="/" method="get">{{if .ID}}<input type="hidden" name="recover" value="{{.ID}}">{{else}}<label for="recover">订阅编号</label><input id="recover" name="recover" required pattern="RG-[0-9]{4,8}">{{end}}<div class="actions"><button class="btn primary">{{if .ID}}验证身份并取回备用地址{{else}}验证原领取账号{{end}}</button></div></form>{{end}}
</section></main></body></html>`))

func (s *Service) expiredBackup(w http.ResponseWriter, r *http.Request) {
	page := struct {
		Title, Lead, ID string
		Anonymous       bool
	}{Title: "订阅地址已失效", Lead: "旧地址无法交付当前配置。可通过原领取账号取回，匿名分享请联系管理者。"}
	token := r.PathValue("token")
	if len(token) == 43 {
		tx, err := s.db.Begin()
		if err != nil {
			fail(w, err)
			return
		}
		defer tx.Rollback()
		all, err := grants(tx)
		if err != nil {
			fail(w, err)
			return
		}
		now := s.now().Unix()
		for _, g := range all {
			if g.Links[losAngeles] != token || g.State != "active" || g.BackupEnd > now || g.End <= now {
				continue
			}
			page.Title, page.ID = "备用地址已过期", g.ID
			page.Anonymous = g.Kind == "share" && g.Holder == ""
			page.Lead = "备用地址已经到期。已导入配置的设备仍可在授权有效期内切换到洛杉矶。"
			if g.Kind == "personal" {
				page.Lead = "请使用管理账号重新验证，并为个人订阅签发新的备用地址。"
			}
			break
		}
	}
	w.Header().Set("Content-Type", "text/html; charset=utf-8")
	w.WriteHeader(http.StatusGone)
	_ = expiredPage.Execute(w, page)
}

func (s *Service) routes() http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("GET /d/{token}", s.expiredBackup)
	mux.HandleFunc("/node/v1/sync", s.nodeAPI)
	mux.HandleFunc("GET /api/invitation", func(w http.ResponseWriter, r *http.Request) {
		token := r.URL.Query().Get("token")
		if len(token) != 43 {
			fail(w, errMissing)
			return
		}
		tx, err := s.db.Begin()
		if err != nil {
			fail(w, err)
			return
		}
		defer tx.Rollback()
		list, err := grants(tx)
		if err != nil {
			fail(w, err)
			return
		}
		for _, g := range list {
			if g.Invite == token {
				if g.State != "active" || s.now().Unix() >= g.End {
					fail(w, errMissing)
					return
				}
				// 持有完整邀请的人只需知道编号和期限，不能由此取得地址或领取身份。
				if g.Holder == "" && s.now().Unix() >= g.InviteEnd {
					w.Header().Set("Content-Type", "application/json")
					w.WriteHeader(http.StatusGone)
					json.NewEncoder(w).Encode(map[string]string{"Error": "领取邀请已过期", "ID": g.ID})
					return
				}
				reply(w, struct {
					ID             string
					Bound          bool
					InviteEnd, End int64
				}{g.ID, g.Holder != "", g.InviteEnd, g.End}, nil)
				return
			}
		}
		fail(w, errMissing)
	})
	mux.HandleFunc("POST /api/code", func(w http.ResponseWriter, r *http.Request) {
		var a authInput
		if e := decode(w, r, &a); e != nil {
			fail(w, e)
			return
		}
		reply(w, true, s.issue(a.Email, a.Invite, a.ID))
	})
	mux.HandleFunc("POST /api/login", func(w http.ResponseWriter, r *http.Request) {
		var a authInput
		if e := decode(w, r, &a); e != nil {
			fail(w, e)
			return
		}
		token, e := s.login(a.Email, a.Code)
		if e != nil {
			fail(w, e)
			return
		}
		http.SetCookie(w, &http.Cookie{Name: "rg_session", Value: token, Path: "/", MaxAge: 8 * 3600, Secure: strings.HasPrefix(s.cfg.PublicURL, "https:"), HttpOnly: true, SameSite: http.SameSiteStrictMode})
		reply(w, true, nil)
	})
	mux.HandleFunc("/api/", func(w http.ResponseWriter, r *http.Request) {
		c, e := r.Cookie("rg_session")
		if e != nil {
			fail(w, errAccess)
			return
		}
		sess, e := s.session(c.Value)
		if e != nil {
			fail(w, e)
			return
		}
		switch r.Method + " " + r.URL.Path {
		case "POST /api/logout":
			_, e = s.db.Exec("DELETE FROM sessions WHERE hash=?", digest([]byte(c.Value)))
			http.SetCookie(w, &http.Cookie{Name: "rg_session", Path: "/", MaxAge: -1, HttpOnly: true, SameSite: http.SameSiteStrictMode})
			reply(w, true, e)
		case "GET /api/legacy":
			if sess.Email != s.cfg.Admin {
				fail(w, errAccess)
				return
			}
			var retired [2]bool
			if s.cfg.RetirementEvidence != "" {
				b, err := os.ReadFile(s.cfg.RetirementEvidence)
				if err != nil || json.Unmarshal(b, &retired) != nil {
					fail(w, errors.New("退役记录读取失败"))
					return
				}
			}
			var facts [2]Status
			for i, name := range locations {
				facts[i] = Status{Node: name, Execution: "待确认"}
				if retired[i] {
					facts[i].Execution = "退出已确认"
				}
			}
			reply(w, facts, nil)
		case "GET /api/rules":
			if sess.Email != s.cfg.Admin {
				fail(w, errAccess)
				return
			}
			cfg, err := s.config(Grant{})
			if err != nil {
				fail(w, err)
				return
			}
			var public struct{ Rules []string }
			if err = json.Unmarshal([]byte(cfg), &public); err != nil {
				fail(w, err)
				return
			}
			b, _ := json.Marshal(public.Rules)
			reply(w, digest(b)[:12], nil)
		case "GET /api/list":
			v, e := s.summaryList(sess)
			reply(w, struct {
				Admin  bool
				Grants []Summary
			}{sess.Email == s.cfg.Admin, v}, e)
		case "POST /api/claim":
			var a authInput
			if e = decode(w, r, &a); e != nil {
				fail(w, e)
				return
			}
			id, e := s.claim(a.Invite, sess.Email)
			reply(w, id, e)
		case "GET /api/delivery":
			v, e := s.deliver(sess, r.URL.Query().Get("id"))
			reply(w, v, e)
		case "POST /api/change":
			var a Action
			if e = decode(w, r, &a); e != nil {
				fail(w, e)
				return
			}
			if sess.Email != s.cfg.Admin {
				if a.Op != "backup" {
					fail(w, errAccess)
					return
				}
				tx, err := s.db.Begin()
				if err != nil {
					fail(w, err)
					return
				}
				g, err := loadGrant(tx, a.ID)
				tx.Rollback()
				if err != nil || g.Holder != sess.Email || sess.Verified <= g.RecoverAfter {
					fail(w, errAccess)
					return
				}
			}
			g, err := s.change(a)
			reply(w, g.ID, err)
		default:
			fail(w, errMissing)
		}
	})
	for _, file := range []string{"index.html", "style.css", "app.js", "views.js"} {
		path := "/" + file
		if file == "index.html" {
			path = "/{$}"
		}
		mux.HandleFunc("GET "+path, func(w http.ResponseWriter, r *http.Request) {
			b, e := assets.ReadFile("web/" + file)
			if e != nil {
				fail(w, e)
				return
			}
			typ := map[string]string{"index.html": "text/html", "app.js": "text/javascript", "views.js": "text/javascript", "style.css": "text/css"}[file]
			w.Header().Set("Content-Type", typ+"; charset=utf-8")
			_, _ = w.Write(b)
		})
	}
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Cache-Control", "no-store")
		w.Header().Set("Referrer-Policy", "no-referrer")
		w.Header().Set("X-Content-Type-Options", "nosniff")
		w.Header().Set("Content-Security-Policy", "default-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
		if r.Method == "POST" && strings.HasPrefix(r.URL.Path, "/api/") {
			if !strings.HasPrefix(r.Header.Get("Content-Type"), "application/json") || (r.Header.Get("Origin") != "" && r.Header.Get("Origin") != s.cfg.PublicURL) {
				fail(w, errAccess)
				return
			}
		}
		mux.ServeHTTP(w, r)
	})
}
func validBase(raw string) bool {
	u, e := url.Parse(raw)
	if e != nil || u.Host == "" || u.User != nil || u.RawQuery != "" || u.Fragment != "" || u.Path != "" {
		return false
	}
	return u.Scheme == "https" || u.Scheme == "http" && net.ParseIP(u.Hostname()).IsLoopback()
}
func (s Settings) validate() error {
	email, e := emailAddress(s.Admin)
	if e != nil || email != s.Admin || len(s.Pepper) < 32 || s.Slots < 1 || s.Slots > 1024 || !validBase(s.PublicURL) || s.Database == "" {
		return errInvalid
	}
	listen, _, e := net.SplitHostPort(s.Listen)
	if e != nil || !net.ParseIP(listen).IsLoopback() {
		return errInvalid
	}
	for _, n := range s.Nodes {
		if len(n.Token) < 32 || n.Host == "" || n.SNI == "" || n.PortBase < 1024 || n.PortBase+s.Slots-1 > 65535 || !validBase(n.BaseURL) {
			return errInvalid
		}
	}
	if s.Nodes[0].Token == s.Nodes[1].Token || s.Nodes[0].BaseURL == s.Nodes[1].BaseURL {
		return errInvalid
	}
	if s.MailHost != "" {
		if _, e = emailAddress(s.MailFrom); e != nil {
			return e
		}
	}
	return nil
}
func main() {
	if len(os.Args) != 2 {
		log.Fatal("需要提供管理端私有配置文件路径")
	}
	b, e := os.ReadFile(os.Args[1])
	if e != nil {
		log.Fatal("读取配置失败")
	}
	var cfg Settings
	if json.Unmarshal(b, &cfg) != nil || cfg.validate() != nil {
		log.Fatal("管理端配置无效")
	}
	s, e := openService(cfg)
	if e != nil {
		log.Fatal("打开管理库失败")
	}
	defer s.db.Close()
	server := http.Server{Addr: cfg.Listen, Handler: s.routes(), ReadHeaderTimeout: 5 * time.Second, ReadTimeout: 15 * time.Second, WriteTimeout: 30 * time.Second, IdleTimeout: 60 * time.Second}
	log.Print("管理端开始监听")
	if e = server.ListenAndServe(); !errors.Is(e, http.ErrServerClosed) {
		log.Fatal("管理端监听结束")
	}
}
