package telegram

import (
	"fmt"
	"mime"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"time"
	"unicode/utf8"

	"github.com/gotd/td/tg"

	"pandl/internal/fsutil"
)

// 媒体类型（也是扫描时的分类）
const (
	KindVideo = "video" // 视频
	KindPhoto = "photo" // 以照片形式发的图片
	KindGIF   = "gif"   // 动图（Telegram 经常用 MP4 保存）
	KindAudio = "audio" // 音频文件（音乐）
	KindVoice = "voice" // 语音消息
	KindRound = "round" // 圆形视频消息
	KindFile  = "file"  // 以文件形式发送的（mkv、zip……）
)

// Kinds 是扫描分类的顺序（界面按这个顺序显示）。
var Kinds = []string{KindVideo, KindPhoto, KindGIF, KindAudio, KindVoice, KindRound, KindFile}

var kindFilters = map[string]tg.MessagesFilterClass{
	KindVideo: &tg.InputMessagesFilterVideo{},
	KindPhoto: &tg.InputMessagesFilterPhotos{},
	KindGIF:   &tg.InputMessagesFilterGif{},
	KindAudio: &tg.InputMessagesFilterMusic{},
	KindVoice: &tg.InputMessagesFilterVoice{},
	KindRound: &tg.InputMessagesFilterRoundVideo{},
	KindFile:  &tg.InputMessagesFilterDocument{},
}

// Item 是一条消息的附件信息。受保护的消息只能显示文字和规格，不带任何文件引用。
type Item struct {
	ID        string `json:"id"`    // 消息号（字符串，界面里当作行的 ID）
	MsgID     int    `json:"msgId"` // 消息号
	Kind      string `json:"kind"`
	Name      string `json:"name"`    // 保存时的文件名
	Title     string `json:"title"`   // 界面里显示的标题（说明文字的第一行，没有就用文件名）
	Caption   string `json:"caption"` // 说明文字（最多 1000 字）
	Size      int64  `json:"size"`
	Duration  int    `json:"duration,omitempty"` // 秒
	Width     int    `json:"width,omitempty"`
	Height    int    `json:"height,omitempty"`
	Mime      string `json:"mime,omitempty"`
	Date      int64  `json:"date"`              // 发布时间（Unix 秒）
	Grouped   string `json:"grouped,omitempty"` // 相册 ID（同一条帖子里的几个文件相同）
	Thumb     string `json:"thumb,omitempty"`   // 缩略图（模糊的小图，JPEG data URI）
	Performer string `json:"performer,omitempty"`
	Song      string `json:"song,omitempty"`
	Views     int    `json:"views,omitempty"`
	Protected bool   `json:"protected,omitempty"`

	doc       *tg.Document
	photo     *tg.Photo
	photoSize string
	fileArg   string // 文档里的文件名
	ttl       int    // 对话开了自动删除：发出多少秒后整条消息会没
}

// 机器人只能删两天以内发的消息（Bot API 的规定），过了两天还在的就不会自己没了。
const botDeletes = 48 * time.Hour

// due 估计这个附件什么时候会消失（毫秒时间戳），0 表示不会。快消失的先下。
// 对话开了自动删除的，消息上写着期限。机器人自己定时删的，消息上看不出来：两天以内的都当它随时会没，早发的先没。
func (it *Item) due(p Peer, now time.Time) int64 {
	sent := time.Unix(it.Date, 0)
	if p.Kind == kindBot && now.Sub(sent) < botDeletes {
		return sent.UnixMilli()
	}
	if it.ttl > 0 {
		return sent.Add(time.Duration(it.ttl) * time.Second).UnixMilli()
	}
	return 0
}

// guarded：只有和真人的一对一私聊，按对方设的「禁止保存」「自动删除」和访问限制来。
// 频道、群组、机器人发的，账号看得到就能列出来、能下载：不少频道开着内容保护、定时清旧帖或者带访问限制说明，
// 2.9.7 按这几个标记拦，整个频道都解析不出东西。
func (p Peer) guarded() bool { return p.Kind == kindDirect }

// protected 说明这条消息的附件为什么不能存，能存是 nil。
func protected(p Peer, msg *tg.Message) error {
	switch {
	case viewOnce(msg):
		return errOnce
	case p.guarded() && msg.Noforwards || hiddenMedia(p, msg):
		return errProtected
	}
	return nil
}

// viewOnce 是 Telegram 自己的「阅后即焚」：时限写在媒体上（ttl_seconds），看过就没，只有一对一的对话（包括机器人）里有。
// 没看之前接口给得出文件，但 Telegram 的接口条款 1.4 不许软件让这种内容留下来，违反的会停掉整个软件的接口，所以在哪里都不存。
// 和整条消息的自动删除（ttl_period）、机器人自己定时删消息是两回事：那两种在消失前就是普通附件，照样能下。
func viewOnce(msg *tg.Message) bool {
	switch m := msg.Media.(type) {
	case *tg.MessageMediaPhoto:
		return m.TTLSeconds != 0
	case *tg.MessageMediaDocument:
		return m.TTLSeconds != 0
	}
	return false
}

// hiddenMedia：连只读列表也不进入的。和真人的私聊里，会自动删除、带访问限制的也算。
func hiddenMedia(p Peer, msg *tg.Message) bool {
	return viewOnce(msg) || p.guarded() && (msg.TTLPeriod > 0 || len(msg.RestrictionReason) > 0)
}

// itemFromMessage 用于下载、单条消息和缩略图。只读行不能进入这几个入口。
func itemFromMessage(p Peer, mc tg.MessageClass) *Item {
	msg, ok := mc.(*tg.Message)
	if !ok || p.guarded() && msg.Noforwards {
		return nil
	}
	return scanItem(p, msg)
}

// scanItem 只处理消息自己的附件，不跟进网页预览或付费内容。
func scanItem(p Peer, msg *tg.Message) *Item {
	if hiddenMedia(p, msg) {
		return nil
	}
	it := &Item{
		ID:      strconv.Itoa(msg.ID),
		MsgID:   msg.ID,
		Date:    int64(msg.Date),
		Caption: limitRunes(strings.TrimSpace(msg.Message), 1000),
		ttl:     msg.TTLPeriod,
	}
	if g, ok := msg.GetGroupedID(); ok {
		it.Grouped = strconv.FormatInt(g, 10)
	}
	if v, ok := msg.GetViews(); ok {
		it.Views = v
	}
	var thumbs []tg.PhotoSizeClass
	switch m := msg.Media.(type) {
	case *tg.MessageMediaPhoto:
		photo, ok := m.Photo.(*tg.Photo)
		if !ok || !it.setPhoto(photo) {
			return nil
		}
		thumbs = photo.Sizes
	case *tg.MessageMediaDocument:
		doc, ok := m.Document.(*tg.Document)
		if !ok || !it.setDocument(m, doc) {
			return nil
		}
		thumbs = doc.Thumbs
	default:
		return nil
	}
	it.Title = displayTitle(it)
	if p.guarded() && msg.Noforwards {
		// Telegram 的搜索统计也包含禁止保存的消息。只交给界面可读字段，
		// 不保留文档、照片、缩略图或能被其他相册项用作文件名的说明。
		return &Item{
			Protected: true, ID: it.ID, MsgID: it.MsgID, Kind: it.Kind, Date: it.Date,
			Title: it.Title, Caption: it.Caption, Mime: it.Mime, Size: it.Size,
			Duration: it.Duration, Width: it.Width, Height: it.Height,
		}
	}
	for _, t := range thumbs {
		if s, ok := t.(*tg.PhotoStrippedSize); ok {
			it.Thumb = blurred(s.Bytes)
			break
		}
	}
	return it
}

// 普通照片有多个尺寸。渐进式 JPEG 的 Sizes 是一组前缀长度，最长的一项才是全图大小。
// 内嵌的小图和轮廓只能预览，不拿来冒充原图。
func (it *Item) setPhoto(p *tg.Photo) bool {
	for _, t := range p.Sizes {
		var typ string
		var w, h, size int
		switch v := t.(type) {
		case *tg.PhotoSize:
			typ, w, h, size = v.Type, v.W, v.H, v.Size
		case *tg.PhotoSizeProgressive:
			typ, w, h = v.Type, v.W, v.H
			for _, n := range v.Sizes {
				size = max(size, n)
			}
		}
		if typ == "" || w <= 0 || h <= 0 || size <= 0 {
			continue
		}
		area, prev := int64(w)*int64(h), int64(it.Width)*int64(it.Height)
		if area > prev || (area == prev && int64(size) > it.Size) {
			it.photoSize, it.Width, it.Height, it.Size = typ, w, h, int64(size)
		}
	}
	it.photo, it.Kind, it.Mime = p, KindPhoto, "image/jpeg"
	return it.photoSize != ""
}

func (it *Item) setDocument(md *tg.MessageMediaDocument, doc *tg.Document) bool {
	it.doc, it.Mime, it.Size = doc, doc.MimeType, doc.Size
	var isVideo, isRound, isAudio, isVoice, isSticker, isGif bool
	for _, a := range doc.Attributes {
		switch v := a.(type) {
		case *tg.DocumentAttributeFilename:
			it.fileArg = v.FileName
		case *tg.DocumentAttributeVideo:
			isVideo, isRound = true, v.RoundMessage
			it.Duration, it.Width, it.Height = int(v.Duration+0.5), v.W, v.H
		case *tg.DocumentAttributeAudio:
			isAudio, isVoice = true, v.Voice
			if it.Duration == 0 {
				it.Duration = v.Duration
			}
			it.Performer, it.Song = strings.TrimSpace(v.Performer), strings.TrimSpace(v.Title)
		case *tg.DocumentAttributeSticker, *tg.DocumentAttributeCustomEmoji:
			isSticker = true
		case *tg.DocumentAttributeAnimated:
			isGif = true
		case *tg.DocumentAttributeImageSize:
			it.Width, it.Height = v.W, v.H
		}
	}
	switch {
	case isSticker:
		// 没有独立的贴纸搜索接口。链接直接指向一份可下载的贴纸时按文件保存。
		if doc.ID == 0 || doc.Size <= 0 {
			return false
		}
		it.Kind = KindFile
	case isGif || doc.MimeType == "image/gif":
		it.Kind = KindGIF
	case isRound:
		it.Kind = KindRound
	case isVoice:
		it.Kind = KindVoice
	case isVideo && md.Video:
		it.Kind = KindVideo
	case isAudio && !isVideo:
		it.Kind = KindAudio
	case isVideo && strings.HasPrefix(doc.MimeType, "video/") && it.fileArg == "":
		it.Kind = KindVideo
	default:
		it.Kind = KindFile
	}
	return true
}

var (
	urlRe   = regexp.MustCompile(`https?://\S+`)
	spaceRe = regexp.MustCompile(`\s+`)
	// 没有意义的文件名（手机拍的、Telegram 自动起的）：不用它当标题
	genericNameRe = regexp.MustCompile(`(?i)^(video|audio|voice|file|document|movie|img|vid|mvimg|pxl|dsc|telegram|tg|v|a)[-_ ]?[0-9a-f_\- ]*\.[a-z0-9]{2,5}$`)
)

// captionTitle 取说明文字的第一行有内容的话（去掉链接和多余空格），最多 60 个字。
func captionTitle(caption string) string {
	for _, line := range strings.Split(caption, "\n") {
		line = urlRe.ReplaceAllString(line, "")
		line = strings.TrimSpace(spaceRe.ReplaceAllString(line, " "))
		line = strings.Trim(line, "#@|·-—_=*~ ")
		if utf8.RuneCountInString(line) >= 2 {
			return limitRunes(line, 60)
		}
	}
	return ""
}

func displayTitle(it *Item) string {
	switch it.Kind {
	case KindAudio:
		if it.Song != "" {
			if it.Performer != "" {
				return it.Performer + " - " + it.Song
			}
			return it.Song
		}
	case KindFile:
		if it.fileArg != "" {
			return it.fileArg
		}
	}
	if t := captionTitle(it.Caption); t != "" {
		return t
	}
	if it.fileArg != "" {
		return it.fileArg
	}
	switch it.Kind {
	case KindPhoto:
		return "图片 " + it.ID
	case KindGIF:
		return "动图 " + it.ID
	case KindVoice:
		return "语音 " + time.Unix(it.Date, 0).Format("2006-01-02 15:04")
	case KindRound:
		return "视频消息 " + time.Unix(it.Date, 0).Format("2006-01-02 15:04")
	}
	return "消息 " + it.ID
}

// fileName 算出保存时的文件名：「标题 [消息号].扩展名」。
// 同一个文件每次算出来都一样（界面靠它判断是不是已经下载过）；消息号保证同一频道里不会重名。
// albumCaption 是相册的说明文字（相册里只有一个文件带说明文字时，其它文件也用它当标题）。
func fileName(it *Item, albumCaption, channelTitle string) string {
	return fileNameID(it, albumCaption, channelTitle, strconv.Itoa(it.MsgID))
}

func fileNameID(it *Item, albumCaption, channelTitle, id string) string {
	ext := extFor(it)
	base := ""
	switch it.Kind {
	case KindAudio:
		if it.fileArg != "" && !genericNameRe.MatchString(it.fileArg) {
			base = strings.TrimSuffix(it.fileArg, filepath.Ext(it.fileArg))
		} else if it.Song != "" {
			base = it.Song
			if it.Performer != "" {
				base = it.Performer + " - " + it.Song
			}
		}
	case KindFile:
		if it.fileArg != "" {
			base = strings.TrimSuffix(it.fileArg, filepath.Ext(it.fileArg))
		}
	}
	if base == "" {
		base = captionTitle(it.Caption)
	}
	if base == "" && albumCaption != "" {
		base = captionTitle(albumCaption)
	}
	if base == "" && it.fileArg != "" && !genericNameRe.MatchString(it.fileArg) {
		base = strings.TrimSuffix(it.fileArg, filepath.Ext(it.fileArg))
	}
	if base == "" {
		base = channelTitle
	}
	base = limitRunes(strings.TrimSpace(base), 80)
	name := fmt.Sprintf("%s [%s]%s", base, id, ext)
	return fsutil.SanitizeName(name)
}

// extFor 返回扩展名：优先用文档自己的文件名，否则按 MIME 类型。
func extFor(it *Item) string {
	if it.Kind == KindPhoto {
		return ".jpg"
	}
	if it.Kind == KindGIF && it.Mime == "video/mp4" {
		return ".mp4"
	}
	if e := strings.ToLower(filepath.Ext(it.fileArg)); e != "" && len(e) <= 8 {
		return e
	}
	switch strings.ToLower(it.Mime) {
	case "image/jpeg":
		return ".jpg"
	case "image/png":
		return ".png"
	case "image/gif":
		return ".gif"
	case "image/webp":
		return ".webp"
	case "application/x-tgsticker":
		return ".tgs"
	case "video/mp4":
		return ".mp4"
	case "video/quicktime":
		return ".mov"
	case "video/x-matroska":
		return ".mkv"
	case "video/webm":
		return ".webm"
	case "audio/mpeg", "audio/mp3":
		return ".mp3"
	case "audio/ogg":
		return ".ogg"
	case "audio/mp4", "audio/m4a", "audio/x-m4a":
		return ".m4a"
	case "audio/flac", "audio/x-flac":
		return ".flac"
	case "audio/wav", "audio/x-wav":
		return ".wav"
	}
	if exts, _ := mime.ExtensionsByType(it.Mime); len(exts) > 0 {
		return exts[0]
	}
	switch it.Kind {
	case KindVideo, KindRound:
		return ".mp4"
	case KindVoice:
		return ".ogg"
	case KindAudio:
		return ".mp3"
	}
	return ""
}

func limitRunes(s string, n int) string {
	if utf8.RuneCountInString(s) <= n {
		return s
	}
	r := []rune(s)
	return strings.TrimSpace(string(r[:n])) + "…"
}
