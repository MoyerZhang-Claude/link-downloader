package xunlei

import (
	"context"
	"encoding/json"
	"errors"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"sync"
	"time"

	"pandl/internal/account"
	"pandl/internal/engine"
	"pandl/internal/share"
)

var (
	validShare = regexp.MustCompile(`^[A-Za-z0-9_-]{6,128}$`)
	errChanged = engine.Permanent(errors.New("迅雷云盘文件信息已变化，请重新解析后核对"))
)

type session struct {
	p               *Provider
	id, pass, title string
	root            []share.Entry
	mu              sync.Mutex
	items           map[string]item
}
type item struct {
	entry  share.Entry
	parent string
}

func (p *Provider) Open(ctx context.Context, link share.Link, pwd string) (share.Session, error) {
	if link.Extra["kind"] == "magnet" {
		return p.openMagnet(ctx, link.ID)
	}
	if !validShare.MatchString(link.ID) {
		return nil, share.ErrNotFound
	}
	s := &session{p: p, id: link.ID, pass: strings.TrimSpace(pwd), items: map[string]item{}}
	entries, err := s.read(ctx, "")
	if err != nil {
		return nil, err
	}
	s.root = entries
	if len(entries) == 1 || s.title == "" && len(entries) > 0 {
		s.title = entries[0].Name
	}
	return s, nil
}

func (s *session) Title() string { return s.title }

func (p *Provider) loggedIn() (account.Account, bool) {
	a, ok := p.accounts.Get(share.Xunlei)
	return a, ok && a.UID != "" && profileName.MatchString(a.Token) && !p.accounts.Expired(share.Xunlei)
}

func (s *session) DownloadNote() string {
	if _, ok := s.p.loggedIn(); !ok {
		return errLogin.Error()
	}
	return ""
}

func (s *session) List(ctx context.Context, dir string) ([]share.Entry, error) {
	if ctx.Err() != nil {
		return nil, ctx.Err()
	}
	if dir == "" {
		return slices.Clone(s.root), nil
	}
	s.mu.Lock()
	folder, ok := s.items[dir]
	s.mu.Unlock()
	if !ok || !folder.entry.IsDir {
		return nil, errChanged
	}
	return s.read(ctx, dir)
}

func (f File) entry(parent string) (share.Entry, error) {
	if f.Name == "" || f.ID == "" || f.Kind != "drive#file" && f.Kind != "drive#folder" {
		return share.Entry{}, errChanged
	}
	e := share.Entry{ID: f.ID, Name: f.Name, Path: f.Name, IsDir: f.Kind == "drive#folder", Size: -1}
	if parent != "" {
		e.Path = parent + "/" + f.Name
	}
	if !e.IsDir {
		size, err := strconv.ParseInt(f.Size, 10, 64)
		if err != nil || size < 0 {
			return share.Entry{}, errChanged
		}
		e.Size = size
	}
	if t, err := time.Parse(time.RFC3339, f.Modified); err == nil {
		e.ModTime = t.Unix()
	}
	return e, nil
}

func (s *session) read(ctx context.Context, dir string) ([]share.Entry, error) {
	q := Request{Op: "list", ShareID: s.id, Pass: s.pass, Folder: dir}
	seen := map[string]bool{}
	pending := map[string]item{}
	s.mu.Lock()
	parent := s.items[dir].entry.Path
	s.mu.Unlock()
	out := []share.Entry{}
	for {
		res, err := s.p.ask(ctx, q)
		if err != nil {
			return nil, err
		}
		switch res.Status {
		case "PASS_CODE_EMPTY", "PASS_CODE_ERROR":
			return nil, &share.PasswordError{Label: "提取码", Wrong: s.pass != ""}
		case "DELETED", "EXPIRED", "NOT_FOUND", "CANCELED":
			return nil, share.ErrNotFound
		case "OK":
		default:
			return nil, errors.New("迅雷云盘没有开放这个分享，请在官网核对分享状态")
		}
		if res.Files == nil {
			return nil, errWeb
		}
		if dir == "" && q.Page == "" {
			s.title = res.Title
		}
		for _, f := range res.Files {
			e, err := f.entry(parent)
			if err != nil {
				return nil, err
			}
			if _, dup := pending[e.ID]; dup || e.ID == dir {
				return nil, errChanged
			}
			pending[e.ID] = item{entry: e, parent: dir}
			out = append(out, e)
		}
		if res.Next == "" {
			break
		}
		if seen[res.Next] || len(res.Files) == 0 || len(seen) >= 1000 {
			return nil, errChanged
		}
		seen[res.Next] = true
		q.Page = res.Next
		share.ReportListProgress(ctx, len(out), 0, nil)
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	for id, it := range pending {
		if prev, ok := s.items[id]; ok && prev != it {
			return nil, errChanged
		}
	}
	for id, it := range pending {
		s.items[id] = it
	}
	return out, nil
}

type task struct {
	Share    string `json:"share"`
	Pass     string `json:"pass,omitempty"`
	Folder   string `json:"folder,omitempty"`
	ID       string `json:"id"`
	Name     string `json:"name"`
	Size     int64  `json:"size"`
	Modified int64  `json:"modified,omitempty"`
	Pending  bool   `json:"pending,omitempty"`
	Receipt  []byte `json:"receipt,omitempty"`
	Magnet   []byte `json:"magnet,omitempty"` // 用户明确要求云添加的任务，永不进入临时转存回收流程
}

func (s *session) TaskSource(e share.Entry) (json.RawMessage, error) {
	s.mu.Lock()
	it, ok := s.items[e.ID]
	s.mu.Unlock()
	if !ok || e.IsDir || it.entry != e {
		return nil, errChanged
	}
	return json.Marshal(task{Share: s.id, Pass: s.pass, Folder: it.parent, ID: e.ID, Name: e.Name, Size: e.Size, Modified: e.ModTime})
}
