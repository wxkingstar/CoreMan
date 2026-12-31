package main

import (
	"context"
	"errors"
	"log"
	"os"
	"path/filepath"
	"runtime"
	"slices"
	"strconv"
	"strings"
	"syscall"
	"testing"
	"time"
)

// someGoroutine 有没有一个协程的调用栈同时包含这些内容。
func someGoroutine(parts ...string) bool {
	buf := make([]byte, 4<<20)
	buf = buf[:runtime.Stack(buf, true)]
	return slices.ContainsFunc(strings.Split(string(buf), "\n\n"), func(stack string) bool {
		return !slices.ContainsFunc(parts, func(part string) bool { return !strings.Contains(stack, part) })
	})
}

// shellAgy 把 agy 换成一段脚本，返回它读写文件用的目录 $DIR。
func shellAgy(t *testing.T, script string) (dir string) {
	t.Helper()
	dir = t.TempDir()
	t.Setenv("DIR", dir)
	old := agyBinary
	agyBinary = filepath.Join(dir, "agy")
	t.Cleanup(func() { agyBinary = old })
	if err := os.WriteFile(agyBinary, []byte("#!/bin/sh\n"+script), 0o700); err != nil {
		t.Fatal(err)
	}
	return dir
}

// 同时来问模型清单的请求只跑一次 agy，后到的用同一份结果。
func TestModelsAskedForTogetherAreListedOnce(t *testing.T) {
	dir := shellAgy(t, `echo run >> "$DIR/runs"
while [ ! -e "$DIR/go" ]; do sleep 0.01; done
printf 'demo-model\tDemo\n'
`)
	forget := func() { modelCache.at, modelCache.models = time.Time{}, nil }
	forget()
	t.Cleanup(forget)
	runs := func() int {
		data, _ := os.ReadFile(filepath.Join(dir, "runs"))
		return strings.Count(string(data), "run")
	}
	lists := make(chan []string, 2)
	ask := func() { lists <- listModels() }
	go ask()
	eventually(t, "agy 开始列模型", func() bool { return runs() == 1 })
	go ask()
	eventually(t, "第二个请求等着第一个的结果", func() bool { return runs() > 1 || someGoroutine("[sync.", "listModels(") })
	if err := os.WriteFile(filepath.Join(dir, "go"), nil, 0o600); err != nil {
		t.Fatal(err)
	}
	for range 2 {
		select {
		case models := <-lists:
			if !slices.Equal(models, []string{"antigravity/demo-model"}) {
				t.Errorf("模型 = %v", models)
			}
		case <-time.After(hangLimit):
			t.Fatal("没有等到模型清单")
		}
	}
	if n := runs(); n != 1 {
		t.Errorf("agy 跑了 %d 次", n)
	}
}

// heldLog 停在 agy 的第一行错误输出上，直到 release 成立。
type heldLog struct {
	seen    string
	release func() bool
}

func (h heldLog) Write(b []byte) (int, error) {
	if strings.Contains(string(b), "agy stderr: warming up") {
		_ = os.WriteFile(h.seen, nil, 0o600)
		for end := time.Now().Add(5 * time.Second); !h.release() && time.Now().Before(end); {
			time.Sleep(time.Millisecond)
		}
	}
	return len(b), nil
}

// agy 退出时错误输出可能还没读完，原因就在最后一行：读完才能告诉用户。
func TestLastErrorLineReachesTheUser(t *testing.T) {
	dir := shellAgy(t, `echo $$ > "$DIR/pid"
echo "warming up" >&2
while [ ! -e "$DIR/seen" ]; do sleep 0.01; done
exec 1>&-
echo "the account is not eligible" >&2
exit 1
`)
	old := log.Writer()
	log.SetOutput(heldLog{seen: filepath.Join(dir, "seen"), release: func() bool {
		data, _ := os.ReadFile(filepath.Join(dir, "pid"))
		pid, _ := strconv.Atoi(strings.TrimSpace(string(data)))
		// 进程收掉之后管道才关：等 Wait 整个做完，没读到的内容就真的丢了。
		return pid > 0 && errors.Is(syscall.Kill(pid, 0), syscall.ESRCH) && !someGoroutine("(*Cmd).Wait(") ||
			someGoroutine("startACP", "sync.(*WaitGroup).Wait")
	}})
	defer log.SetOutput(old)
	client, err := startACP(nil, "", nil, 0)
	if err != nil {
		t.Fatal(err)
	}
	_, err = client.call(context.Background(), "initialize", nil, hangLimit, nil)
	client.close()
	if err == nil || !strings.Contains(err.Error(), "the account is not eligible") {
		t.Fatalf("报给用户的原因 = %v", err)
	}
}
