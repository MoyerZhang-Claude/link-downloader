package queue

import (
	"context"
	"encoding/json"
	"net/http/httptest"
	"sync/atomic"
	"testing"
	"time"

	"pandl/internal/config"
	"pandl/internal/engine"
)

type batchResolver struct {
	url   string
	ready atomic.Bool
	calls atomic.Int32
}

func (b *batchResolver) Resolve(context.Context, json.RawMessage, bool) (*engine.Source, error) {
	b.calls.Add(1)
	if !b.ready.Load() {
		return nil, &engine.BatchWait{Phase: "等待云端", Delay: 12 * time.Second}
	}
	return &engine.Source{URL: b.url, Size: 4}, nil
}

func TestBatchWaitFreesSlotAndKeepsSelection(t *testing.T) {
	srv := httptest.NewServer(&fileServer{data: []byte("test")})
	defer srv.Close()
	m := newManager(t, t.TempDir(), t.TempDir(), newRecorder(), func(s *config.Settings) { s.MaxConcurrent = 1; s.MaxAutoRetries = 0 })
	defer m.Close()
	b := &batchResolver{url: srv.URL}
	m.Register("delayed", b)
	retry := make(chan func(), 4)
	m.afterFunc = func(d time.Duration, fire func()) *time.Timer {
		if d != 12*time.Second {
			t.Errorf("轮询间隔 %v", d)
		}
		timer := time.AfterFunc(time.Hour, fire)
		timer.Stop()
		retry <- fire
		return timer
	}
	batch, _, _, err := m.Submit(t.Context(), "batch", "", func() []AddRequest {
		return []AddRequest{
			{Provider: "delayed", Source: json.RawMessage("{}"), Name: "a.bin", Size: 4},
			{Provider: "delayed", Source: json.RawMessage("{}"), Name: "b.bin", Size: 4},
		}
	})
	if err != nil || len(batch) != 2 {
		t.Fatal(err)
	}
	other := addURL(t, m, srv.URL+"/other")
	waitFor(t, "云端等待期间其他任务可完成", func() bool { return status(m, other.ID) == StatusCompleted })
	v, _ := m.Get(batch[0].ID)
	if b.calls.Load() != 1 || v.Status != StatusRunning || v.Phase != "等待云端" || v.RetryAt == 0 || v.Error != "" || len(retry) != 1 {
		t.Fatalf("同批只应查询一次并显示等待状态 calls=%d status=%s phase=%s", b.calls.Load(), v.Status, v.Phase)
	}
	if err = m.Pause(batch[1].ID); err != nil {
		t.Fatal(err)
	}
	b.ready.Store(true)
	(<-retry)()
	waitFor(t, "云端就绪后下载", func() bool { return status(m, batch[0].ID) == StatusCompleted })
	if status(m, batch[1].ID) != StatusPaused {
		t.Fatal("自动恢复了手动暂停的文件")
	}
	if err = m.Resume(batch[1].ID); err != nil {
		t.Fatal(err)
	}
	waitFor(t, "用户可以继续该批里的另一项", func() bool { return status(m, batch[1].ID) == StatusCompleted })
}
