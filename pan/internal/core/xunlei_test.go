package core

import (
	"context"
	"errors"
	"strings"
	"testing"
	"time"

	"pandl/internal/account"
	"pandl/internal/provider/xunlei"
	"pandl/internal/share"
)

type fakeXunleiWeb func(xunlei.Request)

func (f fakeXunleiWeb) XunleiWeb(q xunlei.Request) { f(q) }

// 走界面使用的识别、会话和下载队列。测试引擎不启动网络下载。
func TestMagnetRequiresExplicitCloudSave(t *testing.T) {
	c, dl := newTestCore(t)
	ctx := t.Context()
	hash := strings.Repeat("ba", 20)
	input := "magnet:?xt=urn:btih:" + hash + "&dn=local"
	detected := c.Detect(input).Shares
	if len(detected) != 1 || detected[0].Provider != "torrent" || detected[0].Extra["kind"] != "magnet" {
		t.Fatal("磁力链接应默认由本机 BT 解析")
	}
	link := detected[0]
	link.Provider = share.Xunlei
	prot, err := account.NewKeyProtector(make([]byte, 32))
	if err != nil {
		t.Fatal(err)
	}
	var calls []string
	var p *xunlei.Provider
	p = xunlei.New(c.accounts, fakeXunleiWeb(func(q xunlei.Request) {
		calls = append(calls, q.Op)
		if q.InfoHash != hash {
			t.Error("云盘使用了错误的特征码")
		}
		switch q.Op {
		case "magnetList":
			p.Reply(q.ID, xunlei.Result{Status: "OK", Title: "test", Files: []xunlei.File{
				{Path: "test/a.txt", Size: "4"}, {Path: "test/b.txt", Size: "6"},
			}})
		case "magnetSave":
			p.Reply(q.ID, xunlei.Result{Status: "OK", TaskID: "task-one"})
		default:
			t.Errorf("意外网页指令 %q", q.Op)
			p.Reply(q.ID, xunlei.Result{Error: "operation"})
		}
	}), prot)
	c.providers[share.Xunlei] = p
	if err := c.accounts.Put(account.Account{Provider: share.Xunlei, UID: "12", Token: strings.Repeat("a", 32)}); err != nil {
		t.Fatal(err)
	}
	for _, invalid := range []string{input + "&tr=https://site.invalid/passkey/1234567890abcdef1234/announce",
		"magnet:?xt=urn:btih:" + strings.Repeat("ab", 20), "https://example.invalid/private.torrent"} {
		bad := link
		bad.URL = invalid
		if _, err := c.OpenShare(ctx, bad, ""); err == nil || len(calls) != 0 {
			t.Fatal("不应向云盘查询私有或不匹配的链接")
		}
	}
	res, err := c.OpenShare(ctx, link, "")
	if err != nil || len(res.Entries) != 2 || res.DownloadNote == "" {
		t.Fatal("没有得到只读清单", err)
	}
	sid, picked := res.SessionID, res.Entries[1:]
	if _, err := c.AddShareTasks(ctx, sid, picked, dl); err == nil || len(c.Queue.List()) != 0 ||
		strings.Join(calls, ",") != "magnetList" {
		t.Fatal("解析或批量下载不能替用户提交")
	}
	for range 2 {
		if status, err := c.SaveMagnet(ctx, sid); err != nil || status != "OK" {
			t.Fatal(status, err)
		}
	}
	if len(c.Queue.List()) != 0 || strings.Join(calls, ",") != "magnetList,magnetSave" {
		t.Fatal("云添加不应重复提交或自动下载到本机")
	}
	r, err := c.AddShareTasks(ctx, sid, picked, dl)
	if err != nil || len(r.Added) != 1 || r.Added[0].Name != "b.txt" || r.Added[0].Size != 6 {
		t.Fatal(r, err)
	}
	if dup, err := c.AddShareTasks(ctx, sid, picked, dl); err != nil || dup.Duplicate == "" || len(c.Queue.List()) != 1 {
		t.Fatal("重复的本机下载", err)
	}
	c.CloseShare(sid)
	if _, err := c.SaveMagnet(ctx, sid); err == nil || len(calls) != 2 {
		t.Fatal("已关闭的会话不应再提交")
	}
}

// 新的网页登录验证失败、用户中途取消，或更换账号后，只清理不用的独立目录。
func TestXunleiLoginLifetime(t *testing.T) {
	c, _ := newTestCore(t)
	first, second, bad, slow := strings.Repeat("a", 32), strings.Repeat("b", 32), strings.Repeat("c", 32), strings.Repeat("d", 32)
	forgot := make(chan string, 8)
	started := make(chan struct{}, 1)
	blockForget := make(chan struct{}, 1)
	var p *xunlei.Provider
	p = xunlei.New(c.accounts, fakeXunleiWeb(func(q xunlei.Request) {
		switch q.Op {
		case "account":
			switch q.Profile {
			case slow:
				started <- struct{}{}
			case bad:
				p.Reply(q.ID, xunlei.Result{Error: "login"})
			default:
				p.Reply(q.ID, xunlei.Result{UID: "user"})
			}
		case "forget":
			select {
			case <-blockForget:
				started <- struct{}{}
			default:
				forgot <- q.Profile
				p.Reply(q.ID, xunlei.Result{Status: "OK"})
			}
		}
	}), nil)
	c.Xunlei = p
	c.loginers[share.Xunlei] = p
	ctx := context.Background()
	login := func(profile string) error {
		_, err := c.LoginWithToken(ctx, share.Xunlei, profile)
		return err
	}
	wait := func(want string) {
		t.Helper()
		select {
		case got := <-forgot:
			if got != want {
				t.Fatal("清理了错误的目录")
			}
		case <-time.After(3 * time.Second):
			t.Fatal("没有收到清理请求")
		}
	}
	check := func(profile string) {
		t.Helper()
		if a, ok := c.accounts.Get(share.Xunlei); !ok || a.Token != profile {
			t.Fatal("不应更换或清除已生效的登录")
		}
	}
	if err := login(first); err != nil {
		t.Fatal(err)
	}
	if err := login(bad); err == nil {
		t.Fatal("验证失败仍保存账号")
	}
	wait(bad)
	check(first)

	cancelWhileBusy := func(action func(context.Context) error) error {
		t.Helper()
		cancellable, cancel := context.WithCancel(ctx)
		defer cancel()
		finished := make(chan error, 1)
		go func() { finished <- action(cancellable) }()
		select {
		case <-started:
			cancel()
		case <-time.After(3 * time.Second):
			t.Fatal("没有收到网页请求")
		}
		select {
		case err := <-finished:
			return err
		case <-time.After(3 * time.Second):
			t.Fatal("取消请求仍在阻塞")
		}
		return nil
	}
	if err := cancelWhileBusy(func(ctx context.Context) error {
		_, err := c.LoginWithToken(ctx, share.Xunlei, slow)
		return err
	}); !errors.Is(err, context.Canceled) {
		t.Fatal("未正确取消登录", err)
	}
	wait(slow)
	check(first)
	if err := login(second); err != nil {
		t.Fatal(err)
	}
	wait(first)
	check(second)
	blockForget <- struct{}{}
	if err := cancelWhileBusy(func(ctx context.Context) error { return c.Logout(ctx, share.Xunlei) }); err == nil {
		t.Fatal("退出未完成时不能假报成功")
	}
	check(second)
	if err := c.Logout(ctx, share.Xunlei); err != nil {
		t.Fatal(err)
	}
	wait(second)
	if c.view(share.Xunlei).LoggedIn {
		t.Fatal("没有退出")
	}
}
