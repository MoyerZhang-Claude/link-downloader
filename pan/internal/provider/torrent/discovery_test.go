package torrent

import (
	"context"
	"errors"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync/atomic"
	"testing"
	"testing/synctest"
	"time"

	"github.com/anacrolix/dht/v2"
	"github.com/anacrolix/dht/v2/krpc"
	"github.com/anacrolix/torrent"
	"github.com/anacrolix/torrent/bencode"
	"github.com/anacrolix/torrent/metainfo"
	"github.com/anacrolix/torrent/storage"
	"golang.org/x/time/rate"

	"pandl/internal/engine"
	"pandl/internal/queue"
	"pandl/internal/share"
)

// 同一节点两种传输都能用时优先 TCP。没有 TCP 监听的节点也必须能通过 uTP 拿到列表。
func TestPeerConnectionPaths(t *testing.T) {
	for _, tc := range []struct {
		name    string
		udpOnly bool
		want    string
	}{
		{"both", false, "tcp"},
		{"udp", true, "udp"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			dir := t.TempDir()
			data := random(64 << 10)
			mi := cacheSample(t, "v1", data)
			if err := os.WriteFile(filepath.Join(dir, "sample.bin"), data, 0600); err != nil {
				t.Fatal(err)
			}
			source := testManager(t, nil)
			config := source.testConfig
			source.testConfig = func(c *torrent.ClientConfig) {
				config(c)
				c.DisableTCP = tc.udpOnly
				c.Seed = true
				c.DefaultStorage = storage.NewFileOpts(storage.NewFileClientOpts{ClientBaseDir: dir, DisableMmap: true})
			}
			peer, err := source.getClient()
			if err != nil {
				t.Fatal(err)
			}
			tt, err := peer.AddTorrent(mi)
			if err != nil {
				t.Fatal(err)
			}
			if err := tt.VerifyData(); err != nil || tt.Stats().PiecesComplete != 1 {
				t.Fatalf("本机做种失败：%v", err)
			}
			m := testManager(t, peer)
			network := make(chan string, 1)
			configure := m.testConfig
			m.testConfig = func(c *torrent.ClientConfig) {
				configure(c)
				c.Callbacks.PeerConnAdded = []func(*torrent.PeerConn){func(pc *torrent.PeerConn) {
					select {
					case network <- pc.Network:
					default:
					}
				}}
			}
			ctx, cancel := context.WithTimeout(context.Background(), 4*time.Second)
			defer cancel()
			if _, err := m.magnetInfo(ctx, "magnet:?xt=urn:btih:"+mi.HashInfoBytes().HexString()); err != nil {
				t.Fatal(err)
			}
			select {
			case got := <-network:
				if !strings.HasPrefix(got, tc.want) {
					t.Errorf("使用了 %s，期望 %s", got, tc.want)
				}
			default:
				t.Fatal("没有建立本机连接")
			}
		})
	}
}

type delayedPeers struct {
	hash               metainfo.Hash
	port               int
	queries, announces atomic.Int32
}

func (p *delayedPeers) AddPeer(metainfo.Hash, krpc.NodeAddr) { p.announces.Add(1) }

func (p *delayedPeers) GetPeers(h metainfo.Hash) []krpc.NodeAddr {
	if h != p.hash || p.queries.Add(1) == 1 {
		return nil
	}
	return []krpc.NodeAddr{{IP: net.IPv4(127, 0, 0, 1).To4(), Port: p.port}}
}

// 两个本机 DHT 节点。首次查询没有结果，之后才有做种端。关闭库的自动公告，只观察补查。
func installLateDHT(t *testing.T, m *Manager, store *delayedPeers) {
	t.Helper()
	local := func(cfg dht.ServerConfig) *dht.Server {
		conn, err := net.ListenPacket("udp4", "127.0.0.1:0")
		if err != nil {
			t.Fatal(err)
		}
		cfg.Conn = conn
		d, err := dht.NewServer(&cfg)
		if err != nil {
			conn.Close()
			t.Fatal(err)
		}
		t.Cleanup(d.Close)
		return d
	}
	router := local(dht.ServerConfig{PeerStore: store})
	source := local(dht.ServerConfig{StartingNodes: func() ([]dht.Addr, error) {
		return []dht.Addr{dht.NewAddr(router.Addr())}, nil
	}})
	m.dhtRetryDelays = [3]time.Duration{50 * time.Millisecond, 100 * time.Millisecond, 150 * time.Millisecond}
	config := m.testConfig
	m.testConfig = func(cfg *torrent.ClientConfig) {
		config(cfg)
		cfg.PeriodicallyAnnounceTorrentsToDht = false
	}
	cl, err := m.getClient()
	if err != nil {
		t.Fatal(err)
	}
	cl.AddDhtServer(torrent.AnacrolixDhtServerWrapper{Server: source})
}

func TestMagnetDHTRecoversLate(t *testing.T) {
	mi, seeder := seed(t, t.TempDir(), "test.bin", map[string][]byte{"": random(128 << 10)}, 0)
	store := &delayedPeers{hash: mi.HashInfoBytes(), port: seeder.LocalPort()}
	m := testManager(t, nil)
	m.testAdded = nil
	installLateDHT(t, m, store)
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()
	got, err := m.magnetInfo(ctx, "magnet:?xt=urn:btih:"+store.hash.HexString())
	if err != nil || got.HashInfoBytes() != store.hash || store.queries.Load() < 2 || store.announces.Load() != 0 {
		t.Fatalf("查询 %d 次、发布 %d 次：%v", store.queries.Load(), store.announces.Load(), err)
	}
}

// Tracker 能应答但没返回可连接地址，不代表已经拿到元数据。
func TestMagnetDHTRecoversWithEmptyTracker(t *testing.T) {
	var hits atomic.Int32
	tracker := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		hits.Add(1)
		_, _ = io.WriteString(w, "d8:intervali1800e5:peers0:e")
	}))
	defer tracker.Close()
	mi, seeder := seed(t, t.TempDir(), "test.bin", map[string][]byte{"": random(128 << 10)}, 0)
	store := &delayedPeers{hash: mi.HashInfoBytes(), port: seeder.LocalPort()}
	m := testManager(t, nil)
	m.testAdded = nil
	configure := m.testConfig
	m.testConfig = func(cfg *torrent.ClientConfig) {
		configure(cfg)
		cfg.DisableTrackers = false
		cfg.HTTPProxy = nil
	}
	installLateDHT(t, m, store)
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()
	uri := "magnet:?xt=urn:btih:" + store.hash.HexString() + "&tr=" + url.QueryEscape(tracker.URL+"/announce")
	got, err := m.magnetInfo(ctx, uri)
	if err != nil || got.HashInfoBytes() != store.hash || hits.Load() == 0 || store.queries.Load() < 2 || store.announces.Load() != 0 {
		t.Fatalf("Tracker %d 次，DHT 查询 %d 次、发布 %d 次：%v", hits.Load(), store.queries.Load(), store.announces.Load(), err)
	}
}

// 稳定连接的节点只有元数据，没法提供任何文件块。后续补查才能找到真正的做种端。
func TestFetchDHTRecoversWithIdlePeer(t *testing.T) {
	data := random(256<<10 + 1)
	mi, seeder := seed(t, t.TempDir(), "test.bin", map[string][]byte{"": data}, 0)
	idle, err := testManager(t, nil).getClient()
	if err != nil {
		t.Fatal(err)
	}
	empty, err := idle.AddTorrent(mi)
	if err != nil {
		t.Fatal(err)
	}
	empty.DownloadAll()
	m := testManager(t, idle)
	store := &delayedPeers{hash: mi.HashInfoBytes(), port: seeder.LocalPort()}
	installLateDHT(t, m, store)
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()
	connected := false
	m.testAdded = func(tt *torrent.Torrent) {
		tt.DownloadAll()
		tt.AddClientPeer(idle)
		for i := 0; i < 100 && tt.Stats().ActivePeers == 0; i++ {
			time.Sleep(5 * time.Millisecond)
		}
		connected = tt.Stats().ActivePeers > 0
	}
	info, err := mi.UnmarshalInfo()
	if err != nil {
		t.Fatal(err)
	}
	out := filepath.Join(t.TempDir(), "test.bin")
	var last engine.FetchProgress
	err = m.fetch(ctx, mi, &info, []int{0}, info.Length, out, func(p engine.FetchProgress) { last = p })
	if err != nil || !connected || store.queries.Load() < 2 || store.announces.Load() != 0 || last.Done != int64(len(data)) {
		t.Fatalf("已连接 %t，DHT 查询 %d 次、发布 %d 次，进度 %+v：%v", connected, store.queries.Load(), store.announces.Load(), last, err)
	}
	checkSeedFile(t, out, data)
}

// 内存里的三个引导节点立即回答 get_peers。没有真实 UDP 和调度计时误差，
// synctest.Wait 可以等到所有回复一起堵在 DHT 库的 Peers 通道上。
type dhtReply struct {
	addr net.Addr
	data []byte
}

type dhtReplyConn struct {
	net.PacketConn
	replies chan dhtReply
}

func (c dhtReplyConn) LocalAddr() net.Addr {
	return &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1), Port: 6789}
}

func (c dhtReplyConn) WriteTo(p []byte, addr net.Addr) (int, error) {
	var msg krpc.Msg
	if err := bencode.Unmarshal(p, &msg); err != nil {
		return 0, err
	}
	id := krpc.ID{byte(addr.(*net.UDPAddr).Port)}
	out, err := bencode.Marshal(krpc.Msg{T: msg.T, Y: krpc.YResponse, R: &krpc.Return{ID: id}})
	if err != nil {
		return 0, err
	}
	c.replies <- dhtReply{addr, out}
	return len(p), nil
}

func (c dhtReplyConn) ReadFrom(p []byte) (int, net.Addr, error) {
	r, ok := <-c.replies
	if !ok {
		return 0, nil, io.EOF
	}
	return copy(p, r.data), r.addr, nil
}

func (c dhtReplyConn) Close() error {
	close(c.replies)
	return nil
}

func TestDHTCancelWithRepliesPending(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		var nodes []dht.Addr
		for port := 6881; port <= 6883; port++ {
			nodes = append(nodes, dht.NewAddr(&net.UDPAddr{IP: net.IPv4(127, 0, 0, 1), Port: port}))
		}
		server, err := dht.NewServer(&dht.ServerConfig{
			Conn:          dhtReplyConn{replies: make(chan dhtReply, len(nodes))},
			StartingNodes: func() ([]dht.Addr, error) { return nodes, nil },
			SendLimiter:   rate.NewLimiter(rate.Inf, 1),
		})
		if err != nil {
			t.Fatal(err)
		}
		defer server.Close()
		search, err := server.AnnounceTraversal(metainfo.Hash{1})
		if err != nil {
			t.Fatal(err)
		}
		synctest.Wait()
		if stats := server.Stats(); stats.OutboundQueriesAttempted != int64(len(nodes)) || stats.OutstandingTransactions != 0 {
			t.Fatalf("没有收齐模拟回复：%+v", stats)
		}
		stopPeerLookup(search)
		synctest.Wait()
		select {
		case <-search.Finished():
		default:
			t.Error("取消补查后仍有 DHT 查询阻塞在回包通道")
			for range search.Peers {
			}
		}
	})
}

func TestDHTBootstrapSlowDNS(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		begin := time.Now()
		slowDone := make(chan struct{})
		starter := func(port int) dht.Addr {
			return dht.NewAddr(&net.UDPAddr{IP: net.IPv4(127, 0, 0, 1), Port: port})
		}
		got, err := bootstrapNodes(nil, []string{"fast", "slow", "normal"}, func(hosts []string) ([]dht.Addr, error) {
			switch hosts[0] {
			case "slow":
				time.Sleep(11 * time.Second)
				close(slowDone)
				return nil, errors.New("模拟超时")
			case "normal":
				time.Sleep(200 * time.Millisecond)
				return []dht.Addr{starter(6881), starter(6882)}, nil
			default:
				return []dht.Addr{starter(6881), starter(6883)}, nil
			}
		})
		if err != nil || len(got) != 3 || time.Since(begin) > time.Second {
			t.Errorf("已拿到 3 个不同节点时不该等待慢域名：%d 个地址，%s，%v", len(got), time.Since(begin), err)
		}
		<-slowDone
	})
}

// 拿到元数据后把原连接关掉，点击下载时仍能找到刚才的做种端。
// 下载阶段不再注入节点，且 DHT、Tracker 关闭，因而只能靠本次实际连通的地址。
func TestMagnetReconnectsKnownPeer(t *testing.T) {
	data := random((2 << 20) + 123)
	mi, seeder := seed(t, t.TempDir(), "synthetic.bin", map[string][]byte{"": data}, 0)
	m := testManager(t, seeder)
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	uri := "magnet:?xt=urn:btih:" + mi.HashInfoBytes().HexString()
	s, err := NewProvider(m).Open(ctx, share.Link{Provider: ProviderID, URL: uri, Extra: map[string]string{"kind": "magnet"}}, "")
	if err != nil {
		t.Fatal(err)
	}
	m.testAdded = nil
	q := localQueue(t, t.TempDir(), t.TempDir(), m)
	task := waitSeed(t, q, enqueueSeed(t, q, s.(*session)), queue.StatusCompleted)
	checkSeedFile(t, task.FilePath, data)
}

func TestMagnetUsesParentDeadline(t *testing.T) {
	m := testManager(t, nil)
	m.testAdded = nil
	uri := "magnet:?xt=urn:btih:" + cacheSample(t, "v1", []byte("test")).HashInfoBytes().HexString()
	ctx, cancel := context.WithTimeout(context.Background(), 100*time.Millisecond)
	defer cancel()
	if _, err := m.magnetInfo(ctx, uri); !errors.Is(err, context.DeadlineExceeded) {
		t.Fatalf("调用方先超时时不能误报等待三分钟：%v", err)
	}
}

// 两次解析共用同一个种子。先返回的一方可能在另一方读取元数据以前就已关闭连接。
func TestMagnetClosedWhileWaiting(t *testing.T) {
	m := testManager(t, nil)
	mi := cacheSample(t, "v1", []byte("test"))
	uri := "magnet:?xt=urn:btih:" + mi.HashInfoBytes().HexString()
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	m.testAdded = (*torrent.Torrent).Drop
	if _, err := m.magnetInfo(ctx, uri); err == nil || ctx.Err() != nil {
		t.Fatalf("没有拿到元数据就关掉时应立即退出：%v", err)
	}
	m.testAdded = func(tt *torrent.Torrent) {
		if err := tt.SetInfoBytes(mi.InfoBytes); err != nil {
			t.Fatal(err)
		}
		tt.Drop()
	}
	got, err := m.magnetInfo(ctx, uri)
	if err != nil || got.HashInfoBytes() != mi.HashInfoBytes() {
		t.Fatalf("已经收到元数据的并发请求不应因连接关闭而失败：%v", err)
	}
}

// 模拟清单刷新还没有返回，解析已完成、已取消，或开始下载后又取消。
// 等待表里只能留下仍在使用的任务，即使旧请求晚一步才来登记。
func TestTrackerRefreshReleasesDroppedTorrents(t *testing.T) {
	m := testManager(t, nil)
	cl, err := m.getClient()
	if err != nil {
		t.Fatal(err)
	}
	m.noTrackers = false
	refresh := &trackerRefresh{waiting: make(map[*torrent.Torrent]bool)}
	m.refresh = refresh
	defer func() { m.refresh = nil }()
	active, err := cl.AddTorrent(cacheSample(t, "v1", []byte("keep")))
	if err != nil {
		t.Fatal(err)
	}
	m.addTrackers(active)
	for _, step := range []string{"解析完成", "取消解析", "取消下载"} {
		t.Run(step, func(t *testing.T) {
			mi := cacheSample(t, "v1", []byte(step))
			ctx, cancel := context.WithCancel(context.Background())
			defer cancel()
			var dropped *torrent.Torrent
			m.testAdded = func(tt *torrent.Torrent) {
				dropped = tt
				if step == "解析完成" {
					if err := tt.SetInfoBytes(mi.InfoBytes); err != nil {
						t.Fatal(err)
					}
				} else {
					cancel()
				}
			}
			var err error
			if step == "取消下载" {
				info, e := mi.UnmarshalInfo()
				if e != nil {
					t.Fatal(e)
				}
				err = m.fetch(ctx, mi, &info, []int{0}, info.Length, filepath.Join(t.TempDir(), "file"), func(engine.FetchProgress) {})
			} else {
				_, err = m.magnetInfo(ctx, "magnet:?xt=urn:btih:"+mi.HashInfoBytes().HexString())
			}
			if step == "解析完成" && err != nil || step != "解析完成" && !errors.Is(err, context.Canceled) {
				t.Fatalf("任务结果不符：%v", err)
			}
			if refresh.waiting[dropped] {
				t.Error("已停止的任务仍被等待表持有")
			}
			m.addTrackers(dropped)
			if len(refresh.waiting) != 1 || !refresh.waiting[active] {
				t.Errorf("应只保留活跃的任务，当前在等的有 %d 个", len(refresh.waiting))
			}
		})
	}
}

// 快清单已经回来了，慢清单仍在等。两个并发磁链都应立即得到新地址，只取一次清单。
func TestSharedTrackerRefresh(t *testing.T) {
	const fresh = "https://fresh.example.invalid/announce"
	var hits atomic.Int32
	started, slow := make(chan struct{}), make(chan struct{})
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if hits.Add(1) == 2 {
			close(started)
		}
		if r.URL.Path == "/slow" {
			select {
			case <-r.Context().Done():
				return
			case <-slow:
			}
		}
		_, _ = io.WriteString(w, fresh+"\n")
	}))
	defer srv.Close()
	defer close(slow)
	old := trackerLists
	trackerLists = [][]string{{srv.URL + "/fast", srv.URL + "/slow"}}
	defer func() { trackerLists = old }()
	m := testManager(t, nil)
	defer m.Close() // 先等清单请求退出，再还原全局地址。
	m.noTrackers = false
	m.http = srv.Client()
	cl, err := m.getClient()
	if err != nil {
		t.Fatal(err)
	}
	var ts []*torrent.Torrent
	for _, label := range []string{"first", "second"} {
		tt, err := cl.AddTorrent(cacheSample(t, "v1", []byte(label)))
		if err != nil {
			t.Fatal(err)
		}
		ts = append(ts, tt)
		m.addTrackers(tt)
	}
	select {
	case <-started:
	case <-time.After(3 * time.Second):
		t.Fatal("没有同时请求两份清单")
	}
	deadline := time.Now().Add(2 * time.Second)
	for _, tt := range ts {
		for {
			mi := tt.Metainfo()
			if slices.Contains(mi.AnnounceList.DistinctValues(), fresh) {
				break
			}
			if time.Now().After(deadline) {
				t.Errorf("没有及时补入先返回的 Tracker")
				break
			}
			time.Sleep(10 * time.Millisecond)
		}
	}
	if n := hits.Load(); n != 2 {
		t.Errorf("重复请求清单，收到 %d 次", n)
	}
}

// 只有公开 Tracker 清单跟随应用的 Tracker 代理，原始的种子网址仍使用既有 HTTP 客户端。
func TestTrackerListUsesTrackerProxy(t *testing.T) {
	var listHits, proxyHits atomic.Int32
	list := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		listHits.Add(1)
		_, _ = io.WriteString(w, "udp://wrong.example.invalid:1/announce\n")
	}))
	defer list.Close()
	proxy := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.String() != list.URL+"/list" {
			t.Errorf("代理请求地址不对：%s", r.URL.String())
		}
		proxyHits.Add(1)
		_, _ = io.WriteString(w, "udp://right.example.invalid:1/announce\n")
	}))
	defer proxy.Close()
	if err := engine.SetAbroadProxy(proxy.URL); err != nil {
		t.Fatal(err)
	}
	defer engine.SetAbroadProxy("")
	client, err := engine.NewHTTPClient("")
	if err != nil {
		t.Fatal(err)
	}
	defer client.CloseIdleConnections()
	m := New(t.TempDir(), client)
	defer m.Close()
	got, err := m.fetchTrackerList(context.Background(), list.URL+"/list")
	if err != nil || !slices.Equal(got, []string{"udp://right.example.invalid:1/announce"}) {
		t.Fatalf("公开清单未走设定代理：%v %v", got, err)
	}
	resp, err := client.Get(list.URL + "/original")
	if err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	if listHits.Load() != 1 || proxyHits.Load() != 1 {
		t.Fatalf("改变了既有客户端的代理设置：直连 %d，代理 %d", listHits.Load(), proxyHits.Load())
	}
}
