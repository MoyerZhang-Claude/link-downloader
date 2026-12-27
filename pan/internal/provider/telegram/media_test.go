package telegram

import (
	"bytes"
	"context"
	"fmt"
	"io"
	"testing"

	"github.com/gotd/td/bin"
	"github.com/gotd/td/tg"
)

func photoMessage(id int, peer tg.PeerClass) *tg.Message {
	return &tg.Message{ID: id, PeerID: peer, Date: 1700000000, Media: &tg.MessageMediaPhoto{Photo: &tg.Photo{
		ID: 5678, AccessHash: 9876, DCID: 3, FileReference: []byte("old"),
		Sizes: []tg.PhotoSizeClass{
			&tg.PhotoStrippedSize{Type: "i", Bytes: []byte{1}},
			&tg.PhotoSizeProgressive{Type: "y", W: 1280, H: 960, Sizes: []int{35, 1024, 2048, 9500}},
			&tg.PhotoSize{Type: "m", W: 320, H: 240, Size: 1100},
			&tg.PhotoCachedSize{Type: "s", W: 40, H: 30, Bytes: []byte("fake")},
		},
	}}}
}

func TestPhotoAndAnimated(t *testing.T) {
	msg := photoMessage(45, &tg.PeerChannel{ChannelID: 20})
	msg.Message = "夕阳"
	it := itemFromMessage(Peer{Kind: kindChannel}, msg)
	if it == nil || it.Kind != "photo" || it.Width != 1280 || it.Height != 960 || it.Size != 9500 || it.Mime != "image/jpeg" || fileName(it, "", "sample") != "夕阳 [45].jpg" {
		t.Fatalf("没有选中最大、完整的照片：%+v", it)
	}
	p := msg.Media.(*tg.MessageMediaPhoto).Photo.(*tg.Photo)
	p.Sizes = p.Sizes[2:]
	if it := itemFromMessage(Peer{Kind: kindChannel}, msg); it == nil || it.Width != 320 || it.Size != 1100 {
		t.Fatalf("普通照片：%+v", it)
	}
	p.Sizes = p.Sizes[1:]
	if itemFromMessage(Peer{Kind: kindChannel}, msg) != nil {
		t.Fatal("只有预览时不能当作原图下载")
	}
	msg.Media = &tg.MessageMediaDocument{Document: &tg.Document{ID: 10, MimeType: "video/mp4", Size: 42,
		Attributes: []tg.DocumentAttributeClass{&tg.DocumentAttributeVideo{W: 320, H: 180}, &tg.DocumentAttributeAnimated{}}}}
	if it := itemFromMessage(Peer{Kind: kindChannel}, msg); it == nil || it.Kind != "gif" || extFor(it) != ".mp4" {
		t.Fatalf("动图：%+v", it)
	}
}

func TestMixedAlbumAndPhotoRead(t *testing.T) {
	m := testManager(t)
	ctx := context.Background()
	peer := &tg.PeerChannel{ChannelID: 30}
	s := m.newSession(Peer{Kind: kindChannel, ID: 30, Hash: 11, Title: "示例"}, "")
	photo := photoMessage(101, peer)
	photo.Message = "春日"
	doc := &tg.Message{ID: 102, PeerID: peer, Media: &tg.MessageMediaDocument{Document: &tg.Document{
		ID: 5678, AccessHash: 100, MimeType: "video/mp4", Size: 591, DCID: 1, Attributes: []tg.DocumentAttributeClass{&tg.DocumentAttributeVideo{}},
	}}}
	other := photoMessage(103, &tg.PeerChannel{ChannelID: 31})
	vanishing := photoMessage(104, peer)
	vanishing.Media.(*tg.MessageMediaPhoto).TTLSeconds = 5
	for _, msg := range []*tg.Message{photo, doc, other, vanishing} {
		msg.SetGroupedID(250)
	}
	content := bytes.Repeat([]byte{12, 13, 14, 15}, 2375)
	srv := &fakeTG{answer: func(in bin.Encoder) (bin.Encoder, error) {
		switch r := in.(type) {
		case *tg.ChannelsGetMessagesRequest:
			return &tg.MessagesMessages{Messages: []tg.MessageClass{doc, photo, other, vanishing, photoMessage(99, peer)},
				Chats: []tg.ChatClass{&tg.Channel{ID: 30, AccessHash: 11, Photo: &tg.ChatPhotoEmpty{}}}}, nil
		case *tg.UploadGetFileRequest:
			loc, ok := r.Location.(*tg.InputPhotoFileLocation)
			if !ok || loc.ThumbSize != "y" || loc.ID != 5678 || r.Offset != 4096 {
				return nil, fmt.Errorf("照片续传请求不匹配：%T %d", r.Location, r.Offset)
			}
			return &tg.UploadFile{Type: &tg.StorageFileJpeg{}, Bytes: content[r.Offset:]}, nil
		}
		return nil, fmt.Errorf("意外请求 %T", in)
	}}
	api := tg.NewClient(srv)
	items, err := m.postItems(ctx, api, s, 101)
	if err != nil || len(items) != 2 || items[0].Name != "春日 [101].jpg" || items[1].Name != "春日 [102].mp4" {
		t.Fatalf("含照片和视频的相册不能混入其他对话、非相册或阅后即焚的消息：%v %v", items, err)
	}
	if _, err = m.postItems(ctx, api, s, 104); err == nil {
		t.Fatal("不能从阅后即焚的消息打开相册")
	}
	reqs, errs, err := m.TaskRequests(s.id, []string{"101", "102"}, "out")
	if err != nil || len(errs) != 0 || len(reqs) != 2 {
		t.Fatalf("相册入队：%v %v", errs, err)
	}
	source, err := m.store.decodeSource(reqs[0].Source)
	if err != nil || source.Photo != "y" || source.Size != 9500 {
		t.Fatalf("照片任务解析：%v", err)
	}
	video, err := m.store.decodeSource(reqs[1].Source)
	if _, ok := video.location().(*tg.InputDocumentFileLocation); err != nil || !ok || video.Photo != "" {
		t.Fatal("同 ID 的文档仍要按文档下载")
	}
	r := &fileReader{ctx: ctx, m: m, api: api, loc: source.location(), lane: newLane(1), size: source.Size, pos: 4096, skip: 25, end: source.Size}
	got, err := io.ReadAll(r)
	if err != nil || !bytes.Equal(got, content[4121:]) {
		t.Fatalf("非整块边界的照片续传内容不一致：%d %v", len(got), err)
	}
}

func TestProtectedMediaExcluded(t *testing.T) {
	for _, photo := range []bool{false, true} {
		msg := photoMessage(10, &tg.PeerUser{UserID: 42})
		if !photo {
			msg.Media = &tg.MessageMediaDocument{Document: &tg.Document{ID: 12, Size: 20, MimeType: "application/pdf"}}
		}
		msg.Noforwards = true
		if itemFromMessage(Peer{Kind: kindDirect, ID: 42}, msg) != nil {
			t.Errorf("不能保存受保护附件，photo=%v", photo)
		}
		msg.Noforwards = false
		if photo {
			msg.Media.(*tg.MessageMediaPhoto).TTLSeconds = 1
		} else {
			msg.Media.(*tg.MessageMediaDocument).TTLSeconds = 1
		}
		if itemFromMessage(Peer{Kind: kindDirect, ID: 42}, msg) != nil {
			t.Errorf("不能保存阅后即焚附件，photo=%v", photo)
		}
	}
}
