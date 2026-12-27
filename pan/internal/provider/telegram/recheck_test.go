package telegram

import (
	"context"
	"errors"
	"fmt"
	"strings"
	"sync"
	"testing"
	"testing/synctest"
	"time"

	"github.com/gotd/td/bin"
	"github.com/gotd/td/tg"

	"pandl/internal/engine"
)

// 只许向普通群请求历史。该群两条相册消息中间可能夹着本账号的其他对话消息号。
func TestBasicGroupAlbumStaysWithinPeer(t *testing.T) {
	m := testManager(t)
	s := m.newSession(Peer{Kind: kindChat, ID: 42, Title: "普通群"}, "")
	group := &tg.PeerChat{ChatID: 42}
	first, second := photoMessage(25, group), photoMessage(108, group)
	other := photoMessage(26, &tg.PeerUser{UserID: 42})
	for _, msg := range []*tg.Message{first, second, other} {
		msg.SetGroupedID(87)
	}
	srv := &fakeTG{answer: func(in bin.Encoder) (bin.Encoder, error) {
		r, ok := in.(*tg.MessagesGetHistoryRequest)
		if !ok || r.OffsetID != 25 || r.AddOffset != -10 || r.Limit != 19 {
			return nil, fmt.Errorf("必须限定群并围绕目标消息读取：%T", in)
		}
		if p, ok := r.Peer.(*tg.InputPeerChat); !ok || p.ChatID != 42 {
			return nil, errors.New("群不匹配")
		}
		return &tg.MessagesMessages{Chats: []tg.ChatClass{&tg.Chat{ID: 42, Title: "普通群", Photo: &tg.ChatPhotoEmpty{}}},
			Messages: []tg.MessageClass{second, other, first, photoMessage(24, group)}}, nil
	}}
	items, err := m.postItems(context.Background(), tg.NewClient(srv), s, 25)
	if err != nil || len(items) != 2 || items[0].MsgID != 25 || items[1].MsgID != 108 || len(srv.calls) != 1 {
		t.Fatalf("不应读取其他对话，也不能漏掉本群相册项：%v %v", items, err)
	}
}

func TestRecheckChannelAttachment(t *testing.T) {
	m := testManager(t)
	login := m.store.currentLogin()
	p := Peer{Kind: kindChannel, ID: 30, Hash: 222}
	msg := photoMessage(200, &tg.PeerChannel{ChannelID: p.ID})
	src := itemFromMessage(p, msg).source(p, 0)
	channel := &tg.Channel{ID: p.ID, AccessHash: p.Hash, Photo: &tg.ChatPhotoEmpty{}}
	var chat tg.ChatClass = channel
	messages := []tg.MessageClass{msg}
	srv := &fakeTG{answer: func(in bin.Encoder) (bin.Encoder, error) {
		r, ok := in.(*tg.ChannelsGetMessagesRequest)
		if !ok || len(r.ID) != 1 || r.ID[0].(*tg.InputMessageID).ID != src.MsgID {
			return nil, fmt.Errorf("消息请求不正确：%T", in)
		}
		return &tg.MessagesMessages{Chats: []tg.ChatClass{chat}, Messages: messages}, nil
	}}
	api := tg.NewClient(srv)
	check := func(want error) {
		t.Helper()
		got, err := m.recheck(context.Background(), api, login, src)
		if !errors.Is(err, want) || (err == nil && string(got.FileRef) != "fresh") {
			t.Fatalf("附件核对：%v，预期 %v", err, want)
		}
	}
	// 旧引用尚未失效，消息已被删除、替换时也必须停止。频道自己开的内容保护、定时清旧帖不拦。
	photo := msg.Media.(*tg.MessageMediaPhoto).Photo.(*tg.Photo)
	photo.FileReference = []byte("fresh")
	check(nil)
	channel.Noforwards, msg.Noforwards, msg.TTLPeriod = true, true, 2592000
	msg.RestrictionReason = []tg.RestrictionReason{{Platform: "all", Reason: "porn", Text: "限制说明"}}
	check(nil)
	photo.FileReference = []byte("fresh")
	msg.Media.(*tg.MessageMediaPhoto).TTLSeconds = 3
	check(errOnce)
	msg.Media.(*tg.MessageMediaPhoto).TTLSeconds, msg.Media.(*tg.MessageMediaPhoto).Flags = 0, 0
	chat = &tg.ChannelForbidden{ID: p.ID}
	check(errInaccessible)
	chat = channel
	photo.ID++
	check(errMediaChanged)
	messages = nil
	check(errMediaChanged)
	if srv.count("ChannelsGetMessages") != 6 { // 每次核对都重新问
		t.Fatal("重新开始后不应复用旧的授权结果")
	}
}

// 机器人、群里的视频常被定时删掉。选中时消息还在、排队时没了的，用当时拿到的文件信息接着下。Telegram 不认了要照实报，不能算下好了。
// 和真人的私聊里，对方删了就停。
func TestDeletedWhileQueued(t *testing.T) {
	for _, c := range []struct {
		p    Peer
		from tg.PeerClass
		chat tg.ChatClass
		keep bool
	}{
		{Peer{Kind: kindBot, ID: fakeBot.ID, Hash: fakeBot.AccessHash}, &tg.PeerUser{UserID: fakeBot.ID}, nil, true},
		{Peer{Kind: kindChannel, ID: 30, Hash: 5}, &tg.PeerChannel{ChannelID: 30}, &tg.Channel{ID: 30, AccessHash: 5, Photo: &tg.ChatPhotoEmpty{}}, true},
		{Peer{Kind: kindChat, ID: 32}, &tg.PeerChat{ChatID: 32}, &tg.Chat{ID: 32, Photo: &tg.ChatPhotoEmpty{}}, true},
		{Peer{Kind: kindDirect, ID: fakeFriend.ID, Hash: fakeFriend.AccessHash}, &tg.PeerUser{UserID: fakeFriend.ID}, nil, false},
	} {
		m := testManager(t)
		login := m.store.currentLogin()
		msg := protectedVideo(105, c.from)
		msg.Noforwards = false
		src := itemFromMessage(c.p, msg).source(c.p, login.user)
		var left []tg.MessageClass
		srv := &fakeTG{answer: func(in bin.Encoder) (bin.Encoder, error) {
			switch r := in.(type) {
			case *tg.UsersGetFullUserRequest:
				u := fakeBot
				if c.p.Kind == kindDirect {
					u = fakeFriend
				}
				return &tg.UsersUserFull{FullUser: tg.UserFull{ID: c.p.ID}, Users: []tg.UserClass{u}}, nil
			case *tg.MessagesGetHistoryRequest, *tg.ChannelsGetMessagesRequest:
				out := &tg.MessagesMessages{Messages: left}
				if c.chat != nil {
					out.Chats = []tg.ChatClass{c.chat}
				}
				return out, nil
			default:
				return nil, fmt.Errorf("意外的请求 %T", r)
			}
		}}
		api := tg.NewClient(srv)
		// 消息没了，或者被机器人改成了别的视频
		other := protectedVideo(105, c.from)
		other.Noforwards = false
		other.Media.(*tg.MessageMediaDocument).Document.(*tg.Document).ID++
		for _, left = range [][]tg.MessageClass{nil, {&tg.MessageEmpty{ID: 105}}, {other}} {
			got, err := m.current(context.Background(), api, login, src, false)
			if c.keep && (err != nil || got.DocID != src.DocID || string(got.FileRef) != "ref") || !c.keep && !errors.Is(err, errMediaChanged) {
				t.Errorf("%s：选中的那个文件 %+v %v", c.p.Kind, got, err)
			}
			if _, err = m.current(context.Background(), api, login, src, true); !errors.Is(err, errMediaChanged) {
				t.Errorf("%s：旧的文件信息已经不能用了，要说清楚：%v", c.p.Kind, err)
			}
		}
		// 消息还在：用最新的
		msg.Media.(*tg.MessageMediaDocument).Document.(*tg.Document).FileReference = []byte("fresh")
		left = []tg.MessageClass{msg}
		if got, err := m.current(context.Background(), api, login, src, false); err != nil || string(got.FileRef) != "fresh" {
			t.Errorf("%s：没有换成最新的文件信息：%v", c.p.Kind, err)
		}
	}
}

type deafTG struct{ calls int }

func (d *deafTG) Invoke(ctx context.Context, _ bin.Encoder, _ bin.Decoder) error {
	d.calls++
	<-ctx.Done()
	return ctx.Err()
}

// 线路断了，请求会一直等到重新连上。核对要有时限：到点让出下载名额，按断网处理，过一会儿再试。
func TestRecheckGivesUp(t *testing.T) {
	m := testManager(t)
	login := m.store.currentLogin()
	p := Peer{Kind: kindBot, ID: fakeBot.ID, Hash: fakeBot.AccessHash}
	src := itemFromMessage(p, photoMessage(100, &tg.PeerUser{UserID: p.ID})).source(p, login.user)
	srv := &deafTG{}
	synctest.Test(t, func(t *testing.T) {
		for want := 1; want <= 2; want++ { // 第二次重新去问，不沿用上一次没有回应的
			ctx, cancel := context.WithTimeout(t.Context(), time.Hour)
			start := time.Now()
			_, err := m.current(ctx, tg.NewClient(srv), login, src, false)
			waited := time.Since(start)
			cancel()
			if err == nil || waited < 40*time.Second || waited > 2*time.Minute {
				t.Fatalf("等了 %v：%v", waited, err)
			}
			if err = friendly(err); !engine.NetworkTimeout(err) || !strings.Contains(err.Error(), "连不上 Telegram") {
				t.Fatalf("应该按断网处理：%v", err)
			}
			if srv.calls != want {
				t.Fatalf("问了 %d 次", srv.calls)
			}
		}
	})
}

func TestRecheckBatchesOnlyPendingRequests(t *testing.T) {
	m := testManager(t)
	ctx := context.Background()
	login := m.store.currentLogin()
	p := Peer{Kind: kindDirect, ID: fakeFriend.ID, Hash: fakeFriend.AccessHash}
	to := &tg.PeerUser{UserID: p.ID}
	var srcs []taskSource
	for id := 100; id < 106; id++ {
		srcs = append(srcs, itemFromMessage(p, photoMessage(id, to)).source(p, login.user))
	}
	blocked := false
	srv := &fakeTG{answer: func(in bin.Encoder) (bin.Encoder, error) {
		switch r := in.(type) {
		case *tg.UsersGetFullUserRequest:
			return &tg.UsersUserFull{FullUser: tg.UserFull{ID: p.ID, NoforwardsMyEnabled: blocked}, Users: []tg.UserClass{fakeFriend}}, nil
		case *tg.MessagesGetHistoryRequest:
			if id, ok := r.Peer.(*tg.InputPeerUser); !ok || id.UserID != p.ID {
				return nil, errInaccessible
			}
			out := &tg.MessagesMessages{}
			for id := r.MinID + 1; id < r.MaxID; id++ {
				out.Messages = append(out.Messages, photoMessage(id, to))
			}
			return out, nil
		}
		return nil, fmt.Errorf("意外请求：%T", in)
	}}
	api := tg.NewClient(srv)
	synctest.Test(t, func(t *testing.T) {
		// 第一个发起核对的任务若被暂停，同批次的其他任务仍能继续。
		first, cancel := context.WithCancel(ctx)
		defer cancel()
		var wg sync.WaitGroup
		wg.Add(1)
		go func() {
			defer wg.Done()
			if _, err := m.recheck(first, api, login, srcs[0]); !errors.Is(err, context.Canceled) {
				t.Errorf("暂停同批任务：%v", err)
			}
		}()
		synctest.Wait()
		for _, src := range srcs {
			wg.Add(1)
			go func() {
				defer wg.Done()
				got, err := m.recheck(ctx, api, login, src)
				if err != nil || got.MsgID != src.MsgID {
					t.Errorf("并发核对：%d %v", src.MsgID, err)
				}
			}()
		}
		synctest.Wait()
		cancel()
		wg.Wait()
	})
	if srv.count("UsersGetFullUser") != 1 || srv.count("MessagesGetHistory") != 1 {
		t.Fatalf("同一私聊的并发核对应该合并：%v", srv.calls)
	}
	blocked = true
	if _, err := m.recheck(ctx, api, login, srcs[0]); !errors.Is(err, errProtected) || srv.count("MessagesGetHistory") != 1 {
		t.Fatalf("继续时对方开启内容保护，必须停止：%v", err)
	}
	cancelled, cancel := context.WithCancel(ctx)
	cancel()
	if _, err := m.recheck(cancelled, api, login, srcs[0]); !errors.Is(err, context.Canceled) {
		t.Fatal("应当停止已取消任务")
	}
	if err := m.store.setUser(&User{ID: 9}); err != nil {
		t.Fatal(err)
	}
	if _, err := m.recheck(ctx, api, m.store.currentLogin(), srcs[0]); !errors.Is(err, ErrNotLoggedIn) || len(srv.calls) != 3 {
		t.Fatal("切换账号后不允许请求原账号的私聊")
	}
}

type authEvents struct{ lost int }

func (*authEvents) ScanProgress(ScanProgress) {}
func (e *authEvents) AuthLost()               { e.lost++ }

func TestAuthLostInvalidatesPrivateStateOnce(t *testing.T) {
	m := testManager(t)
	events := &authEvents{}
	m.SetEvents(events)
	first := m.store.currentLogin()
	d, _ := m.store.rememberChoice(first, fakeFriend)
	p, _, _ := m.store.choice(d.Token)
	s := m.newSession(p, "")
	m.authLost(nil, first)
	m.authLost(nil, first)
	if _, _, err := m.store.choice(d.Token); err == nil || m.sessions[s.id] != nil || m.store.user() != nil || events.lost != 1 {
		t.Fatal("失效时必须立刻清除私聊、对话和账户，且只通知一次")
	}
	if err := m.store.setUser(&User{ID: 8}); err != nil {
		t.Fatal(err)
	}
	next := m.store.currentLogin()
	d, _ = m.store.rememberChoice(next, fakeFriend)
	m.authLost(nil, first)
	if _, _, err := m.store.choice(d.Token); err != nil || events.lost != 1 || m.store.currentLogin() != next {
		t.Fatal("旧连接迟到的错误不能清除新账号的对话")
	}
}
