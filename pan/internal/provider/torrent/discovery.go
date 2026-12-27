package torrent

import (
	"context"
	"net"
	"slices"
	"time"

	"github.com/anacrolix/dht/v2"
	"github.com/anacrolix/torrent"
	"github.com/anacrolix/torrent/metainfo"
)

// 同时支持 TCP 和 uTP 的节点往往先回 UDP 小包，但并不代表持续传输也更快。
// 给 TCP 很短的先手机会，不能直连时仍允许 uTP 穿透 NAT。只影响主动连接，不延后 DHT。
type fallbackUTP struct{ torrent.Dialer }

func (d fallbackUTP) Dial(ctx context.Context, addr string) (net.Conn, error) {
	select {
	case <-ctx.Done():
		return nil, ctx.Err()
	case <-time.After(40 * time.Millisecond):
		return d.Dialer.Dial(ctx, addr)
	}
}

// 客户端默认隔 15 分钟才再查一次。冷启动第一轮可能还没有 DHT 节点，
// 因此在解析时限内最多补查三次，只取节点，不重复向网络发布自己。
func (m *Manager) retryDHT(ctx context.Context, cl *torrent.Client, t *torrent.Torrent, hash metainfo.Hash, metadata bool) {
	for _, server := range cl.DhtServers() {
		s, ok := server.(torrent.AnacrolixDhtServerWrapper)
		if !ok {
			continue
		}
		go func() {
			var received int64
			for _, delay := range m.dhtRetryDelays {
				select {
				case <-ctx.Done():
					return
				case <-t.Closed():
					return
				case <-time.After(delay):
				}
				if info := t.Info(); info != nil && (metadata || isPrivate(info)) {
					return
				}
				// Tracker、有连接、待拨号的地址都不能说明节点有需要的块。
				// 这一轮确实收到了数据就跳过；之后再次停住仍有补查机会。
				stats := t.Stats()
				if n := stats.BytesReadUsefulData.Int64(); n > received {
					received = n
					continue
				}
				lookupPeers(ctx, s.Server, t, hash, metadata)
			}
		}()
	}
}

func lookupPeers(ctx context.Context, server *dht.Server, t *torrent.Torrent, hash metainfo.Hash, metadata bool) {
	search, err := server.AnnounceTraversal(hash)
	if err != nil {
		return
	}
	defer stopPeerLookup(search)
	var ready <-chan struct{}
	if metadata {
		ready = t.GotInfo()
	}
	for {
		select {
		case <-ctx.Done():
			return
		case <-t.Closed():
			return
		case <-ready:
			return
		case found, ok := <-search.Peers:
			if !ok || metadata && t.Info() != nil {
				return
			}
			var peers []torrent.PeerInfo
			for _, peer := range found.Peers {
				if peer.Port > 0 && peer.IP.To16() != nil {
					peers = append(peers, torrent.PeerInfo{Addr: peer.UDP(), Source: torrent.PeerSourceDhtGetPeers})
				}
			}
			if len(peers) > 0 {
				t.AddPeers(peers)
			}
		}
	}
}

func stopPeerLookup(search *dht.Announce) {
	search.Close()
	// Close 只通知停止。已经收到回复的查询仍在向无缓冲的 Peers 发送，
	// 全部发送方退出后库才会关闭通道。取消后只排空，不再把节点交给任务。
	for range search.Peers {
	}
}

// 解析阶段不下载文件，用户选好以后需要换用真正的存储再建一次任务。
// 只短暂记住这次主动连通的地址，避免从头等 DHT 或 Tracker 再给一遍。
type recentPeers struct {
	hash  metainfo.Hash
	until time.Time
	peers []torrent.PeerInfo
}

func (m *Manager) rememberPeers(t *torrent.Torrent) {
	if info := t.Info(); info == nil || isPrivate(info) {
		return
	}
	recent := recentPeers{hash: t.InfoHash(), until: time.Now().Add(10 * time.Minute)}
	for _, pc := range t.PeerConns() {
		// 对方主动接入的源端口不一定在监听，不能拿来回拨。也不沿用信任或身份信息。
		if pc.Discovery == torrent.PeerSourceIncoming {
			continue
		}
		recent.peers = append(recent.peers, torrent.PeerInfo{Addr: pc.RemoteAddr, Source: torrent.PeerSourceDirect})
		if len(recent.peers) == 24 {
			break
		}
	}
	if len(recent.peers) == 0 {
		return
	}
	m.mu.Lock()
	defer m.mu.Unlock()
	if !m.closed {
		m.recent = slices.DeleteFunc(m.recent, func(old recentPeers) bool {
			return old.hash == recent.hash || time.Now().After(old.until)
		})
		if len(m.recent) == 64 {
			m.recent = slices.Delete(m.recent, 0, 1)
		}
		m.recent = append(m.recent, recent)
	}
}

func (m *Manager) reconnect(ih metainfo.Hash, t *torrent.Torrent) {
	m.mu.Lock()
	var peers []torrent.PeerInfo
	for _, known := range m.recent {
		if known.hash == ih && time.Now().Before(known.until) {
			peers = known.peers
			break
		}
	}
	m.mu.Unlock()
	if len(peers) != 0 {
		t.AddPeers(peers)
	}
}
