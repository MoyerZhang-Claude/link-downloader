package telegram

import (
	"context"
	"errors"
	"math"
	"slices"
	"sync"
	"time"

	"github.com/gotd/td/tg"
)

var errInaccessible = errors.New("已无法访问这个 Telegram 对话，请确认账号仍有读取权限")

// 一对一私聊的内容保护标在用户上，不一定标在每条消息上。
func checkUser(ctx context.Context, api *tg.Client, p Peer) (*tg.User, error) {
	u, err := api.UsersGetFullUser(ctx, &tg.InputUser{UserID: p.ID, AccessHash: p.Hash})
	if err != nil {
		return nil, err
	}
	if u.FullUser.ID != p.ID {
		return nil, errInaccessible
	}
	if p.guarded() && (u.FullUser.NoforwardsMyEnabled || u.FullUser.NoforwardsPeerEnabled) {
		return nil, errProtected
	}
	for _, user := range u.Users {
		if v, ok := user.(*tg.User); ok && v.ID == p.ID && !v.Deleted && !v.Self && v.Bot == (p.Kind == kindBot) {
			return v, nil
		}
	}
	return nil, errInaccessible
}

// 从本次读取附带的对话信息核对访问权限。只有缺失或含精简信息时才另取一次。
func (m *Manager) checkChats(ctx context.Context, api *tg.Client, p Peer, chats []tg.ChatClass) error {
	if p.private() {
		return nil
	}
	check := func(c tg.ChatClass) (bool, error) {
		if c.GetID() != p.ID {
			return false, nil
		}
		switch v := c.(type) {
		case *tg.Chat:
			if p.Kind != kindChat {
				return false, nil
			}
			if v.Left || v.Deactivated {
				return true, errInaccessible
			}
			return true, nil
		case *tg.Channel:
			if p.Kind == kindChat {
				return false, nil
			}
			return !v.Min, nil
		case *tg.ChatForbidden:
			if p.Kind == kindChat {
				return true, errInaccessible
			}
		case *tg.ChannelForbidden:
			if p.Kind != kindChat {
				return true, errInaccessible
			}
		}
		return false, nil
	}
	for _, c := range chats {
		if ok, err := check(c); ok {
			return err
		}
	}
	c, err := m.fetchChat(ctx, api, p)
	if err != nil {
		return err
	}
	if ok, err := check(c); ok {
		return err
	}
	return errInaccessible
}

// history 的请求和响应都要限定在同一个会话。
func (m *Manager) history(ctx context.Context, api *tg.Client, p Peer, req *tg.MessagesGetHistoryRequest) ([]tg.MessageClass, error) {
	req.Peer = inputPeer(p)
	r, err := api.MessagesGetHistory(ctx, req)
	if err != nil {
		return nil, err
	}
	return m.checkedMessages(ctx, api, p, r)
}

func (m *Manager) checkedMessages(ctx context.Context, api *tg.Client, p Peer, r tg.MessagesMessagesClass) ([]tg.MessageClass, error) {
	mm, ok := r.AsModified()
	if !ok {
		return nil, nil
	}
	if err := m.checkChats(ctx, api, p, mm.GetChats()); err != nil {
		return nil, err
	}
	var msgs []tg.MessageClass
	for _, mc := range mm.GetMessages() {
		if p.owns(mc) {
			msgs = append(msgs, mc)
		}
	}
	return msgs, nil
}

// getMessages 只向所选对话取消息。普通群、用户、机器人、收藏夹共用消息号，
// 不用不带 peer 的 messages.getMessages，即使查找相邻相册项也不能读到别处的消息。
func (m *Manager) getMessages(ctx context.Context, api *tg.Client, p Peer, ids []int) ([]tg.MessageClass, error) {
	if len(ids) == 0 {
		return nil, nil
	}
	if p.Kind == kindDirect || p.Kind == kindBot {
		if _, err := checkUser(ctx, api, p); err != nil {
			return nil, err
		}
	} else if p.Kind == kindSaved && p.ID != m.store.currentLogin().user {
		return nil, errInaccessible
	}
	ids = slices.Clone(ids)
	slices.Sort(ids)
	ids = slices.Compact(ids)
	if ids[0] <= 0 || ids[len(ids)-1] > math.MaxInt32 {
		return nil, errInaccessible
	}
	var out []tg.MessageClass
	for firstPage := true; len(ids) > 0; firstPage = false {
		if !firstPage {
			// 稀疏的消息号可能需要多次读历史，避免一口气请求很多页。
			select {
			case <-ctx.Done():
				return nil, ctx.Err()
			case <-time.After(200 * time.Millisecond):
			}
		}
		n := min(len(ids), scanPage)
		var msgs []tg.MessageClass
		var err error
		if p.Kind == kindChat || p.private() {
			// 连续的几条可以共用一次历史读取；不为稀疏的消息号翻整本聊天记录。
			for n > 1 && ids[n-1]-ids[0] >= scanPage {
				n--
			}
			first, last := ids[0], ids[n-1]
			before := 0
			if last < math.MaxInt32 {
				before = last + 1
			}
			msgs, err = m.history(ctx, api, p, &tg.MessagesGetHistoryRequest{
				OffsetID: before, MaxID: before, MinID: first - 1, Limit: last - first + 1,
			})
		} else {
			in := make([]tg.InputMessageClass, n)
			for i, id := range ids[:n] {
				in[i] = &tg.InputMessageID{ID: id}
			}
			r, e := api.ChannelsGetMessages(ctx, &tg.ChannelsGetMessagesRequest{
				Channel: &tg.InputChannel{ChannelID: p.ID, AccessHash: p.Hash}, ID: in,
			})
			if e != nil {
				return nil, e
			}
			msgs, err = m.checkedMessages(ctx, api, p, r)
		}
		if err != nil {
			return nil, err
		}
		for _, mc := range msgs {
			if slices.Contains(ids[:n], mc.GetID()) {
				out = append(out, mc)
			}
		}
		ids = ids[n:]
	}
	return out, nil
}

// 一批小文件通常同时开始。短暂合并同一账号、同一对话的待发请求。
// 发出前即从 pending 摘除，不复用上次下载的权限判断或旧的文件引用。
type messageChecks struct {
	mu      sync.Mutex
	pending map[checkKey]*checkBatch
}
type checkKey struct {
	login    loginStamp
	kind     string
	id, hash int64
}
type checkBatch struct {
	done    chan struct{}
	cancel  context.CancelFunc
	ids     []int
	waiters int
	msgs    []tg.MessageClass
	err     error
}

// current 是这次下载要用的文件信息。旧引用仍有效不代表仍有权下载，也不保证这条消息没有被替换：开始和恢复都重新读一遍消息。
// 机器人、群里的视频常被定时删掉。选中时消息还在、排队时才没了的，用当时拿到的文件信息接着下，还是选中的那个文件。
// Telegram 也不认那份信息了（refresh），才是真的拿不到，照实报。和真人的私聊里，对方删了就停。
func (m *Manager) current(ctx context.Context, api *tg.Client, login loginStamp, src taskSource, refresh bool) (taskSource, error) {
	next, err := m.recheck(ctx, api, login, src)
	if errors.Is(err, errMediaChanged) && !refresh && !src.Peer.guarded() && len(src.FileRef) > 0 {
		return src, nil
	}
	return next, err
}

func (m *Manager) recheck(ctx context.Context, api *tg.Client, login loginStamp, src taskSource) (taskSource, error) {
	if err := ctx.Err(); err != nil {
		return taskSource{}, err
	}
	if login.user == 0 || m.store.currentLogin() != login || (src.Peer.Kind == kindDirect && src.Owner != login.user) {
		return taskSource{}, ErrNotLoggedIn
	}
	key := checkKey{login, src.Peer.Kind, src.Peer.ID, src.Peer.Hash}
	q := &m.checks
	q.mu.Lock()
	if q.pending == nil {
		q.pending = map[checkKey]*checkBatch{}
	}
	b := q.pending[key]
	if b == nil || len(b.ids) >= scanPage {
		// 线路断了，请求会一直等到重新连上：到点就当作断网，让出下载名额，过一会儿再试。Telegram 要求等的（最多 30 秒）等得完
		bctx, cancel := context.WithTimeout(context.WithoutCancel(ctx), time.Minute)
		b = &checkBatch{done: make(chan struct{}), cancel: cancel}
		q.pending[key] = b
		time.AfterFunc(80*time.Millisecond, func() {
			defer close(b.done)
			defer b.cancel()
			q.mu.Lock()
			if q.pending[key] == b {
				delete(q.pending, key)
			}
			q.mu.Unlock()
			if err := bctx.Err(); err != nil {
				b.err = err
				return
			}
			if m.store.currentLogin() != login {
				b.err = ErrNotLoggedIn
				return
			}
			b.msgs, b.err = m.getMessages(bctx, api, src.Peer, b.ids)
		})
	}
	b.ids = append(b.ids, src.MsgID)
	b.waiters++
	q.mu.Unlock()
	select {
	case <-ctx.Done():
		q.mu.Lock()
		b.waiters--
		if b.waiters == 0 {
			if q.pending[key] == b {
				delete(q.pending, key)
			}
			b.cancel()
		}
		q.mu.Unlock()
		return taskSource{}, ctx.Err()
	case <-b.done:
		if err := ctx.Err(); err != nil {
			return taskSource{}, err
		}
		if b.err != nil {
			return taskSource{}, b.err
		}
		if m.store.currentLogin() != login {
			return taskSource{}, ErrNotLoggedIn
		}
		return src.refreshed(b.msgs)
	}
}
