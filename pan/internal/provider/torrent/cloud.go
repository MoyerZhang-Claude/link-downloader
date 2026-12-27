package torrent

import (
	"errors"
	"net/url"
	"os"
	"strings"

	"github.com/anacrolix/torrent"
	infohash_v2 "github.com/anacrolix/torrent/types/infohash-v2"
	"pandl/internal/share"
)

// CheckCloudMagnet 在切换到云盘前用原始磁链复核编号，不发送 Tracker、附加参数或私有种子。
// 纯 v2 的截短编号不是 BTIH，不能拿到云盘当成 v1 磁链使用。
func (m *Manager) CheckCloudMagnet(link share.Link) error {
	invalid := errors.New("迅雷云盘仅支持含有效 BTIH 的磁力链接，请改用本机 BT 或其他应用")
	if link.Extra["kind"] != "magnet" || !strings.HasPrefix(strings.ToLower(link.URL), "magnet:?") {
		return invalid
	}
	u, err := url.Parse(link.URL)
	if err != nil || u.Fragment != "" {
		return invalid
	}
	q, err := url.ParseQuery(u.RawQuery)
	if err != nil {
		return invalid
	}
	spec, err := torrent.TorrentSpecFromMagnetUri(link.URL)
	if err != nil || spec.InfoHash.IsZero() || spec.InfoHash.HexString() != link.ID {
		return invalid
	}
	// 混合种子可同时给出 v1 和 v2。解析器已拒绝重复编号，额外的未知 xt 也不接收。
	want := 1
	if spec.InfoHashV2.Ok {
		want++
	}
	if len(q["xt"]) != want {
		return invalid
	}
	private := errors.New("这条磁力链接可能来自私有站点，请使用本机 BT，避免把种子信息发给云盘")
	if keyed(spec.Trackers) != nil {
		return private
	}
	if mi, err := m.loadCached(spec.InfoHash); err == nil {
		info, err := mi.UnmarshalInfo()
		if err != nil || mi.HashInfoBytes() != spec.InfoHash ||
			spec.InfoHashV2.Ok && infohash_v2.HashBytes(mi.InfoBytes) != spec.InfoHashV2.Value {
			return invalid
		}
		if isPrivate(&info) || keyed(mi.UpvertedAnnounceList()) != nil {
			return private
		}
	} else if !errors.Is(err, os.ErrNotExist) {
		return invalid
	}
	return nil
}
