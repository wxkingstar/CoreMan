package main

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"log"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"testing"
	"time"

	"clawrelay-api/pkg/openai"
)

// 几个请求同时进入同一份状态的用例。先后由用例决定，不靠碰运气：用例自己扮演已经做到一半
// 的那个请求（拿着锁），等另一个确实停下来等锁（没有锁时是已经做完）之后，再把剩下的一半做完。

// someGoroutine 有没有一个协程的调用栈同时包含这些内容。
func someGoroutine(parts ...string) bool {
	buf := make([]byte, 4<<20)
	buf = buf[:runtime.Stack(buf, true)]
	return slices.ContainsFunc(strings.Split(string(buf), "\n\n"), func(stack string) bool {
		return !slices.ContainsFunc(parts, func(part string) bool { return !strings.Contains(stack, part) })
	})
}

// whileHalfway 拿着 mu 做完 first，让 other 在另一个协程里开始，等它停在锁上再做 rest。
func whileHalfway(t *testing.T, mu sync.Locker, first, other, rest func()) {
	t.Helper()
	mu.Lock()
	if first != nil {
		first()
	}
	header, over := make(chan string, 1), make(chan any, 1)
	go func() {
		defer func() { over <- recover() }()
		buf := make([]byte, 64)
		id, _, _ := strings.Cut(string(buf[:runtime.Stack(buf, false)]), "[") // "goroutine 7 "
		header <- id
		other()
	}()
	waiting := <-header + "[sync."
	waitFor(t, "另一个请求停在锁上", func() bool { return len(over) > 0 || someGoroutine(waiting) })
	rest()
	mu.Unlock()
	select {
	case failure := <-over:
		if failure != nil {
			t.Fatalf("另一个请求崩溃: %v", failure)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("锁放开之后另一个请求还停着")
	}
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

// memoryStdin 记下写给 claude 的内容；onWrite 在每次写入时先做。
type memoryStdin struct {
	bytes.Buffer
	closed  bool
	onWrite func()
}

func (m *memoryStdin) Write(b []byte) (int, error) {
	if m.onWrite != nil {
		m.onWrite()
	}
	return m.Buffer.Write(b)
}

func (m *memoryStdin) Close() error {
	m.closed = true
	return nil
}

// runningTurn 是正在回答的 claude，没有真的进程。
func runningTurn() (*claudeProc, *memoryStdin) {
	in := &memoryStdin{}
	return &claudeProc{stdin: in, tasks: newBGTracker(), turnOpen: true, exited: make(chan struct{})}, in
}

// 同时开始的两轮只查一次版本，后到的那轮用查到的结果。
func TestTurnsStartingTogetherCheckTheVersionOnce(t *testing.T) {
	useVersion(t, nil)
	checking, answer := make(chan struct{}, 2), make(chan struct{})
	var checks atomic.Int32
	detectVersion = func() []int {
		checks.Add(1)
		checking <- struct{}{}
		<-answer
		return []int{2, 1, 353}
	}
	results := make(chan bool, 2)
	start := func() { results <- takesPromptSnapshot() }
	go start()
	<-checking
	go start()
	waitFor(t, "第二轮等在版本检查外面", func() bool {
		return checks.Load() > 1 || someGoroutine("[sync.", "takesPromptSnapshot")
	})
	close(answer)
	for range 2 {
		select {
		case ok := <-results:
			if !ok {
				t.Error("有一轮没拿到版本，不会带上当前的系统提示词")
			}
		case <-time.After(5 * time.Second):
			t.Fatal("版本检查没有结束")
		}
	}
	if n := checks.Load(); n != 1 {
		t.Errorf("查了 %d 次版本", n)
	}
}

// 各会话的分叉点、插话登记都放在一张共用的表里。没有锁时 Go 会以 concurrent map writes
// 结束整个驱动，所有正在回答的会话一起断掉。
func TestManySessionsKeepTheirOwnTurnState(t *testing.T) {
	if !inOwnProcess(t) {
		return
	}
	const sessions, turns = 8, 4000
	eachSession := func(t *testing.T, f func(sid string)) {
		var wg sync.WaitGroup
		for i := range sessions {
			wg.Add(1)
			go func() {
				defer wg.Done()
				f(fmt.Sprintf("sess-%d", i))
			}()
		}
		wg.Wait()
	}
	t.Run("一轮做到哪", func(t *testing.T) {
		withForkState(t)
		eachSession(t, func(sid string) {
			for range turns {
				startTurn(sid)
				noteTurnEvent(sid, &claudeEvent{Type: "assistant", UUID: "u-" + sid})
			}
			noteTurnEvent(sid, &claudeEvent{Type: "result"})
			if got := lastTurnPoint(sid); got != "u-"+sid {
				t.Errorf("%s 的分叉点 = %q", sid, got)
			}
		})
	})
	t.Run("插话找到自己的那一轮", func(t *testing.T) {
		eachSession(t, func(sid string) {
			p, _ := runningTurn()
			p.sent = []*sentMessage{{steerID: "1"}} // 已经写过的插话不再写，只看找不找得到
			handle := &procHandle{proc: p}
			for range turns {
				unregister := registerSteer(sid, handle)
				if err := steer(sid, "1", *openai.NewChatMessage("user", "hi")); err != nil {
					t.Errorf("%s 正在回答，插话却报 %v", sid, err)
					return
				}
				unregister()
			}
			if err := steer(sid, "1", *openai.NewChatMessage("user", "hi")); !errors.Is(err, errNoTurn) {
				t.Errorf("%s 已经答完，插话却报 %v", sid, err)
			}
		})
	})
}

// 两轮前后脚时，各自只动自己的登记。
func TestTurnsDoNotTouchEachOther(t *testing.T) {
	t.Run("别的会话开始新一轮", func(t *testing.T) {
		withForkState(t)
		noteTurnEvent("s", &claudeEvent{Type: "assistant", UUID: "a1"})
		startTurn("other")
		noteTurnEvent("other", &claudeEvent{Type: "assistant", UUID: "b1"})
		noteTurnEvent("s", &claudeEvent{Type: "result"})
		if got := lastTurnPoint("s"); got != "a1" {
			t.Fatalf("分叉点 = %q，应为 a1", got)
		}
	})
	t.Run("上一轮收尾晚于下一轮开始", func(t *testing.T) {
		p, _ := runningTurn()
		p.sent = []*sentMessage{{steerID: "1"}}
		endPrevious := registerSteer("sess-next", &procHandle{})
		defer registerSteer("sess-next", &procHandle{proc: p})()
		endPrevious()
		if err := steer("sess-next", "1", *openai.NewChatMessage("user", "hi")); err != nil {
			t.Fatalf("新一轮正在回答，插话却报 %v", err)
		}
	})
}

// 一轮开头的消息由另一个协程写入，紧跟着的插话不能抢在它前面。
func TestSteerRightAfterLaunchFollowsTheFirstMessage(t *testing.T) {
	// 只有一个处理器时，没有锁的插话一定先写进去。
	defer runtime.GOMAXPROCS(runtime.GOMAXPROCS(1))
	writeFakeClaude(t, `cat > "$GOT"`)
	for try := range 3 {
		got := filepath.Join(t.TempDir(), fmt.Sprint(try))
		p, lines, result, err := launchClaude(nil, "first message\n", "", map[string]string{"GOT": got}, time.Minute, true)
		if err != nil {
			t.Fatal(err)
		}
		if err := p.steer("7", textPrompt("added later")); err != nil {
			t.Error(err)
		}
		p.closeStdin()
		collectAllLines(t, lines)
		<-result
		data, _ := os.ReadFile(got)
		first, later := strings.Index(string(data), "first message"), strings.Index(string(data), "added later")
		if first != 0 || later < first {
			t.Fatalf("claude 读到的顺序不对:\n%s", data)
		}
	}
}

// 正在写的一行没写完之前，别的指令要排在后面。
func TestLinesToClaudeWaitForTheOneBeingWritten(t *testing.T) {
	p, in := runningTurn()
	whileHalfway(t, &p.writeMu,
		func() { in.WriteString(`{"type":"user",`) },
		func() {
			if err := p.stopTask("t1"); err != nil {
				t.Error(err)
			}
		},
		func() { in.WriteString(`"uuid":"u1"}` + "\n") })
	rows := strings.Split(strings.TrimSpace(in.String()), "\n")
	if len(rows) != 2 || !json.Valid([]byte(rows[0])) || !json.Valid([]byte(rows[1])) || !strings.Contains(rows[1], `"stop_task"`) {
		t.Fatalf("两条指令混在一起:\n%s", in)
	}
}

// 插话、停止、后台接续都会撞上 claude 正好答完的那一刻。
func TestMessagesThatMeetTheEndOfATurn(t *testing.T) {
	t.Run("答完了就不再收插话", func(t *testing.T) {
		p, in := runningTurn()
		var err error
		whileHalfway(t, &p.mu, nil,
			func() { err = p.steer("7", textPrompt("too late")) },
			func() { p.turnOpen = false; p.closeStdinLocked() })
		if !errors.Is(err, errNoTurn) || in.Len() > 0 {
			t.Fatalf("没人会读的插话被当成收下了: err=%v 写入=%q", err, in)
		}
	})
	t.Run("同一条插话重发只写一次", func(t *testing.T) {
		p, in := runningTurn()
		var err error
		whileHalfway(t, &p.mu, nil,
			func() { err = p.steer("7", textPrompt("again")) },
			func() { p.addSentLocked("7") })
		if err != nil || in.Len() > 0 {
			t.Fatalf("claude 会读到两遍: err=%v 写入=%q", err, in)
		}
	})
	t.Run("先收下的插话要等它答完", func(t *testing.T) {
		p, in := runningTurn()
		whileHalfway(t, &p.mu, nil,
			func() { p.observe(`{"type":"result","subtype":"success"}`) },
			func() { p.addSentLocked("7") })
		if d := p.takeResult(); in.closed || !d.open || !d.more {
			t.Fatalf("收下的插话没人答: 关闭=%v 判断=%+v", in.closed, d)
		}
	})
	t.Run("插话还在写时答完也要等它", func(t *testing.T) {
		p, in := runningTurn()
		in.onWrite = func() { p.observe(`{"type":"result","subtype":"success"}`) }
		if err := p.steer("7", textPrompt("just in time")); err != nil {
			t.Fatal(err)
		}
		if d := p.takeResult(); in.closed || !d.more {
			t.Fatalf("写进去的插话没人答: 关闭=%v 判断=%+v", in.closed, d)
		}
	})
	t.Run("开始停止后不再接新消息", func(t *testing.T) {
		p, in := runningTurn()
		p.addSentLocked("7")
		open := false
		in.onWrite = func() { open = open || p.stdinOpen() }
		if err := p.interrupt(); err != nil || in.Len() == 0 {
			t.Fatalf("没有发出停止: %v %q", err, in)
		}
		if open {
			t.Fatal("撤回插话的时候还能接新消息，它会漏掉撤回")
		}
	})
	t.Run("停止时撤回刚收下的插话", func(t *testing.T) {
		p, in := runningTurn()
		var added *sentMessage
		whileHalfway(t, &p.mu, nil,
			func() { _ = p.interrupt() },
			func() { added = p.addSentLocked("7") })
		if cancel := strings.Index(in.String(), added.uuid); cancel < 0 || cancel > strings.Index(in.String(), `"interrupt"`) {
			t.Fatalf("停止之后 claude 还会去答这条插话:\n%s", in)
		}
	})
	t.Run("并入的消息不被同时到的插话挤掉", func(t *testing.T) {
		p, _ := runningTurn()
		var sent []*sentMessage
		whileHalfway(t, &p.mu,
			func() { sent = append(p.sent, &sentMessage{uuid: "u-steer", steerID: "7"}) },
			func() { p.beginTurn() },
			func() { p.sent = sent })
		p.observe(`{"type":"result","subtype":"success"}`)
		if d := p.takeResult(); !d.unjoined {
			t.Fatalf("上一轮的结果被当成并入消息的回答: %+v", d)
		}
	})
	t.Run("正在收尾的进程不再接新消息", func(t *testing.T) {
		p, _ := runningTurn()
		open := false
		whileHalfway(t, &p.mu, nil, func() { open = p.stdinOpen() }, func() { p.closeStdinLocked() })
		if open {
			t.Fatal("新消息会写给一个正在退出的 claude")
		}
	})
	t.Run("每个结果只用一次", func(t *testing.T) {
		p, _ := runningTurn()
		p.decisions = []resultDecision{{open: true, more: true}}
		var decisions []resultDecision
		var got resultDecision
		whileHalfway(t, &p.mu,
			func() { decisions = append(p.decisions, resultDecision{open: true}) },
			func() { got = p.takeResult() },
			func() { p.decisions = decisions })
		if next := p.takeResult(); !got.more || next.more {
			t.Fatalf("第一个结果 %+v，第二个 %+v", got, next)
		}
	})
	t.Run("正常收尾不报成崩溃", func(t *testing.T) {
		p, _ := runningTurn()
		whileHalfway(t, &p.mu, nil, func() { p.markExited(nil) }, func() { p.closeStdinLocked() })
		s := &liveSession{id: "sess-planned-end", p: p, done: make(chan struct{})}
		s.finish()
		if !strings.Contains(string(s.endFrame), `"state":"finished"`) {
			t.Fatalf("后台阶段的结局 = %s", s.endFrame)
		}
	})
}

// 平台随时会来取后台任务清单，claude 这时可能正在改它。
func TestTaskListIsReadWhole(t *testing.T) {
	twoTasks := func() *bgTracker {
		tasks := newBGTracker()
		for _, id := range []string{"t1", "t2"} {
			tasks.observe([]byte(`{"type":"system","subtype":"task_started","task_id":"` + id + `","is_backgrounded":true}`))
		}
		return tasks
	}
	for name, read := range map[string]func(*bgTracker) []string{
		"清单": func(tasks *bgTracker) (ids []string) {
			list, _ := tasks.snapshot()
			for _, task := range list {
				ids = append(ids, task.ID)
			}
			return ids
		},
		"还在跑的": (*bgTracker).running,
	} {
		t.Run(name, func(t *testing.T) {
			tasks := twoTasks()
			var got []string
			whileHalfway(t, &tasks.mu, // 正在去掉 t1
				func() { delete(tasks.tasks, "t1") },
				func() { got = read(tasks) },
				func() { tasks.order = []string{"t2"} })
			if !slices.Equal(got, []string{"t2"}) {
				t.Fatalf("读到 %v", got)
			}
		})
	}
	t.Run("报给平台的变化", func(t *testing.T) {
		tasks := twoTasks()
		frames := newTaskFrames(tasks)
		_, frames.sent = tasks.snapshot()
		var frame []byte
		whileHalfway(t, &tasks.mu,
			func() { tasks.tasks["t1"].Status = "completed" },
			func() { frame = frames.poll(false) },
			func() { tasks.version++ })
		if !strings.Contains(string(frame), `"status":"completed"`) {
			t.Fatalf("任务已经做完，没有报给平台: %q", frame)
		}
	})
	t.Run("读的时候不变", func(t *testing.T) {
		tasks := twoTasks()
		var ids []string
		whileHalfway(t, &tasks.mu,
			func() { ids = slices.Clone(tasks.order) },
			func() {
				tasks.observe([]byte(`{"type":"system","subtype":"task_started","task_id":"t1","parent_task_id":"t2"}`))
			},
			func() {
				for _, id := range ids {
					if tasks.tasks[id] == nil {
						t.Errorf("任务 %s 在清单读到一半时没了", id)
					}
				}
			})
		if list, _ := tasks.snapshot(); len(list) != 1 {
			t.Fatalf("t1 是 t2 的子任务，不该单独列出: %+v", list)
		}
	})
}

// 用户点停止时 claude 正好起来：要么停止收得掉它，要么它不许留下。
func TestStopMeetsTheLaunch(t *testing.T) {
	p := &claudeProc{cmd: &exec.Cmd{}}
	t.Run("进程先登记", func(t *testing.T) {
		h := &procHandle{}
		var stopped *exec.Cmd
		whileHalfway(t, &h.mu, nil, func() { stopped = h.abort() }, func() { h.cmd, h.proc = p.cmd, p })
		if stopped != p.cmd {
			t.Fatal("停止没拿到刚起来的进程，它会一直跑下去")
		}
	})
	t.Run("停止在先", func(t *testing.T) {
		h := &procHandle{}
		kept := true
		whileHalfway(t, &h.mu, nil, func() { kept = h.publish(p) }, func() { h.aborted = true })
		if kept {
			t.Fatal("停止之后起来的进程留了下来")
		}
	})
	t.Run("插话找到刚起来的进程", func(t *testing.T) {
		h := &procHandle{}
		var found *claudeProc
		whileHalfway(t, &h.mu, nil, func() { found = h.current() }, func() { h.cmd, h.proc = p.cmd, p })
		if found != p {
			t.Fatal("没找到正在登记的进程")
		}
	})
}

// 两个请求各带回一个额度窗口，后写的不能把先写的盖掉。
func TestQuotaFromTwoRequestsIsMerged(t *testing.T) {
	store := &rateLimitStore{}
	fiveHour := func() { store.snap = &rateLimitSnapshot{FiveHour: &quotaWindow{UsedPercentage: 40}} }
	whileHalfway(t, &store.mu, nil,
		func() { store.observe(json.RawMessage(`{"rateLimitType":"seven_day","utilization":0.7}`)) }, fiveHour)
	if got := store.snapshot(); got.FiveHour == nil || got.FiveHour.UsedPercentage != 40 || got.SevenDay == nil || got.SevenDay.UsedPercentage != 70 {
		t.Fatalf("额度 = %+v", got)
	}

	store = &rateLimitStore{}
	var read *rateLimitSnapshot
	whileHalfway(t, &store.mu, nil, func() { read = store.snapshot() }, fiveHour)
	if read == nil || read.FiveHour == nil {
		t.Fatalf("正在写入的额度没有报出去: %+v", read)
	}
}

// 同一会话的用量基线一次只由一轮改，否则前一轮的用量会再算一遍。
func TestUsageBaselineIsNotBilledTwice(t *testing.T) {
	usage := func(tokens int) map[string]claudeModelUsage {
		return map[string]claudeModelUsage{"m": {InputTokens: tokens}}
	}
	t.Run("两轮前后脚结束", func(t *testing.T) {
		withMeter(t)
		resumeMeter.store("s", meterSnapshot{Models: usage(100)})
		ev := result(claudeUsage{}, usage(300), 0)
		whileHalfway(t, &resumeMeter.mu, nil, func() { meterResult("s", ev) }, func() { resumeMeter.store("s", meterSnapshot{Models: usage(200)}) })
		if got := ev.ModelUsage["m"].InputTokens; got != 100 {
			t.Fatalf("这一轮记了 %d，应为 100", got)
		}
	})
	t.Run("源会话刚答完就分叉", func(t *testing.T) {
		withMeter(t)
		resumeMeter.store("src", meterSnapshot{Models: usage(100)})
		whileHalfway(t, &resumeMeter.mu, nil, func() { inheritMeter("new", "src") }, func() { resumeMeter.store("src", meterSnapshot{Models: usage(200)}) })
		ev := result(claudeUsage{}, usage(250), 0)
		meterResult("new", ev)
		if got := ev.ModelUsage["m"].InputTokens; got != 50 {
			t.Fatalf("分叉后的第一轮记了 %d，应为 50", got)
		}
	})
	t.Run("上一轮收尾后重开会话", func(t *testing.T) {
		withMeter(t)
		whileHalfway(t, &resumeMeter.mu, nil, func() { resetMeter("s") }, func() { resumeMeter.store("s", meterSnapshot{Models: usage(20)}) })
		ev := result(claudeUsage{}, usage(30), 0)
		meterResult("s", ev)
		if got := ev.ModelUsage["m"].InputTokens; got != 30 {
			t.Fatalf("新会话的第一轮记了 %d，应为 30", got)
		}
	})
}

// heldLog 停在 claude 的第一行错误输出上，直到 release 成立。
type heldLog struct {
	seen    string
	release func() bool
}

func (h heldLog) Write(b []byte) (int, error) {
	if strings.Contains(string(b), "Claude stderr: warming up") {
		_ = os.WriteFile(h.seen, nil, 0o600)
		for end := time.Now().Add(5 * time.Second); !h.release() && time.Now().Before(end); {
			time.Sleep(time.Millisecond)
		}
	}
	return len(b), nil
}

// 进程退出时错误输出可能还没读完，「会话不存在」就在最后一行：读完才能下结论。
func TestLastErrorLineIsReadBeforeTheVerdict(t *testing.T) {
	dir := t.TempDir()
	seen, pidFile := filepath.Join(dir, "seen"), filepath.Join(dir, "pid")
	writeFakeClaude(t, `case " $* " in
*" --resume "*)
  echo $$ > "$PIDFILE"
  echo "warming up" >&2
  while [ ! -e "$SEEN" ]; do sleep 0.01; done
  exec 1>&-
  echo "No conversation found with session ID: s" >&2
  exit 1 ;;
esac
`+replyOK)
	old := log.Writer()
	log.SetOutput(heldLog{seen: seen, release: func() bool {
		pid := recordedPid(pidFile)
		// 进程收掉之后管道才关：等 Wait 整个做完，没读到的内容就真的丢了。
		return pid > 0 && errors.Is(syscall.Kill(pid, 0), syscall.ESRCH) && !someGoroutine("(*Cmd).Wait(") ||
			someGoroutine("launchClaude", "sync.(*WaitGroup).Wait")
	}})
	defer log.SetOutput(old)
	lines, ready, _ := startClaudeStream([]string{"--resume", "s"}, "hi", "", map[string]string{"PIDFILE": pidFile, "SEEN": seen})
	if err := waitReadyErr(t, ready); err != nil {
		t.Fatalf("会话不存在时没有重开: %v", err)
	}
	if out := strings.Join(collectAllLines(t, lines), "\n"); !strings.Contains(out, `"result":"ok"`) {
		t.Fatalf("重开之后没有回答:\n%s", out)
	}
}
