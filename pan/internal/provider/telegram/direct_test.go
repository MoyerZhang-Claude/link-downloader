package telegram

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"strings"
	"testing"
	"time"

	"github.com/gotd/td/bin"
	"github.com/gotd/td/tg"

	"pandl/internal/account"
)

func TestPrivateChoiceIsExplicitAndEphemeral(t *testing.T) {
	m := testManager(t)
	ctx := context.Background()
	srv := &fakeTG{answer: func(in bin.Encoder) (bin.Encoder, error) {
		ds := fakeDialogs()
		for _, u := range []*tg.User{
			{ID: 3, AccessHash: 33, FirstName: "没有用户名"},
			{ID: 4, AccessHash: 44, Deleted: true},
			{ID: 5, AccessHash: 55, Min: true},
			{ID: 6, FirstName: "没有访问凭证"},
		} {
			ds.Users = append(ds.Users, u)
			ds.Dialogs = append(ds.Dialogs, &tg.Dialog{Peer: &tg.PeerUser{UserID: u.ID}, TopMessage: 88})
		}
		ds.Dialogs = append(ds.Dialogs, ds.Dialogs[0])
		return ds, nil
	}}
	api := tg.NewClient(srv)
	ds, err := m.dialogs(ctx, api)
	if err != nil || len(ds) != 3 || len(m.store.choices) != 0 {
		t.Fatalf("默认列表不能生成私聊入口：%v %v", ds, err)
	}
	ds, err = m.dialogsFor(ctx, api, true)
	if err != nil || len(ds) != 2 || ds[0].Title != fakeFriend.FirstName || ds[0].Date != 1000 || ds[1].Title != "没有用户名" {
		t.Fatalf("私聊列表：%v %v", ds, err)
	}
	for _, d := range ds {
		if d.Kind != kindDirect || d.ID != 0 || d.Token == "" || d.URL != "" {
			t.Fatal("私聊应只有临时标识")
		}
		p, login, err := m.store.choice(d.Token)
		if err != nil || p.url() != "" || login.user != 1 || p.Hash == 0 || p.Title != d.Title {
			t.Fatalf("私聊入口已失效：%v", err)
		}
		m.store.putPeers(p)
	}
	if _, _, err = m.store.choice(fakeFriend.Username); err == nil {
		t.Fatal("不能直接用用户名打开")
	}
	if _, ok := m.store.peer(peerNameKey(fakeFriend.Username)); ok {
		t.Fatal("私聊写进了频道缓存")
	}
	other, err := m.dialogsFor(ctx, api, true)
	if err != nil || other[0].Token != ds[0].Token || ds[0].Token == ds[1].Token {
		t.Fatal("同一轮选择必须可去重，不能串对话")
	}
	loaded, err := openStore(m.store.path, plain{})
	if err != nil || len(loaded.choices) != 0 {
		t.Fatal("私聊记录不应出现在重新加载的登录信息里")
	}
	if b, err := os.ReadFile(m.store.path); err != nil || bytes.Contains(b, []byte(ds[0].Token)) {
		t.Fatal("临时选择不能落盘")
	}
	m.store.expireChoices(time.Now().Add(sessionTTL + time.Minute))
	if _, _, err = m.store.choice(ds[0].Token); !errors.Is(err, errChooseAgain) {
		t.Fatal("过期私聊仍可打开")
	}
}

func TestPrivateOpenProtectionAndAccount(t *testing.T) {
	m := testManager(t)
	login := m.store.currentLogin()
	d, _ := m.store.rememberChoice(login, fakeFriend)
	p, _, _ := m.store.choice(d.Token)
	blocked := true
	srv := &fakeTG{answer: func(in bin.Encoder) (bin.Encoder, error) {
		switch r := in.(type) {
		case *tg.UsersGetFullUserRequest:
			if u, ok := r.ID.(*tg.InputUser); !ok || u.UserID != fakeFriend.ID || u.AccessHash != fakeFriend.AccessHash {
				t.Fatal("私聊用户不匹配")
			}
			return &tg.UsersUserFull{FullUser: tg.UserFull{ID: fakeFriend.ID, NoforwardsPeerEnabled: blocked}, Users: []tg.UserClass{fakeFriend}}, nil
		case *tg.MessagesGetSearchCountersRequest:
			if u, ok := r.Peer.(*tg.InputPeerUser); !ok || u.UserID != fakeFriend.ID || u.AccessHash != fakeFriend.AccessHash {
				t.Fatal("统计的对话不匹配")
			}
			if len(r.Filters) != len(Kinds) {
				t.Fatal("分类遗漏")
			}
			return &tg.MessagesSearchCounterVector{Elems: []tg.MessagesSearchCounter{
				{Filter: &tg.InputMessagesFilterPhotos{}, Count: 12},
				{Filter: &tg.InputMessagesFilterGif{}, Count: 5},
			}}, nil
		}
		return nil, fmt.Errorf("意外的请求 %T", in)
	}}
	api := tg.NewClient(srv)
	ctx := context.Background()
	if _, err := m.openDirect(ctx, api, p, login); !errors.Is(err, errProtected) || len(srv.calls) != 1 {
		t.Fatalf("不能扫描开启保护的对话：%v", err)
	}
	blocked = false
	res, err := m.openDirect(ctx, api, p, login)
	if err != nil || res.Kind != kindDirect || res.URL != "" || res.PeerID != 0 || res.Counts[KindPhoto] != 12 || res.Counts[KindGIF] != 5 {
		t.Fatalf("选择私聊后读取统计：%+v %v", res, err)
	}
	if _, err = m.session(res.SessionID); err != nil {
		t.Fatal(err)
	}
	m.store.beginLogout()
	if _, _, err = m.store.choice(d.Token); err == nil || m.sessionActive(m.sessions[res.SessionID]) || m.store.checkOwner(1) == nil {
		t.Fatal("退出账号时，不能等服务器响应后才撤销私聊权限")
	}
	if err = m.store.clearLogin(); err != nil {
		t.Fatal(err)
	}
	if err = m.store.setUser(&User{ID: 1}); err != nil {
		t.Fatal(err)
	}
	if _, err = m.session(res.SessionID); err == nil {
		t.Fatal("重新登录后不能沿用旧的私聊结果")
	}
	if _, _, err = m.store.choice(d.Token); err == nil {
		t.Fatal("重新登录后不能沿用旧的私聊入口")
	}
	if _, ok := m.store.rememberChoice(login, fakeFriend); ok {
		t.Fatal("旧的对话列表请求返回太迟，不应获得当前账号的临时标识")
	}
}

func TestPrivateQueueAndRefresh(t *testing.T) {
	m := testManager(t)
	prot, err := account.NewKeyProtector(make([]byte, 32))
	if err != nil {
		t.Fatal(err)
	}
	m.store.prot = prot
	login := m.store.currentLogin()
	d, _ := m.store.rememberChoice(login, fakeFriend)
	p, _, _ := m.store.choice(d.Token)
	sess := m.newSession(p, "")
	msg := photoMessage(456, &tg.PeerUser{UserID: p.ID})
	msg.Message = "敏感正文"
	it := itemFromMessage(p, msg)
	sess.add([]*Item{it})
	reqs, errs, err := m.TaskRequests(sess.id, []string{it.ID}, "out")
	if err != nil || len(errs) != 0 || len(reqs) != 1 || reqs[0].Size != 9500 {
		t.Fatalf("私聊照片入队：%v %v", errs, err)
	}
	raw := reqs[0].Source
	var envelope sealedSource
	if json.Unmarshal(raw, &envelope) != nil || envelope.Private == "" || len(envelope.Sealed) == 0 || strings.Contains(string(raw), "peer") {
		t.Fatal("私聊任务应加密保存")
	}
	src, err := m.store.decodeSource(raw)
	if err != nil || src.Owner != login.user || src.Peer.Title != "" || src.Peer.Username != "" || src.Peer.ID != p.ID || src.Photo != "y" {
		t.Fatalf("私聊任务解析：%v", err)
	}
	if reqs[0].Name != "Telegram ["+src.privateKey()[:12]+"].jpg" || src.privateKey() == it.source(p, 8).privateKey() {
		t.Fatal("私聊文件名不能带正文、消息号或对方名字，换账号后同消息号也不能混用")
	}
	plain, _ := json.Marshal(src)
	if _, err = m.store.decodeSource(plain); err == nil {
		t.Fatal("不能从明文导入私聊任务")
	}
	loc, ok := src.location().(*tg.InputPhotoFileLocation)
	if !ok || loc.ThumbSize != "y" || loc.ID != 5678 || loc.AccessHash != 9876 {
		t.Fatal("下载应使用最大尺寸")
	}
	thumb, dc := it.thumbnailLocation()
	if th, ok := thumb.(*tg.InputPhotoFileLocation); !ok || th.ThumbSize != "m" || dc != 3 {
		t.Fatal("预览与下载的尺寸应分开")
	}
	fresh := photoMessage(456, &tg.PeerUser{UserID: p.ID})
	fresh.Media.(*tg.MessageMediaPhoto).Photo.(*tg.Photo).FileReference = []byte("fresh")
	for _, bad := range []*tg.Message{
		photoMessage(456, &tg.PeerUser{UserID: p.ID + 1}),
		photoMessage(456, &tg.PeerChannel{ChannelID: p.ID}),
		photoMessage(457, &tg.PeerUser{UserID: p.ID}),
	} {
		if _, err = src.refreshed([]tg.MessageClass{bad}); err == nil {
			t.Fatal("不能串对话或消息")
		}
	}
	next, err := src.refreshed([]tg.MessageClass{fresh})
	if err != nil || string(next.FileRef) != "fresh" || src.privateKey() != next.privateKey() {
		t.Fatal("刷新引用失败")
	}
	saved, err := m.store.encodeSource(next)
	if err != nil || bytes.Equal(raw, saved) || !bytes.Contains(saved, []byte(envelope.Private)) {
		t.Fatal("续传应继续加密并保留去重标识")
	}
	fresh.Noforwards = true
	if _, err := src.refreshed([]tg.MessageClass{fresh}); !errors.Is(err, errProtected) {
		t.Fatal("不能恢复受保护的任务")
	}
	if err = m.store.setUser(&User{ID: 8}); err != nil {
		t.Fatal(err)
	}
	if _, err = NewResolver(m).Resolve(context.Background(), raw, true); err == nil || !strings.Contains(err.Error(), "发起") {
		t.Fatalf("账号变化应阻止续传：%v", err)
	}
	if _, _, err = m.TaskRequests(sess.id, []string{it.ID}, "out"); err == nil {
		t.Fatal("账号变化应阻止继续提交私聊任务")
	}
}
