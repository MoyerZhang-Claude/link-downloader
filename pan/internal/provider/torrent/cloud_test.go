package torrent

import (
	"strings"
	"testing"

	"github.com/anacrolix/torrent/bencode"
	"pandl/internal/share"
)

func TestCloudMagnetScope(t *testing.T) {
	m := New(t.TempDir(), nil)
	defer m.Close()
	hash := strings.Repeat("0b", 20)
	base := "magnet:?xt=urn:btih:" + hash
	v2 := "xt=urn:btmh:1220" + strings.Repeat("fb", 32)
	link := share.Link{ID: hash, URL: base, Extra: map[string]string{"kind": "magnet"}}
	for _, s := range []string{base, base + "&dn=sample&tr=https://tracker.invalid/announce",
		"magnet:?xt=urn:btih:" + strings.ToUpper(hash), base + "&" + v2,
		"magnet:?" + v2 + "&xt=urn:btih:" + hash} {
		link.URL = s
		if err := m.CheckCloudMagnet(link); err != nil {
			t.Fatal("公开磁链应能交给迅雷", err)
		}
	}
	for _, s := range []string{"file:///tmp/demo.torrent", "https://example.invalid/file.torrent",
		"magnet:?xt=urn:btmh:1220" + hash + strings.Repeat("3", 24), base + "&xt=urn:btih:" + hash,
		base + "&xt=unknown", base + "&" + v2 + "&xt=unknown", base + "&xt=urn:btmh:deadbeef",
		base + "&tr=https://site.invalid/passkey/1234567890abcdef1234/announce", "magnet:?xt=urn:btih:" + strings.Repeat("a", 40)} {
		link.URL = s
		if err := m.CheckCloudMagnet(link); err == nil {
			t.Error("没有拦住非公开、错误或非 v1 磁链")
		}
	}
	mi := cacheSample(t, "v1", []byte("abc"))
	info, _ := mi.UnmarshalInfo()
	priv := true
	info.Private = &priv
	var err error
	mi.InfoBytes, err = bencode.Marshal(info)
	if err != nil {
		t.Fatal(err)
	}
	if err = m.saveCached(mi, mi.HashInfoBytes()); err != nil {
		t.Fatal(err)
	}
	link.ID = mi.HashInfoBytes().HexString()
	link.URL = "magnet:?xt=urn:btih:" + link.ID
	if err = m.CheckCloudMagnet(link); err == nil {
		t.Error("已知私有种子不能交给云盘")
	}
}
