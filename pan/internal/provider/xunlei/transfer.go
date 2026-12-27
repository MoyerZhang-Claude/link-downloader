package xunlei

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/url"
	"regexp"
	"strconv"
	"strings"

	"pandl/internal/account"
	"pandl/internal/engine"
	"pandl/internal/provider/staging"
	"pandl/internal/share"
)

var (
	remoteID   = regexp.MustCompile(`^[A-Za-z0-9_+=-]{1,256}$`)
	gcid       = regexp.MustCompile(`^[a-fA-F0-9]{40}$`)
	errMissing = engine.Permanent(errors.New("迅雷临时副本已不在原位置，请核对后重新解析"))
	errReceipt = engine.Permanent(errors.New("无法核对本机的迅雷转存记录，请在「PanDL临时转存（可删除）」检查副本"))
	errPending = engine.Permanent(errors.New("迅雷转存结果未确认，已停止重复转存。请检查「PanDL临时转存（可删除）」后重新解析"))
)

func (s *session) Stage(context.Context) (share.Stage, error) {
	return share.Stage{Need: true, Optional: true, Drive: "迅雷云盘", Free: -1,
		Why: "优先直接下载，必要时转存到迅雷云盘的「PanDL临时转存（可删除）」。下载完成或移除任务后，只将能确认由本任务转存的副本移入回收站，无法核实时保留并提醒"}, nil
}

// 回执不含下载地址、登录凭据或提取码。仅能由本机还原，并且绑定原账号、原文件和目标目录。
type receipt struct {
	Owner, Share, Original, Name string
	Dir, Backup, Digest          string
	Size                         int64
	Owned                        bool
}

func (r receipt) valid(t task) bool {
	return r.Owner != "" && r.Share == t.Share && r.Original == t.ID && r.Name == t.Name && r.Size == t.Size &&
		validShare.MatchString(t.Share) && remoteID.MatchString(t.ID) && remoteID.MatchString(r.Dir) && remoteID.MatchString(r.Backup) &&
		r.Dir != "0" && r.Backup != "0" && r.Dir != r.Backup && r.Dir != t.ID && r.Backup != t.ID && gcid.MatchString(r.Digest)
}

func (p *Provider) unpack(t task) (receipt, error) {
	var r receipt
	if p.prot == nil {
		return r, errReceipt
	}
	b, err := p.prot.Unprotect(t.Receipt)
	if err != nil || json.Unmarshal(b, &r) != nil || !r.valid(t) {
		return receipt{}, errReceipt
	}
	return r, nil
}

func (r receipt) request(op string, a account.Account) Request {
	return Request{Op: op, Profile: a.Token, Owner: a.UID, ShareID: r.Share, FileID: r.Original, Dir: r.Dir, Backup: r.Backup,
		Name: r.Name, Bytes: strconv.FormatInt(r.Size, 10), Digest: r.Digest}
}

func (p *Provider) current(a account.Account) bool {
	cur, ok := p.loggedIn()
	return ok && cur.Token == a.Token && cur.UID == a.UID
}

func (p *Provider) Resolve(ctx context.Context, raw json.RawMessage, _ bool) (*engine.Source, error) {
	var t task
	if json.Unmarshal(raw, &t) != nil || t.Name == "" || t.Size < 0 {
		return nil, errChanged
	}
	if len(t.Magnet) > 0 {
		return p.resolveMagnet(ctx, t)
	}
	if !validShare.MatchString(t.Share) || !remoteID.MatchString(t.ID) {
		return nil, errChanged
	}
	if t.Pending {
		return nil, errPending
	}
	a, ok := p.loggedIn()
	if !ok {
		return nil, engine.Permanent(errLogin)
	}
	var saved receipt
	var persist json.RawMessage
	if len(t.Receipt) > 0 {
		r, err := p.unpack(t)
		if err != nil {
			return nil, err
		}
		if r.Owner != staging.Owner(a.UID) {
			return nil, engine.Permanent(staging.ErrAccountChanged)
		}
		saved = r
	} else {
		engine.ReportPhase(ctx, "在迅雷云盘核对文件")
		q := Request{Op: "link", Profile: a.Token, Owner: a.UID, ShareID: t.Share, Pass: t.Pass, Folder: t.Folder, FileID: t.ID}
		r, err := p.ask(ctx, q)
		if err != nil {
			return nil, err
		}
		if !p.current(a) {
			return nil, engine.Permanent(staging.ErrAccountChanged)
		}
		e, err := r.File.entry("")
		if err != nil || r.Status != "OK" || e.IsDir || e.ID != t.ID || e.Size != t.Size || e.Name != t.Name || t.Modified != 0 && t.Modified != e.ModTime {
			return nil, errChanged
		}
		if r.URL != "" {
			return source(r.URL, t, r.Digest, nil)
		}
		// 不能证明原文件身份或不能保存回执时，不对网盘执行写操作。
		if p.prot == nil || !gcid.MatchString(r.Digest) || staging.Owner(a.UID) == "" {
			return nil, errReceipt
		}
		engine.ReportPhase(ctx, "正在转存到你的迅雷云盘")
		q.Op, q.Name, q.Bytes, q.Digest = "stage", t.Name, strconv.FormatInt(t.Size, 10), r.Digest
		// 先记录转存意图。进程终止、网页超时或回执丢失都不应偷偷再转存或丢失清理提醒。
		var pending json.RawMessage
		result, err := p.send(ctx, q, func() error {
			intent := t
			intent.Pending = true
			b, _ := json.Marshal(intent)
			if err := engine.PersistSource(ctx, b); err != nil {
				return err
			}
			if err := ctx.Err(); err != nil {
				if saveErr := engine.PersistSource(ctx, raw); saveErr != nil {
					return saveErr
				}
				return err
			}
			pending = b
			return nil
		})
		if err != nil {
			if len(pending) == 0 {
				return nil, err
			}
			switch result.Error {
			case "conflict", "file", "changed", "space", "login", "verify":
				// 官网明确拒绝了操作，可以在原问题解决后重试。
				if saveErr := engine.PersistSource(ctx, raw); saveErr != nil {
					return nil, saveErr
				}
				return nil, err
			}
			return &engine.Source{Persist: pending}, errPending
		}
		saved = receipt{Owner: staging.Owner(a.UID), Share: t.Share, Original: t.ID, Name: t.Name, Size: t.Size, Dir: result.Dir,
			Backup: result.Backup, Digest: r.Digest, Owned: result.Owned}
		if result.Status != "OK" || !saved.valid(t) {
			return &engine.Source{Persist: pending}, errReceipt
		}
		b, _ := json.Marshal(saved)
		t.Receipt, err = p.prot.Protect(b)
		if err != nil || len(t.Receipt) == 0 {
			return &engine.Source{Persist: pending}, errReceipt
		}
		persist, _ = json.Marshal(t)
		if err = engine.PersistSource(ctx, persist); err != nil {
			return &engine.Source{Persist: persist}, err
		}
	}
	partial := &engine.Source{Persist: persist}
	if !p.current(a) {
		return partial, engine.Permanent(staging.ErrAccountChanged)
	}
	engine.ReportPhase(ctx, "正在核对迅雷转存副本")
	link, err := p.ask(ctx, saved.request("saved", a))
	if err != nil {
		return partial, err
	}
	if !p.current(a) {
		return partial, engine.Permanent(staging.ErrAccountChanged)
	}
	if link.Status != "OK" {
		return partial, errReceipt
	}
	return source(link.URL, t, saved.Digest, persist)
}

func source(address string, t task, digest string, persist json.RawMessage) (*engine.Source, error) {
	src := &engine.Source{Persist: persist}
	u, err := url.Parse(address)
	if err != nil || u.Scheme != "https" || u.User != nil || u.Host != u.Hostname() || !strings.HasSuffix(strings.ToLower(u.Host), ".xunlei.com") {
		return src, engine.Permanent(errors.New("迅雷云盘返回的下载地址无法核实，请重新解析"))
	}
	src.URL, src.Size, src.FileName = address, t.Size, t.Name
	src.NoRedirect = true
	src.ShrinkOn503 = true // 并行太多时迅雷返回 503：多出来的连接退出，剩下的由正常的连接接手。不然其中一条重试 8 次，整个任务就失败了
	src.Header = http.Header{"Referer": {"https://pan.xunlei.com/"}}
	if gcid.MatchString(digest) {
		src.Verify, src.VerifyName = engine.VerifyGCID(digest), "GCID"
	}
	return src, nil
}

// Finish 由队列持久化后调用。网页再检查原目录、文件归属和内容，只允许将单个副本移到回收站。
func (p *Provider) Finish(ctx context.Context, raw json.RawMessage) error {
	var t task
	if json.Unmarshal(raw, &t) != nil || t.Pending || len(t.Magnet) > 0 && len(t.Receipt) > 0 {
		return staging.ErrRetained
	}
	if len(t.Receipt) == 0 {
		return nil
	}
	r, err := p.unpack(t)
	if err != nil || !r.Owned {
		return staging.ErrRetained
	}
	a, ok := p.loggedIn()
	if !ok {
		return errLogin
	}
	if r.Owner != staging.Owner(a.UID) {
		return staging.ErrRetained
	}
	res, err := p.ask(ctx, r.request("trash", a))
	if errors.Is(err, errMissing) {
		return nil
	}
	if err != nil {
		return err
	}
	if res.Status != "OK" {
		return staging.ErrRetained
	}
	return nil
}
