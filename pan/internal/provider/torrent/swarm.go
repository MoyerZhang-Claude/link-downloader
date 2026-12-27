package torrent

import (
	"bufio"
	"context"
	"fmt"
	"io"
	"log"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"time"

	"github.com/RoaringBitmap/roaring/v2"
	"github.com/anacrolix/dht/v2"
	"github.com/anacrolix/dht/v2/krpc"
	"github.com/anacrolix/torrent"
	"github.com/anacrolix/torrent/metainfo"

	"pandl/internal/engine"
	"pandl/internal/fsutil"
)

// 这个文件管「更快找到分享的人」：公开 Tracker 列表、DHT 节点缓存、固定端口；以及下不动时说清楚原因。

// ---------------------------------------------------------------- 公开 Tracker

// trackerLists 是网上有人维护的公开 Tracker 列表（一组取不到才取下一组）。能用的 Tracker 一直在变，写死的过几个月
// 就失效一半，所以用到 BT 时取一次，存一天；都取不到就用内置的 extraTrackers。
//
// HTTP 的一定要有：代理 / VPN 大多不转发 UDP，这时 DHT 和 UDP Tracker 全都不通，只有 HTTP 的 Tracker 能找到人
// （实测这种网络下 56 个 UDP Tracker 只有 1 个通，34 个 HTTP 的通了 31 个）。
var trackerLists = [][]string{
	{
		"https://cdn.jsdelivr.net/gh/ngosang/trackerslist@master/trackers_all_http.txt",
		"https://cdn.jsdelivr.net/gh/ngosang/trackerslist@master/trackers_all_https.txt",
		"https://cdn.jsdelivr.net/gh/ngosang/trackerslist@master/trackers_best.txt",
	},
	{"https://cf.trackerslist.com/http.txt", "https://cf.trackerslist.com/best.txt"},
}

const (
	maxTrackers    = 60
	trackersMaxAge = 24 * time.Hour
)

func (m *Manager) trackerPath() string { return filepath.Join(m.dir, "trackers.txt") }

// parseTrackers 从列表里取出 Tracker 网址（一行一个，中间有空行），去重。ws:// 的用不了（没编译 WebRTC）。
func parseTrackers(r io.Reader) []string {
	var out []string
	seen := map[string]bool{}
	sc := bufio.NewScanner(r)
	for sc.Scan() {
		s := strings.TrimSpace(sc.Text())
		u, err := url.Parse(s)
		if err != nil || u.Host == "" || seen[s] {
			continue
		}
		switch u.Scheme {
		case "udp", "http", "https":
			seen[s] = true
			out = append(out, s)
		}
	}
	return out
}

// mergeTrackers 按顺序合并、去重，最多留 maxTrackers 个。
func mergeTrackers(lists ...[]string) []string {
	var out []string
	seen := map[string]bool{}
	for _, l := range lists {
		for _, s := range l {
			if !seen[s] && len(out) < maxTrackers {
				seen[s] = true
				out = append(out, s)
			}
		}
	}
	return out
}

// trackers 返回手里有的公开 Tracker：内置的加上次取到的；stale = 该重新取了。
func (m *Manager) trackers() (list []string, stale bool) {
	f, err := os.Open(m.trackerPath())
	if err != nil {
		return extraTrackers, true
	}
	defer f.Close()
	st, err := f.Stat()
	return mergeTrackers(parseTrackers(f), extraTrackers), err != nil || time.Since(st.ModTime()) > trackersMaxAge
}

// fetchTrackers 去网上取新的列表并存下来；取不到返回 nil。
func (m *Manager) fetchTrackers(ctx context.Context) []string {
	return m.updateTrackers(ctx, nil)
}

func (m *Manager) updateTrackers(ctx context.Context, publish func([]string)) []string {
	var got []string
	for _, group := range trackerLists {
		if got = m.fetchGroup(ctx, group, publish); len(got) > 0 || ctx.Err() != nil {
			break
		}
	}
	if len(got) == 0 || ctx.Err() != nil {
		return nil
	}
	if err := fsutil.WriteFileAtomic(m.trackerPath(), []byte(strings.Join(got, "\n")+"\n")); err != nil {
		log.Printf("保存 Tracker 列表失败：%v", err)
	}
	return got
}

// 单份一到就可使用，不让某个慢域名拖住其他列表。最终缓存仍按原顺序合并。
func (m *Manager) fetchGroup(ctx context.Context, urls []string, publish func([]string)) []string {
	ctx, cancel := context.WithTimeout(ctx, 20*time.Second)
	defer cancel()
	lists := make([][]string, len(urls))
	ready := make(chan int, len(urls))
	for i, u := range urls {
		go func() {
			list, err := m.fetchTrackerList(ctx, u)
			if err != nil && ctx.Err() == nil {
				log.Printf("取公开 Tracker 列表失败：%v", err)
			}
			lists[i] = list
			ready <- i
		}()
	}
	for range urls {
		i := <-ready
		if publish != nil && len(lists[i]) > 0 {
			publish(lists[i])
		}
	}
	return mergeTrackers(lists...)
}

func (m *Manager) fetchTrackerList(ctx context.Context, u string) ([]string, error) {
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, u, nil)
	if err != nil {
		return nil, err
	}
	// Tracker 报到走设置里的代理，取公开名单也走同一条线路。不能修改网盘共用的客户端。
	client := m.http
	if proxy, err := engine.AbroadProxy(req); err != nil {
		return nil, err
	} else if proxy != nil {
		tr := client.Transport
		if tr == nil {
			tr = http.DefaultTransport
		}
		if base, ok := tr.(*http.Transport); ok {
			transport := base.Clone()
			transport.Proxy = http.ProxyURL(proxy)
			defer transport.CloseIdleConnections()
			copy := *client
			copy.Transport = transport
			client = &copy
		}
	}
	resp, err := client.Do(req)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return nil, fmt.Errorf("%s：HTTP %d", u, resp.StatusCode)
	}
	return parseTrackers(io.LimitReader(resp.Body, 1<<20)), nil
}

// 刷新由整个客户端共享。首次批量粘贴磁链时，每个任务都能用上新拿到的地址。
type trackerRefresh struct {
	waiting map[*torrent.Torrent]bool
	fresh   []string
	done    chan struct{}
}

// 调用时持有 trackerMu。磁力拿到私有标记后，晚到的公开清单不能把已撤下的地址加回来。
func addPublicTrackers(t *torrent.Torrent, list []string) {
	if info := t.Info(); len(list) > 0 && (info == nil || !isPrivate(info)) {
		t.AddTrackers([][]string{list})
	}
}

func (m *Manager) addTrackers(t *torrent.Torrent) {
	if m.noTrackers {
		return
	}
	m.trackerMu.Lock()
	defer m.trackerMu.Unlock()
	// 同一磁链可被并发解析。晚到的请求不能把已经释放的任务重新加进等待表。
	select {
	case <-t.Closed():
		return
	case <-m.trackerCtx.Done():
		return
	default:
	}
	list, stale := m.trackers()
	addPublicTrackers(t, list)
	if !stale || m.trackerCtx.Err() != nil {
		return
	}
	if current := m.refresh; current != nil {
		current.waiting[t] = true
		addPublicTrackers(t, current.fresh)
		return
	}
	refresh := &trackerRefresh{waiting: map[*torrent.Torrent]bool{t: true}, done: make(chan struct{})}
	m.refresh = refresh
	go func() {
		m.updateTrackers(m.trackerCtx, func(list []string) {
			m.trackerMu.Lock()
			defer m.trackerMu.Unlock()
			refresh.fresh = mergeTrackers(refresh.fresh, list)
			for tt := range refresh.waiting {
				addPublicTrackers(tt, refresh.fresh)
			}
		})
		m.trackerMu.Lock()
		m.refresh = nil
		close(refresh.done)
		m.trackerMu.Unlock()
	}()
}

// 复用任务已有的释放流程，不单独启动等候关闭的协程。
// Drop 可能等待存储关闭，先释放种子，再持锁从共享刷新中注销。
func (m *Manager) dropTorrent(t *torrent.Torrent) {
	t.Drop()
	m.trackerMu.Lock()
	if current := m.refresh; current != nil {
		delete(current.waiting, t)
	}
	m.trackerMu.Unlock()
}

// 已确认 private。旧缓存可能混入当年自动补入的公开地址；没有个人密钥时，
// 只能认出内置或本地公开清单中仍有的地址，不能猜别的地址是不是站点自己的。
func (m *Manager) privateTrackers(list metainfo.AnnounceList) (out metainfo.AnnounceList) {
	if keys := keyed(list); keys != nil {
		return keys
	}
	known, _ := m.trackers()
	for _, tier := range list {
		var keep []string
		for _, u := range tier {
			if u != "" && !slices.Contains(known, u) && !slices.Contains(extraTrackers, u) {
				keep = append(keep, u)
			}
		}
		if len(keep) > 0 {
			out = append(out, keep)
		}
	}
	return out
}

// keyRe：Tracker 网址里一长串的个人密钥（…/announce.php?passkey=…、…/密钥/announce）。PT 站靠它认人，公开的 Tracker 没有。
var keyRe = regexp.MustCompile(`^\w+://[^/]+/(?:.*[/=])?([0-9A-Za-z_-]{16,})`)

func hasKey(tracker string) bool {
	m := keyRe.FindStringSubmatch(tracker)
	return m != nil && strings.ContainsAny(m[1], "0123456789")
}

// keyed 只留下带个人密钥的 Tracker；一个都没有时返回 nil。
func keyed(list metainfo.AnnounceList) (out metainfo.AnnounceList) {
	for _, tier := range list {
		if tier = slices.DeleteFunc(slices.Clone(tier), func(u string) bool { return !hasKey(u) }); len(tier) > 0 {
			out = append(out, tier)
		}
	}
	return out
}

// isPrivate：私有种子（PT 站的）只能向它自己的 Tracker 报到。加别的 Tracker 会泄露它，还可能让用户被封号。
func isPrivate(info *metainfo.Info) bool { return info.Private != nil && *info.Private }

// ---------------------------------------------------------------- DHT 节点、端口

func (m *Manager) dhtPath() string { return filepath.Join(m.dir, "dht.dat") }

// 加入 DHT 时先联系上次见过的节点和公开引导节点。个别失效的域名要十几秒才返回。
func (m *Manager) dhtStart() ([]dht.Addr, error) {
	var addrs []dht.Addr
	if ns, err := dht.ReadNodesFromFile(m.dhtPath()); err == nil {
		for i, n := range ns {
			if i == 100 {
				break
			}
			addrs = append(addrs, dht.NewAddr(n.Addr.UDP()))
		}
	}
	return bootstrapNodes(addrs, dht.DefaultGlobalBootstrapHostPorts, dht.ResolveHostPorts)
}

func bootstrapNodes(cached []dht.Addr, hosts []string, resolve func([]string) ([]dht.Addr, error)) ([]dht.Addr, error) {
	var addrs []dht.Addr
	seen := make(map[string]bool)
	appendNew := func(nodes []dht.Addr) {
		for _, a := range nodes {
			if !seen[a.String()] {
				seen[a.String()] = true
				addrs = append(addrs, a)
			}
		}
	}
	appendNew(cached)
	ch := make(chan []dht.Addr, len(hosts))
	for _, h := range hosts {
		go func() {
			a, _ := resolve([]string{h})
			ch <- a
		}()
	}
	// 有足够不同的地址就提早开始。只有一两个时多等一会，避免过早舍弃其余引导节点。
	quick, soon, slow := time.After(350*time.Millisecond), time.After(2*time.Second), time.After(15*time.Second)
	for remaining := len(hosts); remaining > 0; {
		select {
		case a := <-ch:
			appendNew(a)
			remaining--
		case <-quick:
			quick = nil
		case <-soon:
			soon = nil
		case <-slow:
			return addrs, nil
		}
		if quick == nil && len(addrs) >= 3 || soon == nil && len(addrs) > 0 {
			break
		}
	}
	return addrs, nil
}

// dhtNodes 是现在认识的 DHT 节点。
func dhtNodes(cl *torrent.Client) []krpc.NodeInfo {
	var ns []krpc.NodeInfo
	for _, s := range cl.DhtServers() {
		if w, ok := s.(torrent.AnacrolixDhtServerWrapper); ok {
			ns = append(ns, w.Server.Nodes()...)
		}
	}
	return ns
}

// noDHT：启动有一阵子了，能正常回应的 DHT 节点还是没几个（通的时候几秒就有上百个）。多半是代理 / VPN 没有转发 UDP；
// 只认识零星几个的也算：那是直连的国内节点，靠它们找不到人。
func (m *Manager) noDHT(cl *torrent.Client) bool {
	m.mu.Lock()
	since := m.started
	m.mu.Unlock()
	servers := cl.DhtServers()
	if since.IsZero() || time.Since(since) < 30*time.Second || len(servers) == 0 {
		return false
	}
	good := 0
	for _, s := range servers {
		if w, ok := s.(torrent.AnacrolixDhtServerWrapper); ok {
			good += w.Server.Stats().GoodNodes
		}
	}
	return good < 20
}

const noDHTHint = "DHT 可用节点太少，请检查网络，代理 / VPN 可能没有转发 UDP"

// saveNodes 把现在认识的 DHT 节点存下来，下次打开 BT 时不用从头找。
func (m *Manager) saveNodes(cl *torrent.Client) {
	ns := dhtNodes(cl)
	if len(ns) < 8 { // 还没连上：别把上次存的冲掉
		return
	}
	if err := dht.WriteNodesToFile(ns, m.dhtPath()); err != nil {
		log.Printf("保存 DHT 节点失败：%v", err)
	}
}

// keepNodes 客户端开着时每隔一会儿存一次（手机上 App 随时可能被系统关掉，等退出时再存就晚了）。
func (m *Manager) keepNodes(cl *torrent.Client) {
	wait := time.Minute
	for {
		select {
		case <-cl.Closed():
			return
		case <-time.After(wait):
			m.saveNodes(cl)
			wait = 10 * time.Minute
		}
	}
}

func (m *Manager) portPath() string { return filepath.Join(m.dir, "port") }

// lastPort 是上次用的端口。尽量一直用同一个：路由器上的端口映射（UPnP）不会越积越多，别人也能再找到我们。
func (m *Manager) lastPort() int {
	b, err := os.ReadFile(m.portPath())
	if err != nil {
		return 0
	}
	n, err := strconv.Atoi(strings.TrimSpace(string(b)))
	if err != nil || n < 1024 || n > 65535 {
		return 0
	}
	return n
}

func (m *Manager) savePort(n int) {
	if n > 0 && n != m.lastPort() {
		_ = os.WriteFile(m.portPath(), []byte(strconv.Itoa(n)), 0o644)
	}
}

// ---------------------------------------------------------------- 下不动的原因

// swarm 看连着的用户手里有没有我们还缺的数据：missing = 还缺几块，have = 其中他们能给的有几块。
func swarm(t *torrent.Torrent, files []*torrent.File, sel []int) (conns, have, missing int) {
	need := roaring.New()
	for _, i := range sel {
		f := files[i]
		for k, st := range f.State() {
			if !st.Complete {
				need.Add(uint32(f.BeginPieceIndex() + k))
			}
		}
	}
	got := roaring.New()
	pcs := t.PeerConns()
	for _, pc := range pcs {
		p := pc.PeerPieces()
		p.And(need)
		got.Or(p)
	}
	return len(pcs), int(got.GetCardinality()), int(need.GetCardinality())
}

// idleReason 是一阵子没收到数据时显示的话。started = 这次已经收到过数据，noDHT = 连不上 DHT，waited = 没收到数据多久了。
func idleReason(conns, have, missing int, started, noDHT bool, waited time.Duration) string {
	switch {
	case conns == 0 && noDHT && waited > 15*time.Second:
		return "还没找到分享这个资源的用户：" + noDHTHint
	case conns == 0 && started:
		return "暂时没有可连接的用户，继续寻找中"
	case conns == 0 && waited > 90*time.Second:
		return "还没找到在分享这个资源的用户，可能已经没人做种了（还在继续找）"
	case conns == 0:
		return "正在寻找分享这个资源的用户"
	case have == 0 && missing > 0 && started:
		return fmt.Sprintf("连上的 %d 个用户都没有剩下的部分，在等有完整文件的人上线", conns)
	case have == 0 && missing > 0:
		return fmt.Sprintf("连上了 %d 个用户，但他们手里都没有这个文件的数据（做种的人太少）", conns)
	}
	return fmt.Sprintf("已连上 %d 个用户，在排队等他们发送数据", conns)
}
