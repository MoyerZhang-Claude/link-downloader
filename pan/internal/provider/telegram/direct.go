package telegram

import (
	"context"
	"crypto/rand"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"strings"
	"time"

	"github.com/gotd/td/tg"

	"pandl/internal/engine"
	"pandl/internal/problem"
)

const kindDirect = "private"

// 下载队列是普通 JSON。私聊的用户 ID、对话和文件引用与登录信息使用同样的本机加密。
// 文件身份摘要只用于重扫、续传去重，不随访问凭证或加密随机数改变。
type sealedSource struct {
	Private string `json:"private"`
	Sealed  []byte `json:"sealed"`
}

func (src taskSource) privateKey() string {
	id := fmt.Sprintf("%d:%d:%d:%d:%s", src.Owner, src.Peer.ID, src.MsgID, src.DocID, src.Photo)
	return fmt.Sprintf("%x", sha256.Sum256([]byte(id)))
}

func (s *store) encodeSource(src taskSource) (json.RawMessage, error) {
	raw, err := json.Marshal(src)
	if err != nil || src.Peer.Kind != kindDirect {
		return raw, err
	}
	if s.prot == nil || src.Owner == 0 {
		return nil, errChooseAgain
	}
	data, err := s.prot.Protect(raw)
	if err != nil {
		return nil, errors.New("无法加密私聊下载信息，请稍后重试")
	}
	return json.Marshal(sealedSource{Private: src.privateKey(), Sealed: data})
}

func (s *store) decodeSource(raw json.RawMessage) (taskSource, error) {
	var src taskSource
	var sealed sealedSource
	if json.Unmarshal(raw, &sealed) != nil {
		return src, errChooseAgain
	}
	if sealed.Private == "" && len(sealed.Sealed) == 0 {
		if json.Unmarshal(raw, &src) != nil || src.Peer.Kind == kindDirect || src.Owner != 0 || src.DocID == 0 {
			return taskSource{}, errChooseAgain
		}
		return src, nil
	}
	if s.prot == nil || len(sealed.Sealed) == 0 {
		return src, errChooseAgain
	}
	data, err := s.prot.Unprotect(sealed.Sealed)
	if err != nil || json.Unmarshal(data, &src) != nil || src.Peer.Kind != kindDirect || src.Owner <= 0 || sealed.Private != src.privateKey() {
		return taskSource{}, errChooseAgain
	}
	return src, nil
}

func (s *store) checkOwner(owner int64) error {
	if owner != 0 && owner != s.currentLogin().user {
		return engine.Permanent(problem.With(problem.LoginExpired, errors.New("请登录发起这项下载的 Telegram 账号后点「继续」")))
	}
	return nil
}

var (
	errChooseAgain = problem.With(problem.Session, errors.New("请从「我的 Telegram 对话」里的「私聊」重新选择"))
	errProtected   = errors.New("这个对话已开启内容保护，不能保存附件")
	errOnce        = errors.New("这是阅后即焚的内容，看过就没，不能保存")
)

// 普通用户不进频道缓存，也不接受外部链接或用户 ID 来打开私聊。
// 临时选择只在本次登录、本进程中有效。换账号、退出或闲置超时后丢弃。
type directChoice struct {
	peer    Peer
	token   string
	expires time.Time
}

type loginStamp struct {
	user       int64
	generation uint64
}

// Telegram 的注销请求可能需要等十几秒。先停止使用私聊，再等服务器回应。
func (s *store) beginLogout() {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.choices = nil
	s.loggingOut = true
	s.generation++
}

func (s *store) currentLogin() loginStamp {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.loggingOut || s.st.User == nil {
		return loginStamp{}
	}
	return loginStamp{s.st.User.ID, s.generation}
}

func (s *store) rememberChoice(login loginStamp, u *tg.User) (Dialog, bool) {
	if u == nil || u.ID <= 0 || u.ID == login.user || u.Self || u.Bot || u.Min || u.Deleted || u.AccessHash == 0 {
		return Dialog{}, false
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.loggingOut || s.st.User == nil || s.generation != login.generation || s.st.User.ID != login.user {
		return Dialog{}, false
	}
	if s.choices == nil {
		s.choices = map[int64]directChoice{}
	}
	p := Peer{Kind: kindDirect, ID: u.ID, Hash: u.AccessHash, Title: strings.TrimSpace(u.FirstName + " " + u.LastName),
		Username: activeUsername(u.Username, u.Usernames)}
	if p.Title == "" {
		p.Title = p.Username
		if p.Title == "" {
			p.Title = "未命名的私聊"
		}
	}
	now := time.Now()
	choice := s.choices[p.ID]
	if !choice.expires.After(now) {
		choice.token = rand.Text()
	}
	choice.peer, choice.expires = p, now.Add(sessionTTL)
	s.choices[p.ID] = choice
	return Dialog{Kind: kindDirect, Title: p.Title, Username: p.Username, Token: choice.token}, true
}

func (s *store) choice(token string) (Peer, loginStamp, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if token != "" && !s.loggingOut && s.st.User != nil {
		for _, c := range s.choices {
			if c.token == token && c.expires.After(time.Now()) {
				return c.peer, loginStamp{s.st.User.ID, s.generation}, nil
			}
		}
	}
	return Peer{}, loginStamp{}, errChooseAgain
}

func (s *store) expireChoices(now time.Time) {
	s.mu.Lock()
	defer s.mu.Unlock()
	for id, c := range s.choices {
		if !c.expires.After(now) {
			delete(s.choices, id)
		}
	}
}

// PrivateDialogs 只有在用户明确切换到「私聊」后才调用，取对话列表，不读取各人的聊天记录。
func (m *Manager) PrivateDialogs(ctx context.Context) ([]Dialog, error) {
	var out []Dialog
	err := m.call(ctx, func(api *tg.Client) error {
		var err error
		out, err = m.dialogsFor(ctx, api, true)
		return err
	})
	return out, err
}

// OpenPrivate 用私聊列表返回的临时标识打开选中的对话。没有可粘贴、复制或存进历史的链接。
func (m *Manager) OpenPrivate(ctx context.Context, token string) (*OpenResult, error) {
	p, login, err := m.store.choice(token)
	if err != nil {
		return nil, err
	}
	var out *OpenResult
	err = m.call(ctx, func(api *tg.Client) error {
		var err error
		out, err = m.openDirect(ctx, api, p, login)
		return err
	})
	return out, err
}

func (m *Manager) openDirect(ctx context.Context, api *tg.Client, p Peer, login loginStamp) (*OpenResult, error) {
	if login.user == 0 || login != m.store.currentLogin() || p.Kind != kindDirect {
		return nil, errChooseAgain
	}
	user, err := checkUser(ctx, api, p)
	if err != nil {
		return nil, err
	}
	if login != m.store.currentLogin() {
		return nil, errChooseAgain
	}
	res := &OpenResult{Kind: kindDirect, Title: p.Title, Username: p.Username, Counts: map[string]int{}}
	if ph, ok := user.Photo.(*tg.UserProfilePhoto); ok {
		res.Avatar = blurred(ph.StrippedThumb)
	}
	if err := m.counts(ctx, api, p, res); err != nil {
		return nil, err
	}
	sess := m.newSession(p, "")
	if login != sess.login || login != m.store.currentLogin() {
		m.CloseSession(sess.id)
		return nil, errChooseAgain
	}
	res.SessionID = sess.id
	return res, nil
}
