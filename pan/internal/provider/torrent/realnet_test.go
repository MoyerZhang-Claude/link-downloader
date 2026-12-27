//go:build realnet

// 真实网络上量一下「多快能下」（不在平常的 go test 里跑）：
//
//	VD_HASHES="<40 位特征码> …" go test -tags "nowebtorrent purego_utp realnet" -run TestRealSpeed -v -timeout 60m ./internal/provider/torrent/
//
// 每个种子：只给特征码，量多久拿到种子信息、多久收到第一份数据、前 30 秒收了多少。VD_BTDIR = 数据目录（想测「第二次打开」时用同一个）。
package torrent

import (
	"context"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/anacrolix/torrent"

	"pandl/internal/engine"
	"pandl/internal/share"
)

// 只测从磁链取文件列表。使用独立空目录，不记录链接、文件名或节点地址，不启动下载。
// VD_METADATA_HASH=<40 位特征码> go test -tags nowebtorrent,purego_utp,realnet -run TestRealMetadata -count=1 -v ./internal/provider/torrent
func TestRealMetadata(t *testing.T) {
	h := strings.TrimSpace(os.Getenv("VD_METADATA_HASH"))
	if h == "" {
		t.Skip("未指定要测试的磁链")
	}
	if len(h) != 40 || strings.Trim(h, "0123456789abcdefABCDEF") != "" {
		t.Fatal("只接受 40 位特征码")
	}
	client, err := engine.NewHTTPClient("")
	if err != nil {
		t.Fatal(err)
	}
	defer client.CloseIdleConnections()
	m := New(t.TempDir(), client)
	defer m.Close()
	var active *torrent.Torrent
	m.testAdded = func(tt *torrent.Torrent) { active = tt }
	start := time.Now()
	s, err := NewProvider(m).Open(t.Context(), share.Link{Provider: ProviderID, URL: "magnet:?xt=urn:btih:" + h,
		Extra: map[string]string{"kind": "magnet"}}, "")
	if err != nil {
		t.Fatalf("取种子信息 %.2fs 失败：%v", time.Since(start).Seconds(), err)
	}
	if active != nil {
		st := active.Stats()
		if st.BytesReadUsefulData.Int64() != 0 {
			t.Fatal("只解析时不应下载文件内容")
		}
	}
	parsed := s.(*session)
	t.Logf("获取元数据 %.2fs，%d 个文件", time.Since(start).Seconds(), len(parsed.files))
}

func TestRealSpeed(t *testing.T) {
	dir := os.Getenv("VD_BTDIR")
	if dir == "" {
		dir = t.TempDir()
	}
	m := New(dir, nil)
	defer m.Close()
	stop := make(chan struct{})
	defer close(stop)
	go func() { // 每 15 秒看一眼 DHT 连得怎么样
		for {
			select {
			case <-stop:
				return
			case <-time.After(15 * time.Second):
			}
			m.mu.Lock()
			cl := m.client
			m.mu.Unlock()
			if cl == nil {
				continue
			}
			for _, d := range cl.DhtServers() {
				if w, ok := d.(torrent.AnacrolixDhtServerWrapper); ok {
					st := w.Server.Stats()
					t.Logf("    DHT %v：能回应的 %d，认识的 %d，问过 %d 次", w.Addr(), st.GoodNodes, st.Nodes, st.OutboundQueriesAttempted)
				}
			}
		}
	}()
	for _, h := range strings.Fields(os.Getenv("VD_HASHES")) {
		_ = os.Remove(filepath.Join(dir, "torrent", strings.ToLower(h)+".torrent")) // 每次都重新找
		t0 := time.Now()
		s, err := NewProvider(m).Open(context.Background(), share.Link{Provider: ProviderID, URL: "magnet:?xt=urn:btih:" + h,
			Extra: map[string]string{"kind": "magnet"}}, "")
		if err != nil {
			t.Logf("%s：%.1f 秒后 %v", h[:8], time.Since(t0).Seconds(), err)
			continue
		}
		info := time.Since(t0)
		ss := s.(*session)
		var all []share.Entry
		for i, f := range ss.files {
			all = append(all, share.Entry{ID: fileID(i), Name: f.DisplayPath(ss.info)})
		}
		_, size, raw, err := ss.Bundle(all)
		if err != nil {
			t.Fatal(err)
		}
		src, err := NewResolver(m).Resolve(context.Background(), raw, false)
		if err != nil {
			t.Fatal(err)
		}
		ctx, cancel := context.WithTimeout(context.Background(), 90*time.Second)
		ctx = engine.WithPhaseReporter(ctx, func(p string) {
			if p != "" {
				t.Logf("  %5.1f 秒 %s", time.Since(t0).Seconds(), p)
			}
		})
		t1 := time.Now()
		var first time.Duration
		var got int64
		peers := 0
		err = src.Fetch(ctx, filepath.Join(t.TempDir(), "x.pandl"), func(p engine.FetchProgress) {
			if p.Received > 0 && first == 0 {
				first = time.Since(t1)
			}
			got, peers = p.Received, max(peers, p.Peers)
			if first > 0 && time.Since(t1) > first+30*time.Second {
				cancel()
			}
		})
		cancel()
		t.Logf("%s：%s（%d MB）种子信息 %.1f 秒，再过 %.1f 秒收到数据，之后 30 秒收了 %.1f MB，最多 %d 个用户 %v", h[:8], s.Title(),
			size>>20, info.Seconds(), first.Seconds(), float64(got)/(1<<20), peers, err)
	}
}
