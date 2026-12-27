package xunlei

import (
	"context"
	"encoding/json"
	"errors"
	"reflect"
	"strings"
	"testing"

	"pandl/internal/account"
	"pandl/internal/engine"
	"pandl/internal/provider/staging"
	"pandl/internal/share"
)

func TestStagingReceipt(t *testing.T) {
	const id = "file123"
	file := File{ID: id, Kind: "drive#file", Name: "user-sample.bin", Size: "150"}
	hash := strings.Repeat("ab", 20)
	const owner = "88"
	verified := true
	var saved json.RawMessage
	var calls []string
	p := testProvider(t, func(q Request) Result {
		calls = append(calls, q.Op)
		if q.Owner != owner || q.FileID != id || q.ShareID != "TestShare" {
			t.Fatal("错误的账号或源文件")
		}
		if q.Op == "link" {
			return Result{Status: "OK", File: file, Digest: hash}
		}
		if q.Digest != hash || q.Name != file.Name || q.Bytes != "150" {
			t.Fatal("没有复核文件属性")
		}
		if q.Op == "stage" {
			return Result{Status: "OK", Dir: "tempdir", Backup: "newcopy", Owned: verified}
		}
		if q.Dir != "tempdir" || q.Backup != "newcopy" || q.Pass != "" || len(saved) == 0 {
			t.Fatal("没有持久化或带入了多余的分享数据")
		}
		if q.Op == "trash" {
			return Result{Status: "OK"}
		}
		if q.Op == "saved" {
			return Result{Status: "OK", URL: "https://download.xunlei.com/b?auth=only-for-download"}
		}
		t.Fatal(q.Op)
		return Result{}
	})
	login := account.Account{Provider: share.Xunlei, UID: owner, Token: strings.Repeat("b", 32)}
	if err := p.accounts.Put(login); err != nil {
		t.Fatal(err)
	}
	raw, _ := json.Marshal(task{Share: "TestShare", ID: id, Name: file.Name, Size: 150, Pass: "demo"})
	ctx := engine.WithSourcePersister(context.Background(), func(b json.RawMessage) error { saved = append(json.RawMessage(nil), b...); return nil })
	src, err := p.Resolve(ctx, raw, false)
	if err != nil || src.VerifyName != "GCID" || src.Verify == nil || !src.ShrinkOn503 || string(src.Persist) != string(saved) {
		t.Fatal("未返回持久化回执", err)
	}
	for _, blocked := range []string{login.Token, "newcopy", "tempdir", "only-for-download", hash} {
		if strings.Contains(string(saved), blocked) {
			t.Fatal("转存回执不应在队列明文显示")
		}
	}
	if _, err := p.Resolve(ctx, saved, true); err != nil {
		t.Fatal(err)
	}
	if err := p.Finish(ctx, saved); err != nil {
		t.Fatal(err)
	}
	if !reflect.DeepEqual(calls, []string{"link", "stage", "saved", "saved", "trash"}) {
		t.Fatal(calls)
	}
	calls = nil
	if err := p.Finish(ctx, raw); err != nil || len(calls) != 0 {
		t.Fatal("没有转存的任务不应清理")
	}
	var edited task
	json.Unmarshal(saved, &edited)
	edited.ID = "other"
	b, _ := json.Marshal(edited)
	if !errors.Is(p.Finish(ctx, b), staging.ErrRetained) || len(calls) > 0 {
		t.Fatal("换掉目标后不能清理")
	}
	json.Unmarshal(saved, &edited)
	edited.Receipt[len(edited.Receipt)-1] ^= 1
	b, _ = json.Marshal(edited)
	if !errors.Is(p.Finish(ctx, b), staging.ErrRetained) || len(calls) > 0 {
		t.Fatal("损坏的回执不能清理")
	}
	other := login
	other.UID = "99"
	if err := p.accounts.Put(other); err != nil {
		t.Fatal(err)
	}
	if _, err := p.Resolve(ctx, saved, true); !errors.Is(err, staging.ErrAccountChanged) {
		t.Fatal("不允许换账号续传", err)
	}
	if !errors.Is(p.Finish(ctx, saved), staging.ErrRetained) || len(calls) > 0 {
		t.Fatal("换账号不能清理")
	}
	if err := p.accounts.Put(login); err != nil {
		t.Fatal(err)
	}
	verified = false
	if _, err := p.Resolve(ctx, raw, false); err != nil {
		t.Fatal(err)
	}
	if !errors.Is(p.Finish(ctx, saved), staging.ErrRetained) || calls[len(calls)-1] == "trash" {
		t.Fatal("复用已有文件不应获得清理权限")
	}
}

func TestNoStagingWithoutProof(t *testing.T) {
	raw, _ := json.Marshal(task{Share: "TestShare", ID: "original", Name: "one.bin", Size: 3})
	hash := strings.Repeat("0", 40)
	calls := 0
	p := testProvider(t, func(q Request) Result {
		calls++
		if q.Op == "link" {
			return Result{Status: "OK", File: File{ID: "original", Kind: "drive#file", Name: "one.bin", Size: "3"}, Digest: hash}
		}
		if q.Op == "stage" {
			return Result{Status: "OK", Dir: "folder", Backup: "original", Owned: true}
		}
		t.Fatal("不应该进入下载或清理")
		return Result{}
	})
	if err := p.accounts.Put(account.Account{Provider: share.Xunlei, UID: "88", Token: strings.Repeat("a", 32)}); err != nil {
		t.Fatal(err)
	}
	if _, err := p.Resolve(context.Background(), raw, false); err == nil || calls != 2 {
		t.Fatal("副本不能和分享文件同编号")
	}
	hash = ""
	if _, err := p.Resolve(context.Background(), raw, false); err == nil || calls != 3 {
		t.Fatal("没拿到原文件校验值不转存")
	}
}

func TestStageMustHaveDurableIntent(t *testing.T) {
	const name = "test.bin"
	raw, _ := json.Marshal(task{Share: "ShareTest", ID: "source", Name: name, Size: 3})
	for _, mode := range []string{"offline", "conflict", "lost", "cancelAfterSend"} {
		t.Run(mode, func(t *testing.T) {
			parent, cancel := context.WithCancel(context.Background())
			defer cancel()
			var last json.RawMessage
			var current task
			var calls []string
			p := testProvider(t, func(q Request) Result {
				calls = append(calls, q.Op)
				switch q.Op {
				case "link":
					return Result{Status: "OK", File: File{ID: "source", Name: name, Kind: "drive#file", Size: "3"}, Digest: strings.Repeat("a", 40)}
				case "stage":
					if !current.Pending || len(current.Receipt) != 0 {
						t.Fatal("未持久化待确认标记就调用了官网")
					}
					if mode == "cancelAfterSend" {
						cancel()
						return Result{Status: "OK", Dir: "trialdir", Backup: "copy1", Owned: true}
					}
					if mode == "lost" {
						return Result{Error: "network"}
					}
					return Result{Error: "conflict"}
				case "trash":
					return Result{Status: "OK"}
				default:
					t.Fatal(q.Op)
					return Result{}
				}
			})
			if err := p.accounts.Put(account.Account{Provider: share.Xunlei, UID: "8", Token: strings.Repeat("d", 32)}); err != nil {
				t.Fatal(err)
			}
			ctx := engine.WithSourcePersister(parent, func(b json.RawMessage) error {
				if mode == "offline" {
					return errors.New("disk full")
				}
				last = append(json.RawMessage(nil), b...)
				current = task{}
				return json.Unmarshal(last, &current)
			})
			if _, err := p.Resolve(ctx, raw, false); err == nil {
				t.Fatal("不应继续下载")
			}
			bg := context.Background()
			switch mode {
			case "offline":
				if len(calls) != 1 || calls[0] != "link" {
					t.Fatal("不能在本地记账时不应转存")
				}
			case "conflict":
				if current.Pending || len(last) == 0 || p.Finish(bg, last) != nil || len(calls) != 2 {
					t.Fatal("同名冲突不应误报发生了转存")
				}
			case "lost":
				if _, err := p.Resolve(bg, last, true); !errors.Is(err, errPending) || !current.Pending || len(calls) != 2 {
					t.Fatal("不能在回执丢失时重复转存")
				}
				if !errors.Is(p.Finish(bg, last), staging.ErrRetained) || len(calls) != 2 {
					t.Fatal("必须保留并提醒核对")
				}
			case "cancelAfterSend":
				if current.Pending || len(current.Receipt) == 0 || p.Finish(bg, last) != nil || !reflect.DeepEqual(calls, []string{"link", "stage", "trash"}) {
					t.Fatal("取消时收到的回执仍应保存，移除后可以安全回收", calls)
				}
			}
		})
	}
}
