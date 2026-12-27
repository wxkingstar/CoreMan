package main

import (
	"bufio"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"os"
	"os/exec"
	"runtime"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"
)

// 插话、停止、收尾会同时用到会话的 codex 进程。先后由用例决定：用例自己扮演已经做到一半的
// 那个（拿着锁），等另一个确实停下来等锁（没有锁时是已经做完）之后，再把剩下的一半做完。

// someGoroutine 有没有一个协程的调用栈同时包含这些内容。
func someGoroutine(parts ...string) bool {
	buf := make([]byte, 4<<20)
	buf = buf[:runtime.Stack(buf, true)]
	return slices.ContainsFunc(strings.Split(string(buf), "\n\n"), func(stack string) bool {
		return !slices.ContainsFunc(parts, func(part string) bool { return !strings.Contains(stack, part) })
	})
}

// inOwnProcess 让用例在单独的进程里跑：没有锁时 Go 会直接结束整个进程，这里把它变成一次失败。
// 返回 true 表示已经在那个进程里。
func inOwnProcess(t *testing.T) bool {
	t.Helper()
	const key = "TEST_IN_OWN_PROCESS"
	if os.Getenv(key) == t.Name() {
		return true
	}
	cmd := exec.Command(os.Args[0], "-test.run=^"+t.Name()+"$", "-test.count=1", "-test.timeout=60s")
	cmd.Env = append(os.Environ(), key+"="+t.Name())
	if out, err := cmd.CombinedOutput(); err != nil {
		reason, _, _ := strings.Cut(string(out), "\ngoroutine ")
		t.Fatalf("进程没有正常结束: %v\n%s", err, reason)
	}
	return false
}

// idleAppProc 是没有真的子进程的 codex；测试从返回的一端读到写给它的内容。
func idleAppProc(t *testing.T) (*appProc, *os.File) {
	t.Helper()
	fromDriver, stdin, err := os.Pipe()
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { fromDriver.Close(); stdin.Close() })
	return &appProc{stdin: stdin, stderr: &tailBuffer{limit: stderrTailBytes}, pending: map[string]chan appMessage{},
		exited: make(chan struct{}), reaped: make(chan struct{})}, fromDriver
}

// 同时发出的请求各拿各的回答。编号重了或等候表被写坏，插话会一直等到超时，或拿到别人的结果。
func TestRequestsToCodexGetTheirOwnAnswers(t *testing.T) {
	if !inOwnProcess(t) {
		return
	}
	p, fromDriver := idleAppProc(t)
	answers, stdout := io.Pipe()
	go p.read(answers)
	go func() {
		s := bufio.NewScanner(fromDriver)
		for s.Scan() {
			var msg appMessage
			if json.Unmarshal(s.Bytes(), &msg) == nil {
				fmt.Fprintf(stdout, `{"id":%s,"result":%s}`+"\n", msg.ID, msg.Params)
			}
		}
		stdout.Close()
	}()
	ctx, cancel := context.WithTimeout(context.Background(), hangLimit)
	defer cancel()
	ask := func(what string) {
		if got, err := p.call(ctx, "turn/steer", what); err != nil || string(got) != `"`+what+`"` {
			t.Errorf("%s 得到 %s %v", what, got, err)
		}
	}

	// 另一个请求刚取了编号，还没登记完。
	other := make(chan appMessage, 1)
	p.mu.Lock()
	id := p.nextID + 1
	over := make(chan struct{})
	go func() { defer close(over); ask("second") }()
	waitUntilTrue(t, "第二个请求停在锁上", func() bool { return p.nextID >= id || someGoroutine("[sync.", "(*appProc).call(") })
	p.nextID = id
	p.pending[fmt.Sprint(id)] = other
	p.mu.Unlock()
	<-over
	if len(other) > 0 {
		t.Error("两个请求用了同一个编号")
	}

	var wg sync.WaitGroup
	for i := range 8 {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for j := range 500 {
				ask(fmt.Sprint(i, "-", j))
				if t.Failed() {
					return
				}
			}
		}()
	}
	wg.Wait()
}

// 收尾关掉输入之前，正在写的那条消息要写完，codex 不能读到半条。
func TestClosingCodexWaitsForTheMessageBeingWritten(t *testing.T) {
	p, fromDriver := idleAppProc(t)
	text, _ := json.Marshal(strings.Repeat("x", 4<<20)) // 管道装不下，写到一半会停住
	written := make(chan error, 1)
	go func() { written <- p.write(appMessage{Method: "turn/steer", Params: text}) }()
	waitUntilTrue(t, "消息写到一半", func() bool { return someGoroutine("(*appProc).write(", "[IO wait") })
	closed := make(chan struct{})
	go func() { defer close(closed); p.closeStdin() }()
	waitUntilTrue(t, "关闭在等这条消息", func() bool {
		select {
		case <-closed:
			return true
		default:
			return someGoroutine("[sync.", "(*appProc).closeStdin(")
		}
	})
	got := make(chan []byte, 1)
	go func() { data, _ := io.ReadAll(fromDriver); got <- data }()
	select {
	case data := <-got:
		if err := <-written; err != nil || !json.Valid(data) {
			t.Fatalf("codex 只读到 %d 字节，写入结果 %v", len(data), err)
		}
	case <-time.After(hangLimit):
		t.Fatal("输入一直没有关上")
	}
}

// 驱动退出时正好有一轮答完、进程刚留下来备用：这个进程也要收掉。
func TestShutdownClosesAProcessThatIsJustBeingKept(t *testing.T) {
	p, fromDriver := idleAppProc(t)
	p.run = &appRun{} // 已经答完，停止它什么也不会发生
	p.mu.Lock()
	over := make(chan struct{})
	go func() { defer close(over); p.interrupt() }()
	waitUntilTrue(t, "退出停在锁上", func() bool {
		select {
		case <-over:
			return true
		default:
			return someGoroutine("[sync.", "(*appProc).interrupt(")
		}
	})
	p.run = nil
	p.mu.Unlock()
	<-over
	if err := fromDriver.SetReadDeadline(time.Now().Add(hangLimit)); err != nil {
		t.Fatal(err)
	}
	if _, err := fromDriver.Read(make([]byte, 1)); err != io.EOF {
		t.Fatalf("留下的 codex 没有收到结束: %v", err)
	}
}

// 一轮答完、进程正准备留下来备用时驱动开始退出：不能再留，否则没人来关它。
func TestShutdownDuringTheLastStepsOfATurnKeepsNothing(t *testing.T) {
	newWarmBench(t, reloaded, "")
	trimAfterTurn = func() {}
	p, fromDriver := idleAppProc(t)
	run := &appRun{proc: p, thread: "fresh-thread", finished: true}
	p.run = run
	answers, stdout := io.Pipe()
	defer stdout.Close()
	go p.read(answers)
	go func() {
		s := bufio.NewScanner(fromDriver)
		for s.Scan() {
			var msg appMessage
			if json.Unmarshal(s.Bytes(), &msg) != nil {
				continue
			}
			if msg.Method == "thread/unsubscribe" {
				p.interrupt()
			}
			fmt.Fprintf(stdout, `{"id":%s,"result":{"data":[]}}`+"\n", msg.ID)
		}
	}()
	result := keepWarm(p, run, &appTurn{SessionID: "s", ThreadID: "fresh-thread", Scope: "ann"})
	removeWarm(func(w *warmProc) bool { return w.proc == p })
	p.mu.Lock()
	stopping := p.stopping
	p.mu.Unlock()
	if !stopping {
		t.Fatal("没有走到收尾的最后一步")
	}
	if result {
		t.Fatal("驱动正在退出，进程却留了下来")
	}
}
