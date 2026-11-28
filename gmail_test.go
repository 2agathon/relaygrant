package main

import (
	"bytes"
	"encoding/base64"
	"encoding/json"
	"io"
	"net/http"
	"net/mail"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

type gmailTransport func(*http.Request) (*http.Response, error)

func (f gmailTransport) RoundTrip(r *http.Request) (*http.Response, error) { return f(r) }
func gmailResponse(code int, body string) *http.Response {
	return &http.Response{StatusCode: code, Body: io.NopCloser(strings.NewReader(body)), Header: make(http.Header)}
}

func TestGmailDelivery(t *testing.T) {
	for _, tc := range []struct {
		name                  string
		first, status         int
		scope                 string
		wantTokens, wantPosts int
		fail                  bool
	}{
		{"复用令牌", 200, 200, gmailSendScope, 1, 2, false}, {"拒绝后续期", 401, 200, gmailSendScope, 2, 3, false},
		{"拒绝扩大权限", 200, 200, gmailSendScope + " another", 1, 0, true}, {"投递未确认", 503, 200, gmailSendScope, 1, 1, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			tokens, posts := 0, 0
			client := &http.Client{Transport: gmailTransport(func(r *http.Request) (*http.Response, error) {
				if r.Method != "POST" {
					t.Fatal("请求方式无效")
				}
				switch r.URL.String() {
				case googleTokenURL:
					tokens++
					if err := r.ParseForm(); err != nil || r.Form.Get("grant_type") != "refresh_token" || r.Form.Get("refresh_token") != "fixture" {
						t.Fatal("续期参数有误")
					}
					return gmailResponse(200, `{"access_token":"fixture-access","token_type":"Bearer","expires_in":3600,"scope":"`+tc.scope+`"}`), nil
				case gmailSendURL:
					posts++
					if r.Header.Get("Authorization") != "Bearer fixture-access" {
						t.Fatal("发信令牌有误")
					}
					var p struct{ Raw string }
					if json.NewDecoder(r.Body).Decode(&p) != nil {
						t.Fatal("无法解析请求")
					}
					raw, err := base64.RawURLEncoding.DecodeString(p.Raw)
					if err != nil {
						t.Fatal(err)
					}
					m, err := mail.ReadMessage(bytes.NewReader(raw))
					if err != nil {
						t.Fatal(err)
					}
					if m.Header.Get("From") != "owner@example.invalid" || m.Header.Get("To") != "buyer@example.invalid" || m.Header.Get("Subject") != "Relaygrant verification code" {
						t.Fatal("邮件头不符")
					}
					data, err := io.ReadAll(base64.NewDecoder(base64.StdEncoding, m.Body))
					if err != nil || !strings.Contains(string(data), "验证码 012345") {
						t.Fatal("邮件正文不符")
					}
					status := tc.status
					if posts == 1 {
						status = tc.first
					}
					return gmailResponse(status, `{"id":"receipt"}`), nil
				default:
					t.Fatal("意外的目标地址")
					return nil, nil
				}
			})}
			g := &gmailSender{client: client, from: "owner@example.invalid", credentials: gmailCredentials{RefreshToken: "fixture"}}
			err := g.send("buyer@example.invalid", "012345")
			if (err != nil) != tc.fail {
				t.Fatalf("发送结果不符 %v", err)
			}
			if !tc.fail {
				if err = g.send("buyer@example.invalid", "012345"); err != nil {
					t.Fatal(err)
				}
			}
			if tokens != tc.wantTokens || posts != tc.wantPosts {
				t.Fatalf("调用数 %d/%d", tokens, posts)
			}
		})
	}
}
func TestGmailExpiryAndExclusiveConfig(t *testing.T) {
	f := filepath.Join(t.TempDir(), "credentials.json")
	c := gmailCredentials{ClientID: "fixture", ClientSecret: "fixture", RefreshToken: "fixture", Scope: gmailSendScope}
	b, _ := json.Marshal(c)
	if err := os.WriteFile(f, b, 0600); err != nil {
		t.Fatal(err)
	}
	cfg := Settings{GmailCredentialsFile: f, Admin: "owner@example.invalid", MailFrom: "owner@example.invalid"}
	g, err := openGmailSender(cfg)
	if err != nil {
		t.Fatal(err)
	}
	g.token = "expired"
	g.expires = time.Now().Add(-time.Minute)
	g.client.Transport = gmailTransport(func(*http.Request) (*http.Response, error) {
		return gmailResponse(400, `{"error":"invalid_grant"}`), nil
	})
	if _, err := g.accessToken(); err == nil {
		t.Fatal("授权失效后仍签发令牌")
	}
	cfg.MailHost = "smtp.invalid:587"
	if _, err := openGmailSender(cfg); err == nil {
		t.Fatal("并列发信配置应拒绝")
	}
}
