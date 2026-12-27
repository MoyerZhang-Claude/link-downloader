package torrent

import (
	"bytes"
	"context"
	"errors"
	"io"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/anacrolix/torrent"
	"github.com/anacrolix/torrent/metainfo"
	"github.com/anacrolix/torrent/storage"
	"pandl/internal/engine"
)

type pieceReadProbe struct {
	storage.PieceImpl
	reopened int
}

type testPieceSink func([]byte) (int, error)

func (f testPieceSink) Write(data []byte) (int, error) { return f(data) }

func (p *pieceReadProbe) WriteTo(dst io.Writer) (int64, error) {
	p.reopened++
	n, err := io.WriteString(dst, "rest")
	return int64(n), err
}

// 整块落在同一已打开文件时应从校验过身份的句柄读取。跨文件和恢复时仍由种子库负责。
func TestHashPieceUsesOpenHandle(t *testing.T) {
	f, err := os.CreateTemp(t.TempDir(), "piece")
	if err != nil {
		t.Fatal(err)
	}
	defer f.Close()
	if _, err := f.WriteString("0123456789"); err != nil {
		t.Fatal(err)
	}
	info := metainfo.Info{PieceLength: 4, Files: []metainfo.FileInfo{{Length: 10}, {Length: 2}}}
	w := &fileWriters{index: info.FileSegmentsIndex(), open: map[int]*os.File{0: f}}
	probe := new(pieceReadProbe)
	p := &checkedPiece{PieceImpl: probe, writers: w, length: 4, offset: 4}
	check := func(want string, opens int) {
		t.Helper()
		var got bytes.Buffer
		n, err := p.WriteTo(&got)
		if err != nil || n != int64(len(want)) || got.String() != want || probe.reopened != opens {
			t.Fatalf("读到 %q，长度 %d，重新打开 %d 次：%v", got.String(), n, probe.reopened, err)
		}
	}
	check("4567", 0)
	// 校验期间句柄不可被另一个 goroutine 回收。校验方报错也必须原样返回、释放锁。
	stopped := errors.New("停止读取")
	_, err = p.WriteTo(testPieceSink(func([]byte) (int, error) {
		if w.mu.TryLock() {
			w.mu.Unlock()
			t.Error("读取尚未完成就能关闭写入句柄")
		}
		return 0, stopped
	}))
	if !errors.Is(err, stopped) || !w.mu.TryLock() {
		t.Fatalf("读取失败后句柄没有释放：%v", err)
	}
	w.mu.Unlock()
	p.offset = 8
	check("rest", 1)
	if err := w.flush(); err != nil {
		t.Fatal(err)
	}
	p.offset = 4
	check("rest", 2)
}

// 校验第一个分块尚未结束时，第二块应当能写入，关闭句柄则仍需等候。
func TestWriteWhileHashingOtherPiece(t *testing.T) {
	f, err := os.CreateTemp(t.TempDir(), "piece")
	if err != nil {
		t.Fatal(err)
	}
	defer f.Close()
	if _, err := f.WriteString("abcd----"); err != nil {
		t.Fatal(err)
	}
	info := metainfo.Info{PieceLength: 4, Length: 8}
	w := &fileWriters{index: info.FileSegmentsIndex(), open: map[int]*os.File{0: f}}
	first := &checkedPiece{writers: w, length: 4}
	next := &checkedPiece{writers: w, length: 4, offset: 4}
	written := make(chan error, 1)
	_, err = first.WriteTo(testPieceSink(func(data []byte) (int, error) {
		go func() {
			_, err := next.WriteAt([]byte("EFGH"), 0)
			written <- err
		}()
		select {
		case err := <-written:
			return len(data), err
		case <-time.After(2 * time.Second):
			return 0, errors.New("校验上一块时阻塞了下一块写入")
		}
	}))
	if err != nil {
		t.Fatal(err)
	}
	var out [8]byte
	if _, err := f.ReadAt(out[:], 0); err != nil || string(out[:]) != "abcdEFGH" {
		t.Fatalf("并行读写结果不符：%q，%v", out, err)
	}
}

func TestWriteFailureStopsFetch(t *testing.T) {
	mi, seeder := seed(t, t.TempDir(), "film.mkv", map[string][]byte{"": random(512 << 10)}, 0)
	m := testManager(t, seeder)
	s := open(t, m, mi)
	root, err := s.List(context.Background(), "")
	if err != nil {
		t.Fatal(err)
	}
	_, _, raw, err := s.Bundle(root)
	if err != nil {
		t.Fatal(err)
	}
	src, err := NewResolver(m).Resolve(context.Background(), raw, false)
	if err != nil {
		t.Fatal(err)
	}
	dest := filepath.Join(t.TempDir(), "film.mkv.pandl")
	mine := filepath.Join(dest+".part", "mine")
	m.testAdded = func(tt *torrent.Torrent) {
		if err := os.MkdirAll(dest+".part", 0700); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(mine, []byte("keep"), 0600); err != nil {
			t.Fatal(err)
		}
		tt.AddClientPeer(seeder)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	err = src.Fetch(ctx, dest, func(engine.FetchProgress) {})
	if b, _ := os.ReadFile(mine); string(b) != "keep" {
		t.Fatal("不应动旁边的文件")
	}
	if errors.Is(err, context.DeadlineExceeded) || !engine.IsPermanent(err) || !strings.Contains(err.Error(), "写入") {
		t.Fatalf("写不进去应停止并提示写入错误，实际 %v", err)
	}
}
