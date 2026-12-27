package engine

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"net/http"
	"path/filepath"
	"sync/atomic"
	"testing"
	"testing/synctest"
	"time"
)

// 前 limit 条 Range 正常收数据；它们没有结束前，额外的请求都会被拒绝。
type limitedRanges struct {
	data             []byte
	limit            int32
	status           int
	unavailableAt    time.Time
	active, rejected atomic.Int32
}

func (s *limitedRanges) RoundTrip(req *http.Request) (*http.Response, error) {
	var start, end int
	if _, err := fmt.Sscanf(req.Header.Get("Range"), "bytes=%d-%d", &start, &end); err != nil {
		return nil, err
	}
	if s.active.Add(1) > s.limit || !s.unavailableAt.IsZero() && !time.Now().Before(s.unavailableAt) {
		s.active.Add(-1)
		s.rejected.Add(1)
		return &http.Response{StatusCode: s.status, Body: http.NoBody}, nil
	}
	h := http.Header{"Content-Range": {fmt.Sprintf("bytes %d-%d/%d", start, end, len(s.data))}}
	body := &limitedRangeBody{req.Context(), bytes.NewReader(s.data[start : end+1]), s}
	return &http.Response{StatusCode: http.StatusPartialContent, Header: h, Body: body}, nil
}

type limitedRangeBody struct {
	ctx    context.Context
	data   *bytes.Reader
	server *limitedRanges
}

func (b *limitedRangeBody) Read(p []byte) (int, error) {
	select {
	case <-b.ctx.Done():
		return 0, b.ctx.Err()
	case <-time.After(time.Second):
		return b.data.Read(p[:min(len(p), 1024)])
	}
}

func (b *limitedRangeBody) Close() error {
	b.server.active.Add(-1)
	return nil
}

func TestShrinkOn503(t *testing.T) {
	// 每段需 384 秒，长于一条连接连续 8 次退避总时长的上限（315 秒）。
	const part = 384 << 10
	for _, tc := range []struct {
		name            string
		segments, limit int
		pause           bool
	}{
		{"one", 1, 1, false}, {"two_to_one", 2, 1, false}, {"five_to_four", 5, 4, false},
		{"five_to_two", 5, 2, false}, {"five", 5, 5, false}, {"resume", 8, 2, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			path := filepath.Join(t.TempDir(), "out")
			data := randomData(t, tc.segments*part)
			synctest.Test(t, func(t *testing.T) {
				srv := &limitedRanges{data: data, limit: int32(tc.limit), status: 503}
				var received atomic.Int64
				opts := Options{Path: path, Conns: tc.segments, MinSplit: part, Client: &http.Client{Transport: srv}, Counter: &received}
				source := func(context.Context, bool) (*Source, error) {
					return &Source{URL: "https://example.invalid/file", Size: int64(len(data)), NoRedirect: true, MaxConns: 5, ShrinkOn503: true}, nil
				}
				d := New(opts, source, State{})
				// 多余连接首次 503 后退避一次再确认。健康连接仍在写，随后不应继续重试。
				wantRejected := int32(2 * (min(tc.segments, 5) - tc.limit))
				if tc.pause {
					ctx, cancel := context.WithCancel(context.Background())
					defer cancel()
					timer := time.AfterFunc(10*time.Second, cancel)
					defer timer.Stop()
					err := d.Run(ctx)
					if !errors.Is(err, context.Canceled) || srv.active.Load() != 0 || srv.rejected.Load() != wantRejected {
						t.Fatalf("暂停时连接未收回：%v，活动 %d，拒绝 %d", err, srv.active.Load(), srv.rejected.Load())
					}
					st := d.State()
					if !st.Started || len(st.Segments) != min(tc.segments, 5) || d.Downloaded() <= 0 {
						t.Fatalf("缺少续传进度：%+v", st)
					}
					srv.rejected.Store(0)
					d = New(opts, source, st)
				}
				if err := d.Run(context.Background()); err != nil {
					t.Fatal(err)
				}
				if srv.active.Load() != 0 || srv.rejected.Load() != wantRejected {
					t.Fatalf("活动 %d，拒绝 %d，预期拒绝 %d", srv.active.Load(), srv.rejected.Load(), wantRejected)
				}
				if d.Downloaded() != int64(len(data)) || received.Load() != int64(len(data)) || len(d.State().Segments) != 0 {
					t.Fatalf("丢失或重复下载：已写 %d，接收 %d，进度 %+v", d.Downloaded(), received.Load(), d.State())
				}
				checkFile(t, path, data)
			})
		})
	}
}

func TestShrinkOn503KeepsRetryLimit(t *testing.T) {
	for _, tc := range []struct {
		name                 string
		conns, limit, status int
		enabled, loseLast    bool
	}{
		{"one_unavailable", 1, 0, 503, true, false}, {"all_unavailable", 5, 0, 503, true, false},
		{"after_shrink", 2, 1, 503, true, true}, {"not_enabled", 2, 1, 503, false, false},
		{"other_status", 2, 1, 429, true, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			path := filepath.Join(t.TempDir(), "out")
			synctest.Test(t, func(t *testing.T) {
				srv := &limitedRanges{data: make([]byte, tc.conns*64<<10), limit: int32(tc.limit), status: tc.status}
				if tc.loseLast {
					// 幸存的连接能下完第一段，但接手第二段时服务已完全不可用。
					srv.unavailableAt = time.Now().Add(10 * time.Second)
				}
				opts := Options{Path: path, Conns: tc.conns, MinSplit: 64 << 10, MaxRetries: 1, Client: &http.Client{Transport: srv}}
				d := New(opts, func(context.Context, bool) (*Source, error) {
					return &Source{URL: "https://example.invalid/file", Size: int64(len(srv.data)), ShrinkOn503: tc.enabled}, nil
				}, State{})
				var he *HTTPError
				if err := d.Run(context.Background()); !errors.As(err, &he) || he.Code != tc.status {
					t.Fatalf("应保留原错误 %d，实际 %v", tc.status, err)
				}
				rejected := srv.rejected.Load()
				blocked := int32(tc.conns - tc.limit)
				if tc.loseLast {
					if d.Downloaded() != 64<<10 || len(d.State().Segments) != 1 || rejected != 4 {
						t.Fatalf("最后一条连接的失败丢失：拒绝 %d，进度 %+v", rejected, d.State())
					}
				} else if rejected < blocked+1 || rejected > 2*blocked {
					t.Fatalf("每条连接最多重试一次，实际拒绝 %d", rejected)
				}
				if srv.active.Load() != 0 || len(d.State().Segments) == 0 {
					t.Fatalf("重试次数或状态有误：拒绝 %d，活动 %d，进度 %+v", srv.rejected.Load(), srv.active.Load(), d.State())
				}
			})
		})
	}
}
