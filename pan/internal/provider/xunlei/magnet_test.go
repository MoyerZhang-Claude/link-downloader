package xunlei

import (
	"context"
	"encoding/json"
	"errors"
	"strings"
	"testing"
	"time"

	"pandl/internal/account"
	"pandl/internal/engine"
	"pandl/internal/share"
)

func testMagnetLink() share.Link {
	ih := strings.Repeat("b1", 20)
	return share.Link{Provider: share.Xunlei, ID: ih, URL: "magnet:?xt=urn:btih:" + ih + "&dn=private-name&tr=https://example.invalid/announce", Extra: map[string]string{"kind": "magnet"}}
}

func TestMagnetSharesPendingCloudTask(t *testing.T) {
	ctx := t.Context()
	digest := strings.Repeat("c2", 20)
	checks := 0
	p := testProvider(t, func(q Request) Result {
		switch q.Op {
		case "magnetList":
			return Result{Status: "OK", Title: "test", Files: []File{
				{Path: "test/a.txt", Size: "4", Digest: digest}, {Path: "test/b.txt", Size: "5", Digest: digest},
			}}
		case "magnetSave":
			return Result{Status: "PENDING", TaskID: "job"}
		case "magnetFile":
			checks++
			if checks == 1 {
				return Result{Status: "PENDING"}
			}
			return Result{Status: "OK", Digest: digest, URL: "https://download.xunlei.com/test"}
		default:
			t.Fatal("不应重复提交或转存")
			return Result{}
		}
	})
	if err := p.accounts.Put(account.Account{Provider: share.Xunlei, UID: "88", Token: strings.Repeat("a", 32)}); err != nil {
		t.Fatal(err)
	}
	session, err := p.Open(ctx, testMagnetLink(), "")
	if err != nil {
		t.Fatal(err)
	}
	s := session.(*Magnet)
	if _, err = s.Save(ctx); err != nil {
		t.Fatal(err)
	}
	files, err := s.List(ctx, "")
	if err != nil || len(files) != 2 {
		t.Fatal(err)
	}
	var src json.RawMessage
	for _, f := range files {
		src, err = s.TaskSource(f)
		if err != nil {
			t.Fatal(err)
		}
		probe, cancel := context.WithTimeout(ctx, time.Second)
		_, err = p.Resolve(probe, src, false)
		cancel()
		var wait *engine.BatchWait
		if !errors.As(err, &wait) || wait.Delay <= 0 || checks != 1 {
			t.Fatalf("等待同一个云端任务时不应逐个轮询：%v，查询 %d 次", err, checks)
		}
	}
	// 模拟等待结束，不让单元测试真的休眠。
	p.polls = nil
	if got, err := p.Resolve(ctx, src, false); err != nil || got.Size != 5 || checks != 2 {
		t.Fatal("云任务完成后未重新核对该文件", err)
	}
}

func TestMagnetPreviewSaveAndResolve(t *testing.T) {
	ctx := context.Background()
	link := testMagnetLink()
	digest := strings.Repeat("c2", 20)
	profile := strings.Repeat("a", 32)
	calls := map[string]int{}
	result := Result{Status: "OK", Digest: digest, URL: "https://download.xunlei.com/test?transient=yes"}
	p := testProvider(t, func(q Request) Result {
		calls[q.Op]++
		enc, _ := json.Marshal(q)
		if strings.Contains(string(enc), "private-name") || strings.Contains(string(enc), "example.invalid") || q.Owner != "88" || q.Profile != profile || q.InfoHash != link.ID {
			t.Fatalf("转交了额外信息或错误的登录 %s", q.Op)
		}
		switch q.Op {
		case "magnetList":
			return Result{Status: "OK", Title: "demo", Files: []File{{Path: "demo/photos/photo.jpg", Size: "31", Digest: digest}, {Path: "demo/log.txt", Size: "3", Digest: digest}}}
		case "magnetSave":
			return Result{Status: "PENDING", TaskID: "receipt-one"}
		case "magnetFile":
			if q.TaskID != "receipt-one" || q.Path != "demo/photos/photo.jpg" || q.Digest != digest || q.Bytes != "31" {
				t.Error("未核对任务文件")
			}
			return result
		default:
			t.Fatal("不允许转存、回收或更改无关文件")
			return Result{}
		}
	})
	if _, err := p.Open(ctx, link, ""); !account.NeedsLogin(err) || len(calls) > 0 {
		t.Fatal("未登录不能向迅雷发送链接", err)
	}
	acc := account.Account{Provider: share.Xunlei, UID: "88", Token: profile}
	if err := p.accounts.Put(acc); err != nil {
		t.Fatal(err)
	}
	sess, err := p.Open(ctx, link, "")
	if err != nil {
		t.Fatal(err)
	}
	s := sess.(*Magnet)
	root, err := s.List(ctx, "")
	if err != nil || len(root) != 2 || root[0].Name != "photos" || !root[0].IsDir || s.Title() != "demo" {
		t.Fatal(root, err)
	}
	photos, err := s.List(ctx, root[0].ID)
	if err != nil || len(photos) != 1 || photos[0].Size != 31 || photos[0].Path != "demo/photos/photo.jpg" {
		t.Fatal(photos, err)
	}
	if _, err = s.TaskSource(photos[0]); err == nil || s.DownloadNote() == "" || len(calls) != 1 {
		t.Fatal("预览时不能创建下载任务")
	}
	if status, err := s.Save(ctx); err != nil || status != "PENDING" || s.DownloadNote() != "" {
		t.Fatal(status, err)
	}
	if _, err = s.Save(ctx); err != nil || calls["magnetSave"] != 1 {
		t.Fatal("重复提交了整份磁链", err)
	}
	changed := photos[0]
	changed.Size++
	if _, err = s.TaskSource(changed); err == nil {
		t.Fatal("没有拒绝被替换的条目")
	}
	src, err := s.TaskSource(photos[0])
	if err != nil || strings.Contains(string(src), "receipt-one") || strings.Contains(string(src), profile) || strings.Contains(string(src), link.ID) {
		t.Fatal("回执未保护", err)
	}
	got, err := p.Resolve(ctx, src, false)
	if err != nil || got.URL != result.URL || got.Size != 31 || got.Verify == nil || !got.NoRedirect || got.MaxConns != 5 || !got.ShrinkOn503 {
		t.Fatal("未用云盘校验过的文件下载", err)
	}
	if err = p.Finish(ctx, src); err != nil || len(calls) != 3 {
		t.Fatal("主动云添加不应自动回收", err)
	}
	for _, invalid := range []Result{{Status: "OK", Digest: digest, URL: "https://notxunlei.com/test"}, {Status: "OK", Digest: strings.Repeat("aa", 20), URL: result.URL}} {
		result = invalid
		if _, err := p.Resolve(ctx, src, false); err == nil {
			t.Fatal("接收了错误云文件")
		}
	}
	acc.UID = "99"
	if err = p.accounts.Put(acc); err != nil {
		t.Fatal(err)
	}
	if _, err = p.Resolve(ctx, src, true); err == nil {
		t.Error("换账号后继续下载")
	}
	if _, err = s.Save(ctx); err == nil {
		t.Error("换账号后沿用回执")
	}
}

func TestMagnetRejectIncompleteListsAndUnknownWrite(t *testing.T) {
	ctx := context.Background()
	answer := Result{Status: "OK", Title: "a"}
	writes := 0
	p := testProvider(t, func(q Request) Result {
		if q.Op == "magnetList" {
			return answer
		}
		if q.Op == "magnetSave" {
			writes++
			return Result{Error: "network"}
		}
		t.Fatal("多余的操作")
		return Result{}
	})
	if err := p.accounts.Put(account.Account{Provider: share.Xunlei, UID: "88", Token: strings.Repeat("c", 32)}); err != nil {
		t.Fatal(err)
	}
	f := File{Path: "a/b", Size: "1", Digest: strings.Repeat("d1", 20)}
	for _, files := range [][]File{nil, {f, f}, {{Path: "a/../b", Size: "1"}}, {{Path: "b", Size: "1"}}, {{Path: "a/b", Size: "-2"}}, {f, {Path: "a/b/c", Size: "1"}}} {
		answer.Files = files
		if _, err := p.Open(ctx, testMagnetLink(), ""); err == nil {
			t.Error("接受了不完整或无效的结果", files)
		}
	}
	answer.Files = []File{f}
	s, err := p.Open(ctx, testMagnetLink(), "")
	if err != nil {
		t.Fatal(err)
	}
	m := s.(*Magnet)
	stop, cancel := context.WithCancel(ctx)
	cancel()
	if _, err = m.Save(stop); !errors.Is(err, context.Canceled) || writes != 0 {
		t.Fatal("取消后仍提交", err)
	}
	for i := 0; i < 2; i++ {
		if _, err = m.Save(ctx); err == nil {
			t.Error("没有回执不能当作已保存")
		}
	}
	if writes != 1 {
		t.Error("未收到回执自动重复提交")
	}
}
