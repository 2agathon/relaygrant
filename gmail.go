package main

import (
	"bytes"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"strings"
	"sync"
	"time"
)

const gmailSendScope = "https://www.googleapis.com/auth/gmail.send"
const googleTokenURL = "https://oauth2.googleapis.com/token"
const gmailSendURL = "https://gmail.googleapis.com/gmail/v1/users/me/messages/send"

type gmailCredentials struct {
	ClientID     string `json:"client_id"`
	ClientSecret string `json:"client_secret"`
	RefreshToken string `json:"refresh_token"`
	Scope        string `json:"scope"`
}

type gmailSender struct {
	credentials gmailCredentials
	from        string
	client      *http.Client
	mu          sync.Mutex
	token       string
	expires     time.Time
}

func openGmailSender(cfg Settings) (*gmailSender, error) {
	from, err := emailAddress(cfg.MailFrom)
	if err != nil || from != cfg.Admin || cfg.MailHost != "" || cfg.MailPassword != "" || cfg.MailUser != "" {
		return nil, errors.New("发件身份或发信方式配置无效")
	}
	b, err := os.ReadFile(cfg.GmailCredentialsFile)
	var c gmailCredentials
	if err != nil || json.Unmarshal(b, &c) != nil || c.ClientID == "" || c.ClientSecret == "" || c.RefreshToken == "" || c.Scope != gmailSendScope {
		return nil, errors.New("发信授权文件无效")
	}
	return &gmailSender{credentials: c, from: from, client: &http.Client{Timeout: 8 * time.Second, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}}, nil
}

func (g *gmailSender) accessToken() (string, error) {
	g.mu.Lock()
	defer g.mu.Unlock()
	if g.token != "" && time.Now().Add(time.Minute).Before(g.expires) {
		return g.token, nil
	}
	c := g.credentials
	form := url.Values{"grant_type": {"refresh_token"}, "client_id": {c.ClientID}, "client_secret": {c.ClientSecret}, "refresh_token": {c.RefreshToken}}
	res, err := g.client.PostForm(googleTokenURL, form)
	if err != nil {
		return "", errors.New("无法连接发信授权服务")
	}
	defer res.Body.Close()
	var token struct {
		Access  string `json:"access_token"`
		Type    string `json:"token_type"`
		Expires int    `json:"expires_in"`
		Scope   string `json:"scope"`
	}
	if res.StatusCode != http.StatusOK || json.NewDecoder(io.LimitReader(res.Body, 32768)).Decode(&token) != nil || token.Access == "" || !strings.EqualFold(token.Type, "Bearer") || token.Expires <= 0 || token.Expires > 86400 || (token.Scope != "" && token.Scope != gmailSendScope) {
		return "", errors.New("发信授权续期失败")
	}
	g.token, g.expires = token.Access, time.Now().Add(time.Duration(token.Expires)*time.Second)
	return g.token, nil
}

func (g *gmailSender) send(to, code string) error {
	address, err := emailAddress(to)
	if err != nil {
		return err
	}
	body := base64.StdEncoding.EncodeToString([]byte(fmt.Sprintf("Relaygrant 验证码 %s，有效期 10 分钟。\r\n", code)))
	message := fmt.Sprintf("From: %s\r\nTo: %s\r\nSubject: Relaygrant verification code\r\nMIME-Version: 1.0\r\nContent-Type: text/plain; charset=UTF-8\r\nContent-Transfer-Encoding: base64\r\n\r\n%s\r\n", g.from, address, body)
	payload, _ := json.Marshal(map[string]string{"raw": base64.RawURLEncoding.EncodeToString([]byte(message))})
	for attempt := 0; attempt < 2; attempt++ {
		token, err := g.accessToken()
		if err != nil {
			return err
		}
		req, err := http.NewRequest(http.MethodPost, gmailSendURL, bytes.NewReader(payload))
		if err != nil {
			return errors.New("创建发信请求失败")
		}
		req.Header.Set("Authorization", "Bearer "+token)
		req.Header.Set("Content-Type", "application/json")
		res, err := g.client.Do(req)
		if err != nil {
			return errors.New("发信结果未知")
		}
		var result struct{ ID string }
		accepted := res.StatusCode == http.StatusOK && json.NewDecoder(io.LimitReader(res.Body, 32768)).Decode(&result) == nil && result.ID != ""
		res.Body.Close()
		if accepted {
			return nil
		}
		// 仅明确拒绝令牌时重试，网络中断后重发可能造成重复投递。
		if res.StatusCode != http.StatusUnauthorized {
			return fmt.Errorf("发信服务未确认接收（HTTP %d）", res.StatusCode)
		}
		g.mu.Lock()
		if g.token == token {
			g.token = ""
		}
		g.mu.Unlock()
	}
	return errors.New("发信令牌被拒绝")
}
