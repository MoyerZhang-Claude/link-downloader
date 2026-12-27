package engine

import (
	"context"
	"errors"
	"fmt"
	"net"
	"net/http"
	"runtime"
	"syscall"
	"time"
)

var (
	// ErrNoRange 表示服务器不支持分段下载，引擎会自动降级为单连接。
	ErrNoRange      = errors.New("服务器不支持分段下载")
	errStall        = errors.New("连接长时间收不到数据")
	errTaken        = errors.New("剩下的部分已经交给别的连接")
	errPrematureEOF = errors.New("连接提前断开")
	// errSlowCut：这条连接先快后慢（被服务器限速了），主动断开重连；errSlowRenew：重连后也快不起来，换个下载地址再连
	errSlowCut   = errors.New("连接被限速，重新连接")
	errSlowRenew = errors.New("重新连接后仍被限速，换下载地址")
)

// BatchWait 表示一批文件共用的云端任务仍在准备，暂时让出下载名额。
// 仅由能确认整批都要等待的来源返回，不消耗失败重试次数。
type BatchWait struct {
	Phase string
	Delay time.Duration
}

func (e *BatchWait) Error() string { return e.Phase }

// HTTPError 表示服务器返回了非预期的状态码。
type HTTPError struct {
	Code   int
	Status string
}

func (e *HTTPError) Error() string {
	if e.Code == 509 {
		return "流量配额已用完（509），稍后会自动重试"
	}
	if e.Status != "" {
		return "服务器返回 " + e.Status
	}
	return fmt.Sprintf("服务器返回 %d", e.Code)
}

// ThrottleError 表示平台要求等一段时间再请求（如 Telegram 的 FLOOD_WAIT）：连接会至少等 Wait 再重试。
type ThrottleError struct {
	Wait time.Duration
	Msg  string
}

func (e *ThrottleError) Error() string {
	if e.Msg != "" {
		return e.Msg
	}
	return fmt.Sprintf("请求太频繁，%d 秒后重试", int(e.Wait.Seconds()+0.5))
}

// RefreshError 表示下载凭证失效了（如 Telegram 的 FILE_REFERENCE_EXPIRED）：引擎会重新获取来源再继续。
type RefreshError struct{ Err error }

func (e *RefreshError) Error() string { return e.Err.Error() }
func (e *RefreshError) Unwrap() error { return e.Err }

// throttleWait 返回 err 里要求的等待时间（不是 ThrottleError 时为 0）。
func throttleWait(err error) time.Duration {
	var te *ThrottleError
	if errors.As(err, &te) {
		return te.Wait
	}
	return 0
}

// PermanentError 表示重试也没用的错误（比如磁盘写满、文件不存在），任务不会自动重试。
type PermanentError struct{ Err error }

func (e *PermanentError) Error() string { return e.Err.Error() }
func (e *PermanentError) Unwrap() error { return e.Err }

// Permanent 把错误标记为“不值得自动重试”。
func Permanent(err error) error {
	if err == nil {
		return nil
	}
	return &PermanentError{Err: err}
}

// IsPermanent 判断错误是否不值得自动重试。
func IsPermanent(err error) bool {
	var p *PermanentError
	return errors.As(err, &p)
}

type errKind int

const (
	kindRetry     errKind = iota // 网络抖动等，稍后重试
	kindThrottle                 // 服务器限流/繁忙，等久一点再试
	kindRefresh                  // 下载地址失效，需要重新获取
	kindNoRange                  // 服务器不支持分段
	kindFatal                    // 直接失败
	kindSlowCut                  // 先快后慢：马上重连（不算失败）
	kindSlowRenew                // 重连也没用：换个下载地址再连
)

func classify(err error) errKind {
	if errors.Is(err, ErrNoRange) {
		return kindNoRange
	}
	if errors.Is(err, errSlowCut) {
		return kindSlowCut
	}
	if errors.Is(err, errSlowRenew) {
		return kindSlowRenew
	}
	if IsPermanent(err) || errors.Is(err, context.Canceled) {
		return kindFatal
	}
	var te *ThrottleError
	if errors.As(err, &te) {
		return kindThrottle
	}
	var re *RefreshError
	if errors.As(err, &re) {
		return kindRefresh
	}
	var he *HTTPError
	if errors.As(err, &he) {
		switch {
		case he.Code == http.StatusUnauthorized, he.Code == http.StatusForbidden,
			he.Code == http.StatusNotFound, he.Code == http.StatusGone,
			he.Code == http.StatusPreconditionFailed: // 412：如夸克的 __puus 过期，刷新地址和 cookie 后重试
			return kindRefresh
		case he.Code == http.StatusTooManyRequests, he.Code == http.StatusServiceUnavailable, he.Code == 509:
			return kindThrottle
		case he.Code >= 500:
			return kindRetry
		default:
			return kindFatal
		}
	}
	return kindRetry
}

// NetworkTimeout 是没有收到应答，不足以判定整机离线。只让这一项退避。
// 拒绝、代理、登录、站点限速和内容错误仍按各自原有的次数处理。
func NetworkTimeout(err error) bool {
	if err == nil || IsPermanent(err) || errors.Is(err, context.Canceled) {
		return false
	}
	var op *net.OpError
	var dns *net.DNSError
	var httpErr *HTTPError
	var throttle *ThrottleError
	var refresh *RefreshError
	if errors.As(err, &op) && op.Op == "proxyconnect" || errors.As(err, &dns) || errors.As(err, &httpErr) || errors.As(err, &throttle) || errors.As(err, &refresh) {
		return false
	}
	var n net.Error
	return errors.Is(err, errStall) || errors.As(err, &n) && n.Timeout()
}

// Offline 只认系统明确报告的断网、路由不可达和暂时无法解析地址。
// 网站拒绝、节点连接超时、错误的域名和证书不应挡住整个队列。
func Offline(err error) bool {
	if err == nil || IsPermanent(err) || errors.Is(err, context.Canceled) {
		return false
	}
	var op *net.OpError
	if errors.As(err, &op) && op.Op == "proxyconnect" {
		return false
	}
	var dns *net.DNSError
	if errors.As(err, &dns) {
		return !dns.IsNotFound && (dns.IsTimeout || dns.IsTemporary)
	}
	if errors.Is(err, syscall.ENETUNREACH) || errors.Is(err, syscall.ENETDOWN) || errors.Is(err, syscall.EHOSTUNREACH) {
		return true
	}
	// Winsock 的三个对应错误码，和 Go 在 Windows 上合成的 POSIX 常量不同。
	return runtime.GOOS == "windows" && (errors.Is(err, syscall.Errno(10050)) || errors.Is(err, syscall.Errno(10051)) || errors.Is(err, syscall.Errno(10065)))
}
