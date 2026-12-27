package telegram

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"strconv"
	"time"

	"github.com/gotd/td/telegram"
	"github.com/gotd/td/tg"
	"github.com/gotd/td/tgerr"

	"pandl/internal/engine"
	"pandl/internal/problem"
	"pandl/internal/queue"
)

// 每个文件最多同时用几条连接（每个数据中心一共 filePoolSize 条，几个文件同时下载时分着用）。
const connsPerFile = 8

// 一块读得比这慢就记一条日志（排查网络问题用）。
const slowPart = 8 * time.Second

// 每次请求的大小：Telegram 规定最大 1MB，offset 是 4KB 的倍数，一次请求不能跨过 1MB 的整数倍位置。
// 网络慢时用小一点的（见 lane.adapt）。
const (
	partMax   = 1 << 20
	partMin   = 64 << 10
	partAlign = 4 << 10
)

// taskSource 是保存在下载任务里的信息（重新打开软件后还能继续下载）。
type taskSource struct {
	Peer    Peer   `json:"peer"`
	MsgID   int    `json:"msg"`
	DocID   int64  `json:"doc"` // 原有文档 ID，照片任务为 photo.id
	DocHash int64  `json:"dh"`
	FileRef []byte `json:"ref"`
	DC      int    `json:"dc"`
	Size    int64  `json:"size"`
	Photo   string `json:"photo,omitempty"` // 照片的尺寸标识。旧任务和文档保持为空
	Owner   int64  `json:"owner,omitempty"` // 私聊任务绑定发起下载的账号
}

func (it *Item) source(peer Peer, owner int64) taskSource {
	src := taskSource{Peer: peer, MsgID: it.MsgID, Size: it.Size}
	if peer.Kind == kindDirect {
		src.Owner = owner
		src.Peer.Title, src.Peer.Username = "", ""
	}
	if p := it.photo; p != nil {
		src.DocID, src.DocHash, src.FileRef, src.DC, src.Photo = p.ID, p.AccessHash, p.FileReference, p.DCID, it.photoSize
	} else if d := it.doc; d != nil {
		src.DocID, src.DocHash, src.FileRef, src.DC = d.ID, d.AccessHash, d.FileReference, d.DCID
	}
	return src
}

func (src taskSource) location() tg.InputFileLocationClass {
	if src.Photo != "" {
		return &tg.InputPhotoFileLocation{ID: src.DocID, AccessHash: src.DocHash, FileReference: src.FileRef, ThumbSize: src.Photo}
	}
	return &tg.InputDocumentFileLocation{ID: src.DocID, AccessHash: src.DocHash, FileReference: src.FileRef}
}

var errMediaChanged = errors.New("这条消息里的文件已经被删除或替换了")

func accessDenied(err error) bool {
	return errors.Is(err, errProtected) || errors.Is(err, errOnce) || errors.Is(err, errInaccessible) || errors.Is(err, ErrNotLoggedIn) ||
		tgerr.Is(err, "CHANNEL_PRIVATE", "CHANNEL_INVALID", "CHAT_ID_INVALID", "PEER_ID_INVALID", "USER_ID_INVALID", "USER_DEACTIVATED")
}

func (src taskSource) sameAttachment(next taskSource) bool {
	return next.MsgID == src.MsgID && next.DocID == src.DocID && next.Photo == src.Photo && (src.Size == 0 || next.Size == src.Size)
}

// 刷新文件引用时要核对所属对话、具体消息和图片尺寸，防止与已保存的部分串在一起。
func (src taskSource) refreshed(msgs []tg.MessageClass) (taskSource, error) {
	for _, mc := range msgs {
		if mc.GetID() != src.MsgID || !src.Peer.owns(mc) {
			continue
		}
		if msg, ok := mc.(*tg.Message); ok {
			if err := protected(src.Peer, msg); err != nil {
				return taskSource{}, err
			}
		}
		if it := itemFromMessage(src.Peer, mc); it != nil {
			next := it.source(src.Peer, src.Owner)
			if src.sameAttachment(next) {
				return next, nil
			}
		}
	}
	return taskSource{}, errMediaChanged
}

// TaskRequests 把选中的文件转成下载任务（ids 是扫描结果里的 ID）。找不到的 ID 放在 errs 里。
func (m *Manager) TaskRequests(sessionID string, ids []string, saveDir string) (reqs []queue.AddRequest, errs []string, err error) {
	sess, err := m.session(sessionID)
	if err != nil {
		return nil, nil, err
	}
	for _, id := range ids {
		n, _ := strconv.Atoi(id)
		sess.mu.Lock()
		it := sess.items[n]
		sess.mu.Unlock()
		if it == nil || it.doc == nil && it.photo == nil {
			errs = append(errs, fmt.Sprintf("第 %s 条消息不在扫描结果里", id))
			continue
		}
		src, err := m.store.encodeSource(it.source(sess.peer, sess.login.user))
		if err != nil {
			return nil, nil, err
		}
		reqs = append(reqs, queue.AddRequest{Provider: ProviderID, Source: src, Name: it.Name, NameFixed: true,
			SaveDir: saveDir, Size: it.Size, Due: it.due(sess.peer, time.Now())})
	}
	if !m.sessionActive(sess) {
		return nil, nil, errChooseAgain
	}
	return reqs, errs, nil
}

// Resolver 是下载队列用的 Telegram 适配器。
type Resolver struct{ m *Manager }

// NewResolver 创建下载队列用的适配器。
func NewResolver(m *Manager) *Resolver { return &Resolver{m: m} }

// Resolve 实现 queue.Resolver：给出读取文件内容的方法（不是 HTTP 地址）。
// refresh 为 true 表示文件信息（file_reference）过期了：重新读一次消息拿新的。
func (r *Resolver) Resolve(ctx context.Context, raw json.RawMessage, refresh bool) (*engine.Source, error) {
	m := r.m
	src, err := m.store.decodeSource(raw)
	if err != nil {
		return nil, engine.Permanent(errors.New("任务信息损坏，请删除后重新下载"))
	}
	if err := m.store.checkOwner(src.Owner); err != nil {
		return nil, err
	}
	login := m.store.currentLogin()
	client, api, err := m.api(ctx)
	if err != nil {
		if errors.Is(err, ErrNotLoggedIn) || errors.Is(err, ErrNoAPI) {
			return nil, engine.Permanent(&friendlyError{msg: "Telegram 没有登录：登录后点「继续」", err: err})
		}
		return nil, err
	}
	if refresh {
		engine.ReportPhase(ctx, "正在重新获取文件信息…")
	} else {
		engine.ReportPhase(ctx, "正在核对 Telegram 附件和保存权限…")
	}
	previous := src
	src, err = m.current(ctx, api, login, previous, refresh)
	if err != nil {
		if telegram.IsAuthLost(err) {
			m.authLost(client, login)
			return nil, engine.Permanent(problem.With(problem.LoginExpired, errors.New("Telegram 登录已失效：重新登录后点「继续」")))
		}
		if errors.Is(err, errMediaChanged) || accessDenied(err) {
			return nil, engine.Permanent(friendly(err))
		}
		return nil, friendly(err)
	}
	out := &engine.Source{Size: src.Size, MaxConns: connsPerFile}
	if src.DocHash != previous.DocHash || src.DC != previous.DC || src.Size != previous.Size || !bytes.Equal(src.FileRef, previous.FileRef) {
		out.Persist, err = m.store.encodeSource(src)
		if err != nil {
			return nil, engine.Permanent(err)
		}
	}
	loc := src.location()
	dc := src.DC
	out.Open = func(ctx context.Context, offset, end int64) (io.ReadCloser, error) {
		if err := m.store.checkOwner(src.Owner); err != nil {
			return nil, err
		}
		if login != m.store.currentLogin() {
			return nil, engine.Permanent(ErrNotLoggedIn)
		}
		// 每次都取当前的连接：中途换了代理、重新登录过，旧的连接已经关掉了，重试时不能还用它
		cur, err := m.client(ctx)
		if err != nil {
			return nil, err
		}
		inv, err := cur.FileDC(ctx, dc)
		if err != nil {
			return nil, friendly(err)
		}
		if login != m.store.currentLogin() {
			return nil, engine.Permanent(ErrNotLoggedIn)
		}
		return &fileReader{ctx: ctx, m: m, api: tg.NewClient(inv), client: cur, login: login, loc: loc, owner: src.Owner, size: out.Size, dc: dc, lane: m.lane(dc),
			pos: offset - offset%partAlign, skip: int(offset % partAlign), end: end}, nil
	}
	return out, nil
}

// fileReader 从 Telegram 一块一块地读文件（从 pos 开始，读到 end 为止）。
type fileReader struct {
	client *telegram.Client
	login  loginStamp
	ctx    context.Context
	m      *Manager
	dc     int
	lane   *lane
	api    *tg.Client
	loc    tg.InputFileLocationClass
	owner  int64
	size   int64
	pos    int64 // 下一块从哪里开始读（4KB 对齐）
	skip   int   // 下一块开头要丢掉的字节数（起点没对齐时）
	end    int64
	buf    []byte
	eof    bool
}

// partLimit 返回从 pos 开始这一块可以读多少：不超过 want（1MB 的 1/2ⁿ），而且不跨过下一个 1MB 边界。
func partLimit(pos, want int64) int {
	room := partMax - int(pos%partMax)
	l := int(want)
	for l > room {
		l >>= 1
	}
	if l < partAlign {
		l = partAlign
	}
	return l
}

// part 是一次请求的结果：要了 limit 字节（文件末尾给得少一点）。
type part struct {
	file  tg.UploadFileClass
	limit int
}

func (r *fileReader) Read(p []byte) (int, error) {
	if r.owner != 0 {
		if err := r.m.store.checkOwner(r.owner); err != nil {
			return 0, err
		}
	}
	for len(r.buf) == 0 {
		if r.eof || r.pos >= r.end || (r.size > 0 && r.pos >= r.size) {
			return 0, io.EOF
		}
		pos := r.pos
		res, took, cold, err := laneDo(r.ctx, r.lane, func(ctx context.Context) (part, error) {
			limit := partLimit(pos, r.lane.part.Load())
			f, err := r.api.UploadGetFile(ctx, &tg.UploadGetFileRequest{Location: r.loc, Offset: pos, Limit: limit})
			return part{f, limit}, err
		})
		if r.ctx.Err() != nil {
			return 0, r.ctx.Err()
		}
		if r.owner != 0 {
			if err := r.m.store.checkOwner(r.owner); err != nil {
				return 0, err
			}
		}
		timedOut := errors.Is(err, context.DeadlineExceeded)
		if r.owner == 0 && (took > slowPart || err != nil) {
			log.Printf("Telegram 下载：DC%d 第 %d MB 起的 %d KB 用了 %.1f 秒（%v）", r.dc, pos>>20, res.limit>>10, took.Seconds(),
				errText(err))
		}
		if timedOut || (err == nil && !cold) {
			r.lane.adapt(res.limit, took, timedOut)
		}
		if timedOut {
			return 0, fmt.Errorf("Telegram 服务器 %.0f 秒没有回应，换一个请求重试", took.Seconds()) // 下载引擎会马上重试
		}
		if err != nil {
			return 0, r.mapErr(err)
		}
		limit := res.limit
		f, ok := res.file.(*tg.UploadFile)
		if !ok {
			return 0, engine.Permanent(errors.New("Telegram 要求从 CDN 下载这个文件，暂不支持"))
		}
		data := f.Bytes
		if len(data) < limit {
			r.eof = true // 最后一块
		}
		r.pos += int64(limit)
		if r.skip > 0 {
			data = data[min(r.skip, len(data)):]
			r.skip = 0
		}
		r.buf = data
	}
	n := copy(p, r.buf)
	r.buf = r.buf[n:]
	return n, nil
}

func (r *fileReader) Close() error { return nil }

func errText(err error) string {
	if err == nil {
		return "成功"
	}
	return err.Error()
}

func (r *fileReader) mapErr(err error) error {
	if r.ctx.Err() != nil {
		return r.ctx.Err()
	}
	if d, ok := tgerr.AsFloodWait(err); ok {
		msg := fmt.Sprintf("Telegram 限速，%s后继续", humanWait(d))
		if tgerr.Is(err, tgerr.ErrPremiumFloodWait) {
			msg = fmt.Sprintf("Telegram 对非会员限速，%s后继续（Telegram Premium 不限速）", humanWait(d))
		}
		return &engine.ThrottleError{Wait: d, Msg: msg}
	}
	if rpc, ok := tgerr.As(err); ok {
		switch {
		case rpc.Type == "FILE_REFERENCE_EXPIRED" || rpc.Type == "FILE_REFERENCE_INVALID" ||
			len(rpc.Type) > 15 && rpc.Type[:15] == "FILE_REFERENCE_":
			return &engine.RefreshError{Err: errors.New("文件信息过期了")}
		case rpc.Type == "OFFSET_INVALID" || rpc.Type == "LIMIT_INVALID":
			log.Printf("Telegram 下载参数不对：%v（offset=%d）", err, r.pos)
			return engine.Permanent(friendly(err))
		case rpc.Type == "FILE_ID_INVALID" || rpc.Type == "LOCATION_INVALID" || rpc.Type == "MEDIA_EMPTY":
			return engine.Permanent(friendly(err))
		case rpc.Code == 420 || rpc.Code >= 500:
			return &engine.ThrottleError{Wait: 3 * time.Second, Msg: "Telegram 服务器忙，稍后继续"}
		}
	}
	if telegram.IsAuthLost(err) {
		r.m.authLost(r.client, r.login)
		return engine.Permanent(problem.With(problem.LoginExpired, errors.New("Telegram 登录已失效：重新登录后点「继续」")))
	}
	return friendly(err) // 网络问题等：引擎会自动重试
}
