package telegram

import (
	"context"
	"crypto/rand"
	"encoding/base64"
	"encoding/hex"
	"errors"
	"fmt"
	"log"
	"slices"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/gotd/td/telegram/thumbnail"
	"github.com/gotd/td/tg"
	"github.com/gotd/td/tgerr"
)

// 打开的频道多久没用就丢弃。
const sessionTTL = 30 * time.Minute

// 一次扫描最多读多少条（防止误点「全部扫描」读几十万条）。
const maxScanItems = 50000

// 每页条数（messages.search 一次最多 100 条）。
const scanPage = 100

// 查「我的 Telegram 对话」时最多读多少个对话。
const maxDialogs = 3000

// 对话类型
const (
	kindChannel = "channel" // 频道
	kindGroup   = "group"   // 超级群
	kindChat    = "chat"    // 普通群
	kindBot     = "bot"     // 和机器人的私聊
	kindSaved   = "saved"   // 自己的收藏夹（Saved Messages）
)

// 收藏夹在界面里的名字，也是保存文件的文件夹名。
const savedTitle = "收藏夹"

// Events 由外壳实现（可选）：扫描进度和登录失效通知。
type Events interface {
	ScanProgress(p ScanProgress)
	AuthLost()
}

// ScanProgress 是「扫描全部」时的进度。
type ScanProgress struct {
	SessionID string `json:"sessionId"`
	Kind      string `json:"kind"`
	Loaded    int    `json:"loaded"`
	Total     int    `json:"total"`
}

// SetEvents 设置事件接收者。
func (m *Manager) SetEvents(e Events) {
	m.sessMu.Lock()
	m.events = e
	m.sessMu.Unlock()
}

type chanSession struct {
	id       string
	peer     Peer
	login    loginStamp
	title    string
	url      string
	lastUsed time.Time

	mu       sync.Mutex
	items    map[int]*Item       // 消息号 → 文件
	readOnly map[int]bool        // 仅记已展示的只读行编号，权限变化后通知界面撤下
	scans    map[string]*scanPos // 分类 → 扫到哪里了
	albums   map[string]string   // 相册 ID → 说明文字
	scanned  int                 // 正在进行的扫描数（扫描中不回收）
}

type scanPos struct {
	offset int // 下一页从哪条消息往前读（0 = 从最新的开始）
	loaded int // 扫到的文件数
	msgs   int // 扫过的消息数（和 Telegram 给的总数比，判断扫完没有）
	total  int
	done   bool
}

func (s *chanSession) inputPeer() tg.InputPeerClass { return inputPeer(s.peer) }

func inputPeer(p Peer) tg.InputPeerClass {
	switch p.Kind {
	case kindChat:
		return &tg.InputPeerChat{ChatID: p.ID}
	case kindBot, kindDirect:
		return &tg.InputPeerUser{UserID: p.ID, AccessHash: p.Hash}
	case kindSaved:
		return &tg.InputPeerSelf{}
	}
	return &tg.InputPeerChannel{ChannelID: p.ID, AccessHash: p.Hash}
}

// 私聊和收藏夹的消息没有链接。消息号还与其他私聊、普通群共用，必须核对所属对话。
func (p Peer) private() bool { return p.Kind == kindBot || p.Kind == kindSaved || p.Kind == kindDirect }

func (p Peer) owns(mc tg.MessageClass) bool {
	msg, ok := mc.(*tg.Message)
	if !ok {
		return false
	}
	switch id := msg.PeerID.(type) {
	case *tg.PeerUser:
		return p.private() && p.ID == id.UserID
	case *tg.PeerChat:
		return p.Kind == kindChat && p.ID == id.ChatID
	case *tg.PeerChannel:
		return !p.private() && p.Kind != kindChat && p.ID == id.ChannelID
	}
	return false
}

// target 是链接指向的对话，和它的最新信息（标题、头像……）。
type target struct {
	Peer
	chat tg.ChatClass // 频道、群组
	user *tg.User     // 机器人
}

// OpenResult 是打开一个频道链接的结果。
type OpenResult struct {
	SessionID  string         `json:"sessionId"`
	URL        string         `json:"url"` // 频道链接（公开频道、机器人 t.me/用户名，私有的 t.me/c/ID，收藏夹 tg://saved）
	PeerID     int64          `json:"peerId"`
	Kind       string         `json:"kind"` // channel / group / chat / bot / saved
	Title      string         `json:"title"`
	Username   string         `json:"username,omitempty"`
	About      string         `json:"about,omitempty"`
	Members    int            `json:"members,omitempty"`
	Avatar     string         `json:"avatar,omitempty"` // 头像（JPEG data URI）
	Noforwards bool           `json:"noforwards,omitempty"`
	Counts     map[string]int `json:"counts"` // 分类 → 条数
	Post       int            `json:"post,omitempty"`
	PostItems  []*Item        `json:"postItems,omitempty"` // 链接指向的那条消息里的文件（相册是几个）
	PostError  string         `json:"postError,omitempty"`
	Note       string         `json:"note,omitempty"` // 要提醒用户的话（比如机器人还没把文件发来），界面旁边放一个「重新打开」
}

// Open 打开一个频道链接：查出频道、各类文件的数量，链接指向某条消息时顺便读出这条消息里的文件。
func (m *Manager) Open(ctx context.Context, l Link) (*OpenResult, error) {
	var res *OpenResult
	err := m.call(ctx, func(api *tg.Client) (err error) {
		res, err = m.open(ctx, api, l)
		return err
	})
	return res, err
}

func (m *Manager) open(ctx context.Context, api *tg.Client, l Link) (*OpenResult, error) {
	t, err := m.resolve(ctx, api, l)
	if err != nil {
		return nil, err
	}
	p := t.Peer
	if p.private() {
		l.Post = 0 // 私聊里的消息没有链接；消息号又是所有私聊共用的，照着读会读到别的对话里去
	}
	res := &OpenResult{PeerID: p.ID, URL: p.url(), Kind: p.Kind, Title: p.Title, Username: p.Username,
		Counts: map[string]int{}, Post: l.Post}
	var photo tg.ChatPhotoClass
	switch c := t.chat.(type) {
	case *tg.Channel:
		res.Noforwards = c.Noforwards
		if v, ok := c.GetParticipantsCount(); ok {
			res.Members = v
		}
		photo = c.Photo
	case *tg.Chat:
		res.Noforwards = c.Noforwards
		res.Members = c.ParticipantsCount
		photo = c.Photo
	}
	m.fullInfo(ctx, api, p, res)
	if ph, ok := photo.(*tg.ChatPhoto); ok {
		res.Avatar = m.avatar(ctx, p, ph.PhotoID, ph.DCID, ph.StrippedThumb)
	} else if t.user != nil {
		if ph, ok := t.user.Photo.(*tg.UserProfilePhoto); ok {
			res.Avatar = m.avatar(ctx, p, ph.PhotoID, ph.DCID, ph.StrippedThumb)
		}
	}
	if err := m.counts(ctx, api, p, res); err != nil {
		return nil, err
	}
	res.Note = openNote(p, l, res.Counts)
	sess := m.newSession(p, res.URL)
	res.SessionID = sess.id
	if l.Post > 0 {
		items, err := m.postItems(ctx, api, sess, l.Post)
		if err != nil {
			res.PostError = friendly(err).Error()
		}
		res.PostItems = items
	}
	return res, nil
}

// openNote 是打开机器人、收藏夹时要提醒的话（不需要时是空的）。
func openNote(p Peer, l Link, counts map[string]int) string {
	files := 0
	for _, n := range counts {
		files += n
	}
	switch {
	case p.Kind == kindBot && l.Start != "":
		return "这是机器人的取件链接：先在 Telegram 里点开它、按「开始」，等机器人把文件发来，再点「重新打开」"
	case p.Kind == kindBot && files == 0:
		return "这个机器人还没有给你发过文件：先在 Telegram 里让它把文件发来，再点「重新打开」"
	case p.Kind == kindSaved && files == 0:
		return "收藏夹里还没有可下载的附件。在 Telegram 里把要下载的消息转发到收藏夹（Saved Messages），再点「重新打开」"
	}
	return ""
}

// url 是对话的链接。
func (p Peer) url() string {
	switch {
	case p.Kind == kindDirect:
		return ""
	case p.Kind == kindSaved:
		return SavedURL
	case p.Username != "":
		return "https://t.me/" + p.Username
	}
	return "https://t.me/c/" + strconv.FormatInt(p.ID, 10)
}

// resolve 找到链接对应的对话（ID 和 access_hash 会缓存起来）。
func (m *Manager) resolve(ctx context.Context, api *tg.Client, l Link) (target, error) {
	switch {
	case l.Saved:
		return target{Peer: m.savedPeer()}, nil
	case l.Invite != "":
		return m.resolveInvite(ctx, api, l.Invite)
	case l.Username != "":
		return m.resolveUsername(ctx, api, l.Username)
	case l.Channel != 0:
		return m.resolveChannelID(ctx, api, l.Channel)
	}
	return target{}, errors.New("链接里没有频道信息")
}

func (m *Manager) savedPeer() Peer {
	p := Peer{Kind: kindSaved, Title: savedTitle}
	if u := m.store.user(); u != nil {
		p.ID = u.ID
	}
	return p
}

func (m *Manager) resolveUsername(ctx context.Context, api *tg.Client, name string) (target, error) {
	if p, ok := m.store.peer(peerNameKey(name)); ok {
		if t, err := m.fetch(ctx, api, p); err == nil {
			return t, nil
		}
	}
	m.resolveMu.Lock()
	defer m.resolveMu.Unlock()
	r, err := api.ContactsResolveUsername(ctx, &tg.ContactsResolveUsernameRequest{Username: name})
	if err != nil {
		return target{}, err
	}
	switch pp := r.Peer.(type) {
	case *tg.PeerChannel:
		for _, c := range r.Chats {
			if np, ok := peerFromChat(c); ok && np.ID == pp.ChannelID {
				m.store.putPeers(np)
				return target{Peer: np, chat: c}, nil
			}
		}
	case *tg.PeerUser:
		for _, u := range r.Users {
			if np, ok := peerFromUser(u); ok && np.ID == pp.UserID {
				m.store.putPeers(np)
				return target{Peer: np, user: u.(*tg.User)}, nil
			}
		}
		return target{}, errors.New("这是 Telegram 用户。请从「+ → 我的 Telegram 对话 → 私聊」里选择已有对话，也可以把附件转发到收藏夹再打开")
	case *tg.PeerChat:
		for _, c := range r.Chats {
			if np, ok := peerFromChat(c); ok && np.ID == pp.ChatID {
				return target{Peer: np, chat: c}, nil
			}
		}
	}
	return target{}, errors.New("没有找到这个频道")
}

func (m *Manager) resolveChannelID(ctx context.Context, api *tg.Client, id int64) (target, error) {
	if p, ok := m.store.peer(peerIDKey(id)); ok {
		if t, err := m.fetch(ctx, api, p); err == nil {
			return t, nil
		}
	}
	// 私有频道的链接里只有 ID，没有 access_hash：从「我加入的频道 / 群组」里找
	if _, err := m.dialogs(ctx, api); err != nil {
		return target{}, err
	}
	if p, ok := m.store.peer(peerIDKey(id)); ok {
		return m.fetch(ctx, api, p)
	}
	return target{}, errors.New("没有找到这个私有频道 / 群组：请确认这个 Telegram 账号已经加入了它")
}

func (m *Manager) resolveInvite(ctx context.Context, api *tg.Client, hash string) (target, error) {
	inv, err := api.MessagesCheckChatInvite(ctx, hash)
	if err != nil {
		return target{}, err
	}
	var chat tg.ChatClass
	switch v := inv.(type) {
	case *tg.ChatInviteAlready:
		chat = v.Chat
	case *tg.ChatInvitePeek:
		chat = v.Chat // 可以先预览（不用加入）
	case *tg.ChatInvite:
		what := "频道"
		if !v.Broadcast {
			what = "群组"
		}
		msg := fmt.Sprintf("你还没有加入这个%s「%s」", what, v.Title)
		if v.ParticipantsCount > 0 {
			msg += fmt.Sprintf("（%d 位成员）", v.ParticipantsCount)
		}
		if v.RequestNeeded {
			msg += "，加入要管理员批准"
		}
		return target{}, &friendlyError{msg: msg + "。请先在 Telegram 里点邀请链接加入，再回来解析", err: errors.New("not joined")}
	default:
		return target{}, errors.New("邀请链接无效")
	}
	p, ok := peerFromChat(chat)
	if !ok {
		return target{}, errors.New(rpcMessages["CHANNEL_PRIVATE"])
	}
	m.store.putPeers(p)
	return target{Peer: p, chat: chat}, nil
}

// fetch 用缓存的 ID / access_hash 取对话的最新信息（标题、头像可能改过）。用 ID 查不受用户名查询的次数限制。
func (m *Manager) fetch(ctx context.Context, api *tg.Client, p Peer) (target, error) {
	if p.Kind == kindBot {
		us, err := api.UsersGetUsers(ctx, []tg.InputUserClass{&tg.InputUser{UserID: p.ID, AccessHash: p.Hash}})
		if err != nil {
			return target{}, err
		}
		for _, u := range us {
			if np, ok := peerFromUser(u); ok && np.ID == p.ID {
				m.store.putPeers(np)
				return target{Peer: np, user: u.(*tg.User)}, nil
			}
		}
		return target{}, errors.New("没有找到这个机器人")
	}
	chat, err := m.fetchChat(ctx, api, p)
	if err != nil {
		return target{}, err
	}
	np, ok := peerFromChat(chat)
	if !ok {
		return target{}, errors.New(rpcMessages["CHANNEL_PRIVATE"])
	}
	m.store.putPeers(np)
	return target{Peer: np, chat: chat}, nil
}

// fetchChat 用缓存的 ID / access_hash 取频道的最新信息。
func (m *Manager) fetchChat(ctx context.Context, api *tg.Client, p Peer) (tg.ChatClass, error) {
	var chats tg.MessagesChatsClass
	var err error
	if p.Kind == kindChat {
		chats, err = api.MessagesGetChats(ctx, []int64{p.ID})
	} else {
		chats, err = api.ChannelsGetChannels(ctx, []tg.InputChannelClass{&tg.InputChannel{ChannelID: p.ID, AccessHash: p.Hash}})
	}
	if err != nil {
		return nil, err
	}
	for _, c := range chats.GetChats() {
		if np, ok := peerFromChat(c); ok && np.ID == p.ID {
			return c, nil
		}
		switch c.(type) {
		case *tg.ChannelForbidden, *tg.ChatForbidden:
			return nil, fmt.Errorf("%w：%s", errInaccessible, rpcMessages["CHANNEL_PRIVATE"])
		}
	}
	return nil, errors.New("没有找到这个频道")
}

func peerFromChat(c tg.ChatClass) (Peer, bool) {
	switch v := c.(type) {
	case *tg.Channel:
		if v.Min || v.AccessHash == 0 {
			return Peer{}, false
		}
		k := kindChannel
		if !v.Broadcast {
			k = kindGroup
		}
		return Peer{Kind: k, ID: v.ID, Hash: v.AccessHash, Username: channelUsername(v), Title: v.Title}, true
	case *tg.Chat:
		if v.Deactivated {
			return Peer{}, false
		}
		return Peer{Kind: kindChat, ID: v.ID, Title: v.Title}, true
	}
	return Peer{}, false
}

// peerFromUser 只允许通过链接打开机器人。普通用户由用户在「私聊」里选择。
func peerFromUser(u tg.UserClass) (Peer, bool) {
	v, ok := u.(*tg.User)
	if !ok || !v.Bot || v.Deleted || v.Min || v.AccessHash == 0 {
		return Peer{}, false
	}
	return Peer{Kind: kindBot, ID: v.ID, Hash: v.AccessHash, Username: activeUsername(v.Username, v.Usernames),
		Title: strings.TrimSpace(v.FirstName + " " + v.LastName)}, true
}

func channelUsername(c *tg.Channel) string { return activeUsername(c.Username, c.Usernames) }

func activeUsername(name string, names []tg.Username) string {
	if name != "" {
		return name
	}
	for _, u := range names {
		if u.Active {
			return u.Username
		}
	}
	return ""
}

// fullInfo 读频道简介和成员数（读不到不影响使用）。
func (m *Manager) fullInfo(ctx context.Context, api *tg.Client, p Peer, res *OpenResult) {
	if p.Kind == kindSaved {
		return
	}
	fctx, cancel := context.WithTimeout(ctx, 10*time.Second)
	defer cancel()
	if p.Kind == kindBot {
		u, err := api.UsersGetFullUser(fctx, &tg.InputUser{UserID: p.ID, AccessHash: p.Hash})
		if err != nil {
			log.Printf("读取机器人信息失败：%v", err)
			return
		}
		res.Noforwards = u.FullUser.NoforwardsMyEnabled || u.FullUser.NoforwardsPeerEnabled
		about := u.FullUser.About
		if about == "" {
			about = u.FullUser.BotInfo.Description
		}
		res.About = limitRunes(strings.TrimSpace(about), 300)
		return
	}
	var full *tg.MessagesChatFull
	var err error
	if p.Kind == kindChat {
		full, err = api.MessagesGetFullChat(fctx, p.ID)
	} else {
		full, err = api.ChannelsGetFullChannel(fctx, &tg.InputChannel{ChannelID: p.ID, AccessHash: p.Hash})
	}
	if err != nil {
		log.Printf("读取频道信息失败：%v", err)
		return
	}
	switch f := full.FullChat.(type) {
	case *tg.ChannelFull:
		res.About = limitRunes(strings.TrimSpace(f.About), 300)
		if v, ok := f.GetParticipantsCount(); ok && v > 0 {
			res.Members = v
		}
	case *tg.ChatFull:
		res.About = limitRunes(strings.TrimSpace(f.About), 300)
	}
}

// avatar 下载头像的小图（160×160），下载不了就用模糊的缩略图 blur。
func (m *Manager) avatar(ctx context.Context, p Peer, photoID int64, dc int, blur []byte) string {
	actx, cancel := context.WithTimeout(ctx, 8*time.Second)
	defer cancel()
	c, err := m.client(actx)
	if err == nil {
		inv, ierr := c.FileDC(actx, dc)
		if ierr == nil {
			r, _, _, gerr := laneDo(actx, m.lane(dc), func(ctx context.Context) (tg.UploadFileClass, error) {
				return tg.NewClient(inv).UploadGetFile(ctx, &tg.UploadGetFileRequest{
					Location: &tg.InputPeerPhotoFileLocation{Peer: inputPeer(p), PhotoID: photoID},
					Limit:    512 * 1024,
				})
			})
			if f, ok := r.(*tg.UploadFile); gerr == nil && ok && len(f.Bytes) > 0 {
				return "data:image/jpeg;base64," + base64.StdEncoding.EncodeToString(f.Bytes)
			}
		}
	}
	return blurred(blur)
}

// blurred 把 Telegram 随对话信息一起给的模糊小图变成能显示的图片（没有就是空的）。
func blurred(b []byte) string {
	if len(b) > 0 {
		if jpg, err := thumbnail.Expand(b); err == nil {
			return "data:image/jpeg;base64," + base64.StdEncoding.EncodeToString(jpg)
		}
	}
	return ""
}

// counts 查各类文件的数量（一个请求就能查完）。
func (m *Manager) counts(ctx context.Context, api *tg.Client, p Peer, res *OpenResult) error {
	filters := make([]tg.MessagesFilterClass, 0, len(Kinds))
	for _, k := range Kinds {
		filters = append(filters, kindFilters[k])
	}
	cs, err := api.MessagesGetSearchCounters(ctx, &tg.MessagesGetSearchCountersRequest{Peer: inputPeer(p), Filters: filters})
	if err != nil {
		return err
	}
	for _, c := range cs {
		for k, f := range kindFilters {
			if c.Filter.TypeID() == f.TypeID() {
				res.Counts[k] = c.Count
			}
		}
	}
	return nil
}

// postItems 读链接指向的那条消息；它是相册的一部分时，把同一相册的文件都读出来。
func (m *Manager) postItems(ctx context.Context, api *tg.Client, sess *chanSession, post int) ([]*Item, error) {
	ids := make([]int, 0, 19)
	for id := post - 9; id <= post+9; id++ {
		if id > 0 {
			ids = append(ids, id)
		}
	}
	var msgs []tg.MessageClass
	var err error
	if sess.peer.Kind == kindChat {
		// 普通群的相册项在整个账号的消息号中未必连续，按本群消息前后各取 9 条。
		msgs, err = m.history(ctx, api, sess.peer, &tg.MessagesGetHistoryRequest{OffsetID: post, AddOffset: -10, Limit: 19})
	} else {
		msgs, err = m.getMessages(ctx, api, sess.peer, ids)
	}
	if err != nil {
		return nil, err
	}
	var target tg.MessageClass
	for _, mc := range msgs {
		if mc.GetID() == post && sess.peer.owns(mc) {
			target = mc
		}
	}
	tm, ok := target.(*tg.Message)
	if !ok {
		return nil, errors.New("这条消息不存在（可能已被删除）")
	}
	if err := protected(sess.peer, tm); err != nil {
		return nil, err
	}
	group, grouped := tm.GetGroupedID()
	var out []*Item
	for _, mc := range msgs {
		msg, ok := mc.(*tg.Message)
		if !ok || !sess.peer.owns(mc) {
			continue
		}
		if msg.ID != post {
			if g, ok := msg.GetGroupedID(); !grouped || !ok || g != group {
				continue
			}
		}
		if it := itemFromMessage(sess.peer, msg); it != nil {
			out = append(out, it)
		}
	}
	if len(out) == 0 {
		return nil, errors.New("这条消息里没有可下载的附件")
	}
	sort.Slice(out, func(i, j int) bool { return out[i].MsgID < out[j].MsgID })
	sess.add(out)
	return out, nil
}

// ---------------------------------------------------------------- 打开的频道

func (m *Manager) newSession(p Peer, url string) *chanSession {
	b := make([]byte, 8)
	_, _ = rand.Read(b)
	s := &chanSession{id: hex.EncodeToString(b), peer: p, login: m.store.currentLogin(), title: p.Title, url: url, lastUsed: time.Now(),
		items: map[int]*Item{}, readOnly: map[int]bool{}, scans: map[string]*scanPos{}, albums: map[string]string{}}
	m.sessMu.Lock()
	m.sessions[s.id] = s
	m.sessMu.Unlock()
	return s
}

func (m *Manager) session(id string) (*chanSession, error) {
	m.sessMu.Lock()
	defer m.sessMu.Unlock()
	s := m.sessions[id]
	if s == nil {
		return nil, ErrSessionExpired
	}
	if !m.sessionActive(s) {
		delete(m.sessions, id)
		return nil, errChooseAgain
	}
	s.mu.Lock()
	s.lastUsed = time.Now()
	s.mu.Unlock()
	return s, nil
}

func (m *Manager) sessionActive(s *chanSession) bool {
	return s.peer.Kind != kindDirect || s.login.user != 0 && s.login == m.store.currentLogin()
}

// CloseSession 关掉打开的频道（界面移除卡片时调用）。
func (m *Manager) CloseSession(id string) {
	m.sessMu.Lock()
	delete(m.sessions, id)
	m.sessMu.Unlock()
}

func (m *Manager) closeAllSessions() {
	m.sessMu.Lock()
	m.sessions = map[string]*chanSession{}
	m.sessMu.Unlock()
}

func (m *Manager) gcSessions() {
	m.sessMu.Lock()
	defer m.sessMu.Unlock()
	for id, s := range m.sessions {
		s.mu.Lock()
		expired := s.scanned == 0 && time.Since(s.lastUsed) > sessionTTL
		s.mu.Unlock()
		if expired || !m.sessionActive(s) {
			delete(m.sessions, id)
		}
	}
}

// add 记下扫描到的文件，并按相册的说明文字补全文件名。
func (s *chanSession) add(items []*Item) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.addLocked(items)
}

// 返回是否曾经向界面展示过这条消息。不保留其下载引用或用于其他文件名的相册说明。
func (s *chanSession) forgetLocked(id int) bool {
	old := s.items[id]
	listed := old != nil || s.readOnly[id]
	if old != nil && old.Grouped != "" && old.Caption != "" && s.albums[old.Grouped] == old.Caption {
		delete(s.albums, old.Grouped)
	}
	delete(s.items, id)
	delete(s.readOnly, id)
	return listed
}

func (s *chanSession) addLocked(items []*Item) {
	for _, it := range items {
		if it.Protected {
			s.forgetLocked(it.MsgID)
			s.readOnly[it.MsgID] = true
		} else if it.Grouped != "" && it.Caption != "" {
			if _, ok := s.albums[it.Grouped]; !ok {
				s.albums[it.Grouped] = it.Caption
			}
		}
	}
	for _, it := range items {
		if it.Protected {
			continue
		}
		if old, ok := s.items[it.MsgID]; ok {
			*it = *old // 已经有了（例如扫描「文件」时又遇到了视频）：用同一份，名字保持一致
			continue
		}
		album := ""
		if it.Grouped != "" && it.Caption == "" {
			album = s.albums[it.Grouped]
			if t := captionTitle(album); t != "" && it.Kind != KindAudio && it.Kind != KindFile {
				it.Title = t
			}
		}
		if s.peer.Kind == kindDirect {
			// 私聊的正文、消息号和对方姓名不进入文件名和下载历史。
			// 两个账号的消息号可能相同，文件名也要能区分。
			copy := *it
			copy.Caption = ""
			id := it.source(s.peer, s.login.user).privateKey()[:12]
			it.Name = fileNameID(&copy, "", "Telegram", id)
		} else {
			it.Name = fileName(it, album, s.title)
		}
		s.items[it.MsgID] = it
	}
}

// ---------------------------------------------------------------- 扫描

// ScanResult 是一次扫描的结果。
type ScanResult struct {
	Kind    string   `json:"kind"`
	Items   []*Item  `json:"items"`             // 这次新扫到的
	Removed []string `json:"removed,omitempty"` // 之前列过，现在不可见，要从所有分类移除
	Loaded  int      `json:"loaded"`            // 累计展示的条数，含只读行
	Scanned int      `json:"scanned,omitempty"` // 累计读过的消息数，含被过滤的消息
	Total   int      `json:"total"`             // 这一类一共有多少条（Telegram 给的数）
	Done    bool     `json:"done"`              // 已经扫完了
}

// 按消息顺序合入本页，同时用实际读过的消息推进分页。
func (s *chanSession) collectPage(pos *scanPos, res *ScanResult, r tg.MessagesMessagesClass, n int) int {
	msgs, total, complete := searchMessages(r)
	var items []*Item
	var unavailable []int
	minID := 0
	for _, mc := range msgs {
		if id := mc.GetID(); minID == 0 || id < minID {
			minID = id
		}
		msg, ok := mc.(*tg.Message)
		if !ok || !s.peer.owns(msg) {
			continue
		}
		if it := scanItem(s.peer, msg); it != nil {
			items = append(items, it)
		} else {
			unavailable = append(unavailable, msg.ID)
		}
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	removedBefore := len(res.Removed)
	for _, id := range unavailable {
		if s.forgetLocked(id) {
			res.Removed = append(res.Removed, strconv.Itoa(id))
		}
	}
	if len(unavailable) > 0 {
		hidden := func(it *Item) bool { return slices.Contains(unavailable, it.MsgID) }
		items = slices.DeleteFunc(items, hidden)
		if len(res.Removed) > removedBefore {
			// 扫描全部时，撤掉同一份回复前几页中重叠的旧行。
			before := len(res.Items)
			res.Items = slices.DeleteFunc(res.Items, hidden)
			pos.loaded -= before - len(res.Items)
		}
	}
	s.addLocked(items)
	res.Items = append(res.Items, items...)
	pos.loaded += len(items)
	pos.msgs += len(msgs)
	if total > 0 {
		pos.total = total
	}
	// 一页不满不一定是到头了（Telegram 偶尔少给几条）：有总数的话以总数为准，下一页一条都没有才算完
	short := len(msgs) < n && (pos.total == 0 || pos.msgs >= pos.total)
	if complete || len(msgs) == 0 || short || minID <= 1 {
		pos.done = true
	} else {
		pos.offset = minID
	}
	res.Loaded, res.Scanned, res.Total, res.Done = pos.loaded, pos.msgs, pos.total, pos.done
	return len(msgs)
}

// Scan 继续扫描某一类文件（从最新的往前），limit 是这次最多读多少条（0 表示读完为止）。
func (m *Manager) Scan(ctx context.Context, sessionID, kind string, limit int) (*ScanResult, error) {
	sess, err := m.session(sessionID)
	if err != nil {
		return nil, err
	}
	filter, ok := kindFilters[kind]
	if !ok {
		return nil, fmt.Errorf("不支持的分类：%s", kind)
	}
	if limit <= 0 || limit > maxScanItems {
		limit = maxScanItems
	}
	sess.mu.Lock()
	sess.scanned++
	pos := sess.scans[kind]
	if pos == nil {
		pos = &scanPos{}
		sess.scans[kind] = pos
	}
	sess.mu.Unlock()
	defer func() {
		sess.mu.Lock()
		sess.scanned--
		sess.lastUsed = time.Now()
		sess.mu.Unlock()
	}()

	res := &ScanResult{Kind: kind, Items: []*Item{}}
	err = m.call(ctx, func(api *tg.Client) error {
		if sess.peer.Kind == kindDirect || sess.peer.Kind == kindBot {
			if !m.sessionActive(sess) {
				return errChooseAgain
			}
			if _, err := checkUser(ctx, api, sess.peer); err != nil {
				return err
			}
		}
		for got := 0; got < limit; {
			if !m.sessionActive(sess) {
				return errChooseAgain
			}
			sess.mu.Lock()
			offset, done := pos.offset, pos.done
			sess.mu.Unlock()
			if done {
				break
			}
			n := min(scanPage, limit-got)
			r, err := api.MessagesSearch(ctx, &tg.MessagesSearchRequest{
				Peer: sess.inputPeer(), Filter: filter, OffsetID: offset, Limit: n,
			})
			if err != nil {
				if d, ok := tgerr.AsFloodWait(err); ok && got > 0 {
					log.Printf("扫描频道被限速（%v），先返回已扫到的", d)
					return nil
				}
				return err
			}
			if mm, ok := r.AsModified(); ok {
				if err := m.checkChats(ctx, api, sess.peer, mm.GetChats()); err != nil {
					return err
				}
			}
			got += sess.collectPage(pos, res, r, n)
			if limit > scanPage && !res.Done {
				m.reportScan(ScanProgress{SessionID: sessionID, Kind: kind, Loaded: res.Scanned, Total: res.Total})
				t := time.NewTimer(350 * time.Millisecond) // 慢一点，免得被限速
				select {
				case <-t.C:
				case <-ctx.Done():
					t.Stop()
					return ctx.Err()
				}
			}
		}
		return nil
	})
	sess.mu.Lock()
	res.Loaded, res.Scanned, res.Total, res.Done = pos.loaded, pos.msgs, pos.total, pos.done
	if res.Done && res.Total < res.Scanned {
		res.Total = res.Scanned
	}
	sess.mu.Unlock()
	if !m.sessionActive(sess) {
		return nil, errChooseAgain
	}
	if err != nil && accessDenied(err) {
		m.CloseSession(sessionID)
		return nil, err
	}
	if err != nil && len(res.Items) == 0 && len(res.Removed) == 0 {
		return nil, err
	}
	return res, nil
}

func (m *Manager) reportScan(p ScanProgress) {
	m.sessMu.Lock()
	e := m.events
	m.sessMu.Unlock()
	if e != nil {
		e.ScanProgress(p)
	}
}

// searchMessages 取出搜索结果里的消息；complete 表示已经是全部结果。
func searchMessages(r tg.MessagesMessagesClass) (msgs []tg.MessageClass, total int, complete bool) {
	switch v := r.(type) {
	case *tg.MessagesMessages:
		return v.Messages, len(v.Messages), true
	case *tg.MessagesMessagesSlice:
		return v.Messages, v.Count, false
	case *tg.MessagesChannelMessages:
		return v.Messages, v.Count, false
	}
	return nil, 0, true
}

// ---------------------------------------------------------------- 我的 Telegram 对话

// Dialog 是账号里的一个对话，私聊只用短期 token 来选择。
type Dialog struct {
	Token    string `json:"token,omitempty"`
	ID       int64  `json:"id"`
	Kind     string `json:"kind"`
	Title    string `json:"title"`
	Username string `json:"username,omitempty"`
	URL      string `json:"url"`
	Members  int    `json:"members,omitempty"`
	Avatar   string `json:"avatar,omitempty"` // 模糊的小头像
	Date     int64  `json:"date,omitempty"`   // 最后一条消息的时间
}

// Dialogs 列出收藏夹、账号加入的频道和群组、用过的机器人（收藏夹在最前面，其它按最近有消息的排在前面）。
func (m *Manager) Dialogs(ctx context.Context) ([]Dialog, error) {
	var out []Dialog
	err := m.call(ctx, func(api *tg.Client) error {
		var err error
		out, err = m.dialogs(ctx, api)
		return err
	})
	return out, err
}

func (m *Manager) dialogs(ctx context.Context, api *tg.Client) ([]Dialog, error) {
	return m.dialogsFor(ctx, api, false)
}

func (m *Manager) dialogsFor(ctx context.Context, api *tg.Client, direct bool) ([]Dialog, error) {
	login := m.store.currentLogin()
	out := []Dialog{}
	if !direct {
		saved := m.savedPeer()
		out = append(out, Dialog{ID: saved.ID, Kind: saved.Kind, Title: saved.Title, URL: saved.url()})
	}
	initial := len(out)
	seen := map[string]bool{}
	var peers []Peer
	req := &tg.MessagesGetDialogsRequest{OffsetPeer: &tg.InputPeerEmpty{}, Limit: 100}
	for page := 0; page < maxDialogs/100; page++ {
		if direct && (login.user == 0 || login != m.store.currentLogin()) {
			return nil, errChooseAgain
		}
		r, err := api.MessagesGetDialogs(ctx, req)
		if err != nil {
			if len(out) > initial {
				break
			}
			return nil, err
		}
		md, ok := r.AsModified()
		if !ok {
			break
		}
		dialogs := md.GetDialogs()
		chats := map[int64]tg.ChatClass{}
		for _, c := range md.GetChats() {
			chats[c.GetID()] = c
		}
		users := map[int64]*tg.User{}
		for _, u := range md.GetUsers() {
			if uu, ok := u.(*tg.User); ok {
				users[uu.ID] = uu
			}
		}
		dates := map[string]int{}
		for _, mc := range md.GetMessages() {
			if msg, ok := mc.(*tg.Message); ok {
				dates[peerKey(msg.PeerID)+"/"+strconv.Itoa(msg.ID)] = msg.Date
			} else if ms, ok := mc.(*tg.MessageService); ok {
				dates[peerKey(ms.PeerID)+"/"+strconv.Itoa(ms.ID)] = ms.Date
			}
		}
		var last *tg.Dialog
		for _, dc := range dialogs {
			d, ok := dc.(*tg.Dialog)
			if !ok {
				continue
			}
			last = d
			date := int64(dates[peerKey(d.Peer)+"/"+strconv.Itoa(d.TopMessage)])
			if direct {
				id, ok := d.Peer.(*tg.PeerUser)
				if !ok || seen[peerKey(d.Peer)] {
					continue
				}
				u := users[id.UserID]
				if dl, ok := m.store.rememberChoice(login, u); ok {
					dl.Date = date
					if ph, ok := u.Photo.(*tg.UserProfilePhoto); ok {
						dl.Avatar = blurred(ph.StrippedThumb)
					}
					out = append(out, dl)
					seen[peerKey(d.Peer)] = true
				}
				continue
			}
			var chat tg.ChatClass
			switch p := d.Peer.(type) {
			case *tg.PeerChannel:
				chat = chats[p.ChannelID]
			case *tg.PeerChat:
				chat = chats[p.ChatID]
			case *tg.PeerUser:
				u := users[p.UserID]
				if u == nil {
					continue
				}
				if u.Self {
					out[0].Date = date
				}
				// 没有用户名的机器人打不开（没有链接可以用来标识它），实际上机器人都有用户名
				if bp, ok := peerFromUser(u); ok && bp.Username != "" && !seen[bp.cacheKey()] {
					seen[bp.cacheKey()] = true
					peers = append(peers, bp)
					dl := Dialog{ID: bp.ID, Kind: bp.Kind, Title: bp.Title, Username: bp.Username, URL: bp.url(), Date: date}
					if ph, ok := u.Photo.(*tg.UserProfilePhoto); ok {
						dl.Avatar = blurred(ph.StrippedThumb)
					}
					out = append(out, dl)
				}
				continue
			default:
				continue
			}
			p, ok := peerFromChat(chat)
			if !ok || seen[p.cacheKey()] {
				continue
			}
			if c, ok := chat.(*tg.Chat); ok && (c.Left || c.MigratedTo != nil) {
				continue // 退出的、已升级成超级群的老群
			}
			if c, ok := chat.(*tg.Channel); ok && c.Left {
				continue
			}
			seen[p.cacheKey()] = true
			peers = append(peers, p)
			dl := Dialog{ID: p.ID, Kind: p.Kind, Title: p.Title, Username: p.Username, URL: p.url(), Date: date}
			var photo tg.ChatPhotoClass
			switch c := chat.(type) {
			case *tg.Channel:
				photo = c.Photo
				dl.Members, _ = c.GetParticipantsCount()
			case *tg.Chat:
				photo = c.Photo
				dl.Members = c.ParticipantsCount
			}
			if ph, ok := photo.(*tg.ChatPhoto); ok {
				dl.Avatar = blurred(ph.StrippedThumb)
			}
			out = append(out, dl)
		}
		if _, complete := md.(*tg.MessagesDialogs); complete || len(dialogs) < req.Limit || last == nil {
			break
		}
		// 下一页从这一页最后一个对话之后开始
		next := &tg.MessagesGetDialogsRequest{Limit: 100, OffsetID: last.TopMessage,
			OffsetDate: dates[peerKey(last.Peer)+"/"+strconv.Itoa(last.TopMessage)]}
		switch p := last.Peer.(type) {
		case *tg.PeerUser:
			if u := users[p.UserID]; u != nil {
				next.OffsetPeer = &tg.InputPeerUser{UserID: u.ID, AccessHash: u.AccessHash}
			}
		case *tg.PeerChat:
			next.OffsetPeer = &tg.InputPeerChat{ChatID: p.ChatID}
		case *tg.PeerChannel:
			if c, ok := chats[p.ChannelID].(*tg.Channel); ok {
				next.OffsetPeer = &tg.InputPeerChannel{ChannelID: c.ID, AccessHash: c.AccessHash}
			}
		}
		if next.OffsetPeer == nil {
			break
		}
		req = next
	}
	if direct && (login != m.store.currentLogin() || ctx.Err() != nil) {
		return nil, errChooseAgain
	}
	m.store.putPeers(peers...)
	return out, nil
}

func peerKey(p tg.PeerClass) string {
	switch v := p.(type) {
	case *tg.PeerUser:
		return "u" + strconv.FormatInt(v.UserID, 10)
	case *tg.PeerChat:
		return "g" + strconv.FormatInt(v.ChatID, 10)
	case *tg.PeerChannel:
		return "c" + strconv.FormatInt(v.ChannelID, 10)
	}
	return ""
}

// ---------------------------------------------------------------- 清晰一点的缩略图

// Thumbs 下载几个文件的缩略图（320 像素左右，比扫描结果里的模糊小图清楚），返回 ID → JPEG data URI。
func (m *Manager) Thumbs(ctx context.Context, sessionID string, ids []string) (map[string]string, error) {
	sess, err := m.session(sessionID)
	if err != nil {
		return nil, err
	}
	selected := map[int]taskSource{}
	var wanted []int
	sess.mu.Lock()
	for _, id := range ids {
		n, _ := strconv.Atoi(id)
		if it := sess.items[n]; it != nil {
			selected[n] = it.source(sess.peer, sess.login.user)
			wanted = append(wanted, n)
		}
	}
	sess.mu.Unlock()
	out := map[string]string{}
	if len(wanted) == 0 {
		return out, nil
	}
	// 不用打开卡片时的旧引用直接取预览，先核对这批消息与当前的保存权限。
	var msgs []tg.MessageClass
	if err := m.call(ctx, func(api *tg.Client) error {
		if !m.sessionActive(sess) {
			return errChooseAgain
		}
		var err error
		msgs, err = m.getMessages(ctx, api, sess.peer, wanted)
		return err
	}); err != nil {
		return nil, err
	}
	c, _, err := m.api(ctx)
	if err != nil {
		return nil, err
	}
	var mu sync.Mutex
	var wg sync.WaitGroup
	sem := make(chan struct{}, 4)
	for _, mc := range msgs {
		it := itemFromMessage(sess.peer, mc)
		if it == nil || !selected[it.MsgID].sameAttachment(it.source(sess.peer, sess.login.user)) {
			continue
		}
		loc, dc := it.thumbnailLocation()
		if loc == nil {
			continue
		}
		wg.Add(1)
		go func(id string, loc tg.InputFileLocationClass, dc int) {
			defer wg.Done()
			sem <- struct{}{}
			defer func() { <-sem }()
			tctx, cancel := context.WithTimeout(ctx, 15*time.Second)
			defer cancel()
			if !m.sessionActive(sess) {
				return
			}
			inv, err := c.FileDC(tctx, dc)
			if err != nil {
				return
			}
			r, _, _, err := laneDo(tctx, m.lane(dc), func(ctx context.Context) (tg.UploadFileClass, error) {
				return tg.NewClient(inv).UploadGetFile(ctx, &tg.UploadGetFileRequest{
					Location: loc,
					Limit:    1024 * 1024,
				})
			})
			if f, ok := r.(*tg.UploadFile); err == nil && ok && len(f.Bytes) > 0 {
				mu.Lock()
				out[id] = "data:image/jpeg;base64," + base64.StdEncoding.EncodeToString(f.Bytes)
				mu.Unlock()
			}
		}(it.ID, loc, dc)
	}
	wg.Wait()
	if !m.sessionActive(sess) {
		return nil, errChooseAgain
	}
	return out, nil
}

func (it *Item) thumbnailLocation() (tg.InputFileLocationClass, int) {
	if d := it.doc; d != nil {
		if size := bestThumb(d.Thumbs); size != "" {
			return &tg.InputDocumentFileLocation{ID: d.ID, AccessHash: d.AccessHash, FileReference: d.FileReference, ThumbSize: size}, d.DCID
		}
	}
	if p := it.photo; p != nil {
		if size := bestThumb(p.Sizes); size != "" {
			return &tg.InputPhotoFileLocation{ID: p.ID, AccessHash: p.AccessHash, FileReference: p.FileReference, ThumbSize: size}, p.DCID
		}
	}
	return nil, 0
}

// bestThumb 选一个 320 像素左右的缩略图尺寸。
func bestThumb(sizes []tg.PhotoSizeClass) string {
	best, bestW := "", 0
	for _, t := range sizes {
		var typ string
		var w int
		switch v := t.(type) {
		case *tg.PhotoSize:
			typ, w = v.Type, v.W
		case *tg.PhotoSizeProgressive:
			typ, w = v.Type, v.W
		default:
			continue
		}
		if w <= 0 {
			continue
		}
		if best == "" || (w <= 400 && w > bestW) || (bestW > 400 && w < bestW) {
			best, bestW = typ, w
		}
	}
	return best
}
