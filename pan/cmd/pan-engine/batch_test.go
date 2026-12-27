package main

import (
	"bufio"
	"bytes"
	"encoding/json"
	"slices"
	"testing"

	"pandl/internal/core"
	"pandl/internal/queue"
	"pandl/internal/share"
)

// 手动划分两批，不依赖计时器或线程调度。
func batchFixture() (*bridge, *bytes.Buffer) {
	var buf bytes.Buffer
	b := &bridge{out: &writer{w: bufio.NewWriter(&buf)}, index: map[string]int{}, gone: map[string]bool{}}
	return b, &buf
}

func TestTaskEventBatch(t *testing.T) {
	b, buf := batchFixture()
	b.TaskUpdated(queue.TaskView{ID: "a"})
	b.TaskUpdated(queue.TaskView{ID: "b", Name: "old"})
	b.TaskRemoved("a")
	b.TaskRemoved("a")
	b.TaskUpdated(queue.TaskView{ID: "a", Name: "late"})
	b.TaskUpdated(queue.TaskView{ID: "b", Name: "new"})
	b.flush()
	b.flush()
	if bytes.Count(buf.Bytes(), []byte("\n")) != 1 {
		t.Fatalf("空批次重发或第一批没发：%s", buf)
	}
	var msg struct {
		Event string
		Data  tasksChanged
	}
	if err := json.Unmarshal(buf.Bytes(), &msg); err != nil {
		t.Fatal(err)
	}
	if msg.Event != "tasks" || len(msg.Data.Updated) != 1 || msg.Data.Updated[0].ID != "b" || msg.Data.Updated[0].Name != "new" ||
		len(msg.Data.Removed) != 1 || msg.Data.Removed[0] != "a" {
		t.Fatalf("删除和更新串到别的任务：%s", buf)
	}
	buf.Reset()
	b.TaskUpdated(queue.TaskView{ID: "a"})
	b.flush()
	if err := json.Unmarshal(buf.Bytes(), &msg); err != nil || len(msg.Data.Updated) != 1 || msg.Data.Updated[0].ID != "a" ||
		msg.Data.Removed == nil || len(msg.Data.Removed) != 0 {
		t.Fatalf("上一批的删除影响了下一批：%s", buf)
	}
}

// 手机上新的提示直接换掉旧的：「留在网盘里」要跟在「下载完成」后面，不然刚出来就没了，以后也不再说。
func TestCleanupWarningAfterTasks(t *testing.T) {
	b, buf := batchFixture()
	b.CleanupWarning(queue.CleanupWarning{Provider: "pan123", Retained: 1})
	b.CleanupWarning(queue.CleanupWarning{Provider: "baidu", Pending: 1})
	b.TaskUpdated(queue.TaskView{ID: "a", Status: queue.StatusCompleted})
	b.flush()
	b.flush()
	var got []string
	scan := bufio.NewScanner(buf)
	for scan.Scan() {
		var msg struct {
			Event string
			Data  struct{ Provider string }
		}
		if err := json.Unmarshal(scan.Bytes(), &msg); err != nil {
			t.Fatal(err)
		}
		got = append(got, msg.Event+msg.Data.Provider)
	}
	if want := []string{"tasks", "cleanupWarningpan123", "cleanupWarningbaidu"}; !slices.Equal(got, want) {
		t.Fatalf("先后不对：%v", got)
	}
}

func TestListEventBySession(t *testing.T) {
	b, buf := batchFixture()
	page := core.ListProgress{SessionID: "a", DirID: "root", Loaded: 1, Entries: []share.Entry{{}}}
	b.ListProgress(page)
	if !bytes.Contains(buf.Bytes(), []byte("\"entries\"")) {
		t.Fatal("第一页没有立即发出")
	}
	buf.Reset()
	for i, id := range []string{"a", "b", "a"} {
		b.ListProgress(core.ListProgress{SessionID: id, DirID: "root", Loaded: i + 2})
	}
	b.flush()
	got := map[string]int{}
	scan := bufio.NewScanner(buf)
	for scan.Scan() {
		var msg struct {
			Event string
			Data  core.ListProgress
		}
		if err := json.Unmarshal(scan.Bytes(), &msg); err != nil || msg.Event != "listProgress" || got[msg.Data.SessionID] != 0 {
			t.Fatalf("进度消息格式不对或重复：%s", scan.Text())
		}
		got[msg.Data.SessionID] = msg.Data.Loaded
	}
	if err := scan.Err(); err != nil || len(got) != 2 || got["a"] != 4 || got["b"] != 3 {
		t.Fatalf("两个网盘打开同名目录时进度混在一起：%v (%v)", got, err)
	}
}
