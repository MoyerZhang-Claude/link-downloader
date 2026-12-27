// Package xunlei 在独立的官方网页中读取分享，网页负责登录和验证。
// 引擎只发送固定操作和参数，不发送脚本，不保存网页的令牌。
package xunlei

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"errors"
	"regexp"
	"sync"
	"time"

	"pandl/internal/account"
	"pandl/internal/engine"
	"pandl/internal/provider/staging"
	"pandl/internal/share"
)

type Request struct {
	ID       string `json:"id"`
	Op       string `json:"op"`
	Profile  string `json:"profile,omitempty"`
	Owner    string `json:"owner,omitempty"`
	ShareID  string `json:"shareId,omitempty"`
	Pass     string `json:"pass,omitempty"`
	Folder   string `json:"folder,omitempty"`
	Page     string `json:"page,omitempty"`
	FileID   string `json:"fileId,omitempty"`
	Name     string `json:"name,omitempty"`
	Bytes    string `json:"bytes,omitempty"`
	Digest   string `json:"digest,omitempty"`
	Dir      string `json:"dir,omitempty"`
	Backup   string `json:"backup,omitempty"`
	InfoHash string `json:"infoHash,omitempty"`
	TaskID   string `json:"taskId,omitempty"`
	Path     string `json:"path,omitempty"`
}

type Result struct {
	Error  string `json:"error"`
	Status string `json:"status"`
	UID    string `json:"uid"`
	Title  string `json:"title"`
	Next   string `json:"next"`
	Files  []File `json:"files"`
	File   File   `json:"file"`
	URL    string `json:"url"`
	Digest string `json:"digest"`
	Dir    string `json:"dir"`
	Backup string `json:"backup"`
	Owned  bool   `json:"owned"`
	TaskID string `json:"taskId"`
}

type File struct {
	ID       string `json:"id"`
	Kind     string `json:"kind"`
	Name     string `json:"name"`
	Size     string `json:"size"`
	Modified string `json:"modified"`
	Path     string `json:"path,omitempty"`
	Digest   string `json:"digest,omitempty"`
}

type WebSink interface{ XunleiWeb(Request) }

type Provider struct {
	accounts *account.Store
	prot     account.Protector
	web      WebSink
	gate     chan struct{}
	mu       sync.Mutex
	waiting  map[string]chan Result
	polls    map[magnetKey]magnetPoll // 仅在持有 gate 时访问
}

func New(a *account.Store, web WebSink, prot account.Protector) *Provider {
	if prot == nil {
		prot = account.DefaultProtector()
	}
	return &Provider{accounts: a, web: web, prot: prot, gate: make(chan struct{}, 1), waiting: map[string]chan Result{}}
}

func (*Provider) ID() string       { return share.Xunlei }
func (*Provider) Provider() string { return share.Xunlei }

// Reply 忽略取消后到达的旧回复和重复回复。网页请求不能占住引擎的输入循环。
func (p *Provider) Reply(id string, r Result) {
	p.mu.Lock()
	ch := p.waiting[id]
	delete(p.waiting, id)
	p.mu.Unlock()
	if ch != nil {
		ch <- r
	}
}

var (
	profileName = regexp.MustCompile(`^[a-f0-9]{32}$`)
	errWeb      = errors.New("无法读取迅雷云盘网页，请检查网络，确认浏览器或系统 WebView 可用后重试")
	errLogin    = account.NeedLogin(errors.New("需要在迅雷云盘官网登录后下载"))
)

func (p *Provider) ask(ctx context.Context, q Request) (Result, error) {
	return p.send(ctx, q, nil)
}

func (p *Provider) send(ctx context.Context, q Request, beforeSend func() error) (Result, error) {
	if ctx.Err() != nil {
		return Result{}, ctx.Err()
	}
	if p.web == nil {
		return Result{}, errWeb
	}
	if q.Profile != "" && !profileName.MatchString(q.Profile) {
		return Result{}, account.ErrExpired
	}
	// 同一份登录目录不能由多个浏览器同时打开。排队中取消的请求不再打开网页。
	select {
	case p.gate <- struct{}{}:
	case <-ctx.Done():
		return Result{}, ctx.Err()
	}
	defer func() { <-p.gate }()
	if ctx.Err() != nil {
		return Result{}, ctx.Err()
	}
	// 排队期间账号可能已退出或切换，不再向旧登录窗口发送转存或回收指令。
	if q.Op == "stage" || q.Op == "saved" || q.Op == "trash" || q.InfoHash != "" {
		a, ok := p.loggedIn()
		if !ok || q.Owner != a.UID || q.Profile != a.Token {
			return Result{}, engine.Permanent(staging.ErrAccountChanged)
		}
	}
	// 其他文件可能同时排队等这一个任务。持有 gate 后再看刚才的查询结果。
	var poll magnetKey
	if q.Op == "magnetFile" {
		poll = magnetKey{q.Owner, q.TaskID, q.InfoHash}
		if delay := time.Until(p.polls[poll].next); delay > 0 {
			return Result{}, magnetWait(delay)
		}
	}
	if beforeSend != nil {
		if err := beforeSend(); err != nil {
			return Result{}, err
		}
	}
	var b [16]byte
	rand.Read(b[:])
	q.ID = hex.EncodeToString(b[:])
	ch := make(chan Result, 1)
	p.mu.Lock()
	p.waiting[q.ID] = ch
	p.mu.Unlock()
	defer func() { p.mu.Lock(); delete(p.waiting, q.ID); p.mu.Unlock() }()
	p.web.XunleiWeb(q)
	var res Result
	select {
	case <-ctx.Done():
		// 已提交的写操作即使关闭网页也可能在服务器上完成。短暂等待回执，便于续传或清理。
		if q.Op == "stage" || q.Op == "magnetSave" {
			select {
			case res = <-ch:
				return webReply(res)
			case <-time.After(12 * time.Second):
			}
		}
		p.web.XunleiWeb(Request{Op: "cancel", ID: q.ID})
		return Result{}, ctx.Err()
	case <-time.After(75 * time.Second):
		p.web.XunleiWeb(Request{Op: "cancel", ID: q.ID})
		return Result{}, errWeb
	case res = <-ch:
	}
	if q.Op == "magnetFile" && res.Error == "" {
		if res.Status == "PENDING" {
			return Result{}, p.deferMagnet(poll)
		}
		delete(p.polls, poll)
	}
	return webReply(res)
}

func webReply(res Result) (Result, error) {
	switch res.Error {
	case "":
		return res, nil
	case "login":
		return res, account.ErrExpired
	case "verify":
		return res, engine.Permanent(errors.New("迅雷云盘要求网页验证，请在官网登录并完成验证后再试"))
	case "file", "changed":
		return res, errChanged
	case "conflict":
		return res, engine.Permanent(errors.New("迅雷云盘临时目录有同名文件，请等另一项下载完成或核对文件后重试"))
	case "space":
		return res, engine.Permanent(errors.New("迅雷云盘空间不足，请检查可用容量和回收站后重试"))
	case "noLink":
		return Result{}, engine.Permanent(errors.New("迅雷云盘没有提供原文件下载地址，请在官网核对下载权限"))
	case "restore":
		return Result{}, engine.Permanent(errors.New("迅雷未确认转存完成，请在「PanDL临时转存（可删除）」核对后再试"))
	case "retained":
		return Result{}, engine.Permanent(staging.ErrRetained)
	case "missing":
		return Result{}, errMissing
	case "magnet":
		return res, engine.Permanent(errors.New("迅雷云盘没有返回完整的种子信息，请改用本机 BT 或其他应用"))
	case "magnetConflict":
		return res, engine.Permanent(errors.New("迅雷云盘中有同名文件或正在处理的任务，请先在「PanDL磁力下载」核对"))
	case "magnetHistory":
		return res, engine.Permanent(errors.New("未能核对完整的迅雷传输列表，未新建任务。请稍后重试"))
	case "magnetFailed":
		return res, engine.Permanent(errors.New("迅雷云盘没有完成此任务，请到云盘的传输列表核对"))
	case "quota":
		return res, engine.Permanent(errors.New("迅雷云盘的云添加次数已用完，请改用本机 BT 或其他应用"))
	case "magnetPending":
		return res, errMagnetPending
	default:
		return res, errWeb
	}
}

func (*Provider) StartQR(context.Context) (account.QRCode, error) {
	return account.QRCode{}, errors.New("请在迅雷云盘官网登录")
}
func (*Provider) PollQR(context.Context, string) (account.QRState, *account.Account, error) {
	return account.QRRejected, nil, errors.New("请在迅雷云盘官网登录")
}

// Token 是本软件用随机数生成的独立浏览器配置名。登录只保存在该配置中。
func (p *Provider) LoginToken(ctx context.Context, profile string) (*account.Account, error) {
	a, err := p.Check(ctx, account.Account{Provider: share.Xunlei, Token: profile})
	if err != nil {
		return nil, err
	}
	return &a, nil
}

func (p *Provider) Check(ctx context.Context, a account.Account) (account.Account, error) {
	if !profileName.MatchString(a.Token) {
		return a, account.ErrExpired
	}
	r, err := p.ask(ctx, Request{Op: "account", Profile: a.Token})
	if err != nil {
		return a, err
	}
	if r.UID == "" || r.UID == "0" || a.UID != "" && a.UID != r.UID {
		return a, account.ErrExpired
	}
	a.UID = r.UID
	return a, nil
}

func (p *Provider) Forget(ctx context.Context, profile string) error {
	if !profileName.MatchString(profile) {
		return errors.New("迅雷云盘登录目录无效")
	}
	r, err := p.ask(ctx, Request{Op: "forget", Profile: profile})
	if err != nil || r.Status != "OK" {
		return errors.New("迅雷云盘登录信息清理失败，请稍后重试")
	}
	return nil
}
