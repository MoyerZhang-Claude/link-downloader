package xunlei

import (
	"context"
	"encoding/json"
	"errors"
	"slices"
	"strconv"
	"strings"
	"sync"
	"time"
	"unicode"

	"pandl/internal/account"
	"pandl/internal/engine"
	"pandl/internal/provider/staging"
	"pandl/internal/share"
)

var (
	errMagnetPending = engine.Permanent(errors.New("未能确认迅雷云盘是否已接单，请先查看云盘的传输列表，核对后再重新解析"))
	errMagnetList    = engine.Permanent(errors.New("迅雷云盘没有返回完整的种子信息，请改用本机 BT 或其他应用"))
)

// Magnet 仅保存迅雷网页列出的文件信息。它不能代替 BT 原始种子的分块校验数据。
type Magnet struct {
	p                  *Provider
	hash, owner, title string
	dirs               map[string][]share.Entry
	files              map[string]share.Entry
	digests            map[string]string
	mu                 sync.Mutex
	saving             bool
	uncertain          bool
	taskID, status     string
}

func validMagnetPath(path string) bool {
	if path == "" || len(path) > 4096 || strings.Contains(path, "\\") || strings.IndexFunc(path, unicode.IsControl) >= 0 || strings.Count(path, "/") > 63 {
		return false
	}
	for _, name := range strings.Split(path, "/") {
		if name == "." || name == ".." || strings.TrimSpace(name) == "" || len(name) > 1024 {
			return false
		}
	}
	return true
}

func (p *Provider) openMagnet(ctx context.Context, hash string) (share.Session, error) {
	if !gcid.MatchString(hash) {
		return nil, errMagnetList
	}
	a, ok := p.loggedIn()
	if !ok {
		return nil, account.NeedLogin(errors.New("请先登录迅雷云盘，再用它解析磁力链接"))
	}
	r, err := p.ask(ctx, Request{Op: "magnetList", Profile: a.Token, Owner: a.UID, InfoHash: hash})
	if err != nil {
		return nil, err
	}
	if !p.current(a) {
		return nil, engine.Permanent(staging.ErrAccountChanged)
	}
	if r.Status != "OK" || !validMagnetPath(r.Title) || strings.Contains(r.Title, "/") || len(r.Files) == 0 || len(r.Files) > 10000 || r.Next != "" {
		return nil, errMagnetList
	}
	s := &Magnet{p: p, hash: hash, owner: staging.Owner(a.UID), title: r.Title, dirs: map[string][]share.Entry{"": nil}, files: map[string]share.Entry{}, digests: map[string]string{}}
	// 多文件种子的根名用作本机目录。列表从根下面一级开始，与本机 BT 一样。
	ids := map[string]string{}
	for i, f := range r.Files {
		size, err := strconv.ParseInt(f.Size, 10, 64)
		if !validMagnetPath(f.Path) || err != nil || size < 0 || f.Digest != "" && !gcid.MatchString(f.Digest) {
			return nil, errMagnetList
		}
		parts := strings.Split(f.Path, "/")
		if parts[0] != r.Title || len(parts) == 1 && len(r.Files) != 1 {
			return nil, errMagnetList
		}
		dir := ""
		for j := 1; j < len(parts)-1; j++ {
			path := strings.Join(parts[:j+1], "/")
			if id, ok := ids[path]; ok {
				if _, isDir := s.dirs[id]; !isDir {
					return nil, errMagnetList
				}
				dir = id
				continue
			}
			id := "d:" + strconv.Itoa(len(s.dirs))
			ids[path] = id
			s.dirs[dir] = append(s.dirs[dir], share.Entry{ID: id, Name: parts[j], Path: path, IsDir: true, Size: -1})
			s.dirs[id] = nil
			dir = id
		}
		if ids[f.Path] != "" {
			return nil, errMagnetList
		}
		id := "f:" + strconv.Itoa(i)
		ids[f.Path] = id
		e := share.Entry{ID: id, Name: parts[len(parts)-1], Path: f.Path, Size: size}
		s.dirs[dir] = append(s.dirs[dir], e)
		s.files[id], s.digests[id] = e, f.Digest
	}
	return s, nil
}

func (s *Magnet) Title() string { return s.title }
func (s *Magnet) List(ctx context.Context, id string) ([]share.Entry, error) {
	if ctx.Err() != nil {
		return nil, ctx.Err()
	}
	entries, ok := s.dirs[id]
	if !ok {
		return nil, errChanged
	}
	return slices.Clone(entries), nil
}

func (s *Magnet) DownloadNote() string {
	s.mu.Lock()
	defer s.mu.Unlock()
	if a, ok := s.p.loggedIn(); !ok || staging.Owner(a.UID) != s.owner {
		return staging.ErrAccountChanged.Error()
	}
	if s.uncertain {
		return errMagnetPending.Error()
	}
	if s.taskID == "" {
		return "迅雷云盘会将整个种子保存在「PanDL磁力下载」。勾选只决定下载到本机的文件。"
	}
	return ""
}

// Save 只允许用户显式发起。网页已收到写请求但没有可靠回执时，不能自动重发。
func (s *Magnet) Save(ctx context.Context) (string, error) {
	if ctx.Err() != nil {
		return "", ctx.Err()
	}
	a, ok := s.p.loggedIn()
	if !ok {
		return "", errLogin
	}
	if s.p.prot == nil || s.owner == "" || staging.Owner(a.UID) != s.owner {
		return "", engine.Permanent(staging.ErrAccountChanged)
	}
	s.mu.Lock()
	if s.taskID != "" {
		status := s.status
		s.mu.Unlock()
		return status, nil
	}
	if s.saving || s.uncertain {
		s.mu.Unlock()
		return "", errMagnetPending
	}
	s.saving = true
	s.mu.Unlock()
	sent := false
	q := Request{Op: "magnetSave", Profile: a.Token, Owner: a.UID, InfoHash: s.hash, Name: s.title}
	r, err := s.p.send(ctx, q, func() error { sent = true; return nil })
	s.mu.Lock()
	defer s.mu.Unlock()
	s.saving = false
	if err != nil {
		switch r.Error {
		case "login", "verify", "quota", "space", "magnetConflict", "magnetHistory", "magnetFailed", "operation", "magnet":
			return "", err
		}
		if sent {
			s.uncertain = true
			return "", errMagnetPending
		}
		return "", err
	}
	if !s.p.current(a) || r.Status != "OK" && r.Status != "PENDING" || !remoteID.MatchString(r.TaskID) || r.TaskID == "0" {
		s.uncertain = true
		return "", errMagnetPending
	}
	s.taskID, s.status = r.TaskID, r.Status
	return r.Status, nil
}

type magnetReceipt struct {
	Owner, Hash, TaskID, Path, Digest string
	Size                              int64
}

type magnetKey struct{ owner, task, hash string }
type magnetPoll struct {
	next  time.Time
	delay time.Duration
}

func magnetWait(delay time.Duration) error {
	return &engine.BatchWait{Phase: "等待迅雷云盘下载完成", Delay: delay}
}

// 一个云端任务共用一次查询。只记等待时间，绝不复用其他文件的直链、校验值或权限判断。
func (p *Provider) deferMagnet(key magnetKey) error {
	now := time.Now()
	if p.polls == nil {
		p.polls = make(map[magnetKey]magnetPoll)
	}
	for k, v := range p.polls {
		if now.Sub(v.next) > 5*time.Minute {
			delete(p.polls, k)
		}
	}
	delay := min(2*time.Minute, max(12*time.Second, p.polls[key].delay*2))
	p.polls[key] = magnetPoll{next: now.Add(delay), delay: delay}
	return magnetWait(delay)
}

func (s *Magnet) TaskSource(e share.Entry) (json.RawMessage, error) {
	if note := s.DownloadNote(); note != "" {
		return nil, errors.New(note)
	}
	if item, ok := s.files[e.ID]; !ok || item != e {
		return nil, errChanged
	}
	// 文件列表和回执在本会话内不再变化。落盘只保存本机加密后的回执，不保存直链。
	raw, _ := json.Marshal(magnetReceipt{s.owner, s.hash, s.taskID, e.Path, s.digests[e.ID], e.Size})
	sealed, err := s.p.prot.Protect(raw)
	if err != nil || len(sealed) == 0 {
		return nil, errReceipt
	}
	return json.Marshal(task{Name: e.Name, Size: e.Size, Magnet: sealed})
}

func (p *Provider) resolveMagnet(ctx context.Context, t task) (*engine.Source, error) {
	if p.prot == nil || t.Pending || len(t.Receipt) > 0 || t.Share != "" || t.ID != "" {
		return nil, errChanged
	}
	raw, err := p.prot.Unprotect(t.Magnet)
	var r magnetReceipt
	if err != nil || json.Unmarshal(raw, &r) != nil || !validMagnetPath(r.Path) || r.Size != t.Size || !gcid.MatchString(r.Hash) ||
		!remoteID.MatchString(r.TaskID) || r.TaskID == "0" || r.Digest != "" && !gcid.MatchString(r.Digest) ||
		r.Path[strings.LastIndexByte(r.Path, '/')+1:] != t.Name {
		return nil, errChanged
	}
	a, ok := p.loggedIn()
	if !ok {
		return nil, engine.Permanent(errLogin)
	}
	if r.Owner == "" || staging.Owner(a.UID) != r.Owner {
		return nil, engine.Permanent(staging.ErrAccountChanged)
	}
	q := Request{Op: "magnetFile", Profile: a.Token, Owner: a.UID, InfoHash: r.Hash, TaskID: r.TaskID, Path: r.Path,
		Bytes: strconv.FormatInt(r.Size, 10), Digest: r.Digest}
	engine.ReportPhase(ctx, "正在核对迅雷云盘的磁力任务")
	res, err := p.ask(ctx, q)
	if err != nil {
		return nil, err
	}
	if !p.current(a) {
		return nil, engine.Permanent(staging.ErrAccountChanged)
	}
	if res.Status != "OK" || !gcid.MatchString(res.Digest) || r.Digest != "" && !strings.EqualFold(res.Digest, r.Digest) {
		return nil, errChanged
	}
	src, err := source(res.URL, t, res.Digest, nil)
	if err == nil {
		src.MaxConns = 5 // 实测第六条并行 Range 起返回 503
	}
	return src, err
}
