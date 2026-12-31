package main

import (
	"encoding/json"
	"fmt"
	"log"
	"net/http"
	"os/exec"
	"strings"
	"time"

	"clawrelay-api/pkg/openai"
	"clawrelay-api/pkg/proc"
)

// heartbeatInterval paces the SSE comment heartbeats (`: keepalive`) that keep
// idle-timeout proxies and clients from cutting a quiet stream. Package var so
// tests can shorten it.
var heartbeatInterval = 20 * time.Second

// abortExitGrace bounds how long an interrupted claude may take to stop its
// running command and exit after the turn's result.
var abortExitGrace = 5 * time.Second

// abortClaudeAndHarvestUsage 中断 V1 进程并在后台限时收割该轮 usage：
// SIGINT → 最多 10s 内解析残余行中的 result（modelUsage 有真实值）→
// stats.RecordTurn 记账（+日志）→ 等它自己退出，最多 abortExitGrace → KillGroup 兜底 + 排空。
//
// result 之后不能立刻杀：命令跑在各自的进程组里，KillGroup 够不着，要靠 claude 自己收
// （2.1.358 实测：result 在 0.02s 发出，命令约 0.2s 后停掉，claude 随即退出）。
//
// 实证依据（claude 2.1.199）：被 SIGINT 后 claude 仍会 emit result 事件
// （subtype=error_during_execution），bare usage 全 0，但 modelUsage 各条目带
// 真实 token 和 costUSD，顶层 total_cost_usd 也有值 —— 直接 KillGroup 会把这
// 一轮的消耗整个丢掉，这正是 V1 中断轮从不记账的根因。
func abortClaudeAndHarvestUsage(cmd *exec.Cmd, lines <-chan string, model, sessionID string) {
	proc.InterruptGroup(cmd)
	if harvestResult(lines, model, sessionID, 10*time.Second) {
		return // producer closed only after Wait; never kill a recycled PID
	}
	deadline := time.After(abortExitGrace)
waitExit:
	for {
		select {
		case _, ok := <-lines:
			if !ok {
				return
			}
		case <-deadline:
			break waitExit
		}
	}
	// Backstop kill (idempotent if SIGINT already ended it) and drain the
	// remaining lines so the producer goroutine reaches cmd.Wait(). Never
	// signal after the producer closed lines: the PID may be recycled.
	proc.KillGroup(cmd)
	for range lines { //nolint:revive // intentional drain
	}
}

// abortTurn stops the request's turn after the client left (or the turn
// asked the user a question). A process with background tasks running gets
// an interrupt over stdin — it ends the turn and the tasks, then the process
// exits — instead of SIGINT to its group; otherwise as before.
func abortTurn(handle *procHandle, lines <-chan string, model, sessionID string) {
	cmd := handle.abort()
	if cmd == nil {
		for range lines {
		}
		return
	}
	p := handle.current()
	if p == nil || p.stdin == nil || len(p.tasks.running()) == 0 {
		abortClaudeAndHarvestUsage(cmd, lines, model, sessionID)
		return
	}
	log.Printf("[live] session %s: request gone with background tasks running; interrupting", sessionID)
	if err := p.interrupt(); err != nil {
		abortClaudeAndHarvestUsage(cmd, lines, model, sessionID)
		return
	}
	if harvestResult(lines, model, sessionID, 10*time.Second) {
		return
	}
	// The result closed stdin; give the CLI a moment to exit on its own.
	select {
	case <-p.exited:
		for range lines { //nolint:revive // intentional drain
		}
		return
	case <-time.After(5 * time.Second):
	}
	proc.KillGroup(cmd)
	for range lines { //nolint:revive // intentional drain
	}
}

// harvestResult reads lines until the turn's result and records its usage.
// closed reports that lines ended (the process was already reaped).
func harvestResult(lines <-chan string, model, sessionID string, timeout time.Duration) (closed bool) {
	deadline := time.After(timeout)
	for {
		select {
		case line, ok := <-lines:
			if !ok {
				return true
			}
			if line == "" {
				continue
			}
			var event claudeEvent
			if err := json.Unmarshal([]byte(line), &event); err != nil {
				continue
			}
			if event.Type != "result" {
				continue
			}
			meterResult(sessionID, &event)
			if pm := perModelCounts(&event, model); pm != nil {
				stats.RecordTurn(model, pm)
				log.Printf("interrupted-turn usage recorded: model=%s session=%s per_model=%+v total_cost=$%.4f",
					model, sessionID, pm, event.TotalCostUSD)
			}
			return false
		case <-deadline:
			log.Printf("interrupted-turn usage harvest timed out (%s): model=%s session=%s", timeout, model, sessionID)
			return false
		}
	}
}

// beginSSEHandshake sends the SSE response headers and the first `: ping`.
// ok=false after writing the standard 500 when the connection cannot stream.
func beginSSEHandshake(w http.ResponseWriter) (http.Flusher, *time.Ticker, bool) {
	flusher, isFlusher := w.(http.Flusher)
	if !isFlusher {
		// 部署/中间件问题：没有 flusher 做不了 SSE。头还没发，用标准 500。
		log.Printf("Streaming not supported")
		openai.WriteError(w, http.StatusInternalServerError, "server_error", "streaming unsupported by this connection")
		return nil, nil, false
	}

	w.Header().Set("Content-Type", "text/event-stream")
	w.Header().Set("Cache-Control", "no-cache")
	w.Header().Set("Connection", "keep-alive")
	w.Header().Set("X-Accel-Buffering", "no")
	w.WriteHeader(http.StatusOK)
	fmt.Fprintf(w, ": ping\n\n")
	flusher.Flush()

	return flusher, time.NewTicker(heartbeatInterval), true
}

// sseHandshake sends the SSE response headers and the first `: ping` BEFORE
// claude is ready. ready waits for the CLI's first stdout line (the resume
// sniff path even runs a whole first process), so a slow-starting or hung CLI
// used to leave the client with zero bytes — not even response headers — until
// its read timeout cut the connection (API client: sock_read=120s →
// "AI 连接出现错误"). Same approach as the V2 channel handler.
//
// Returns ok=false after cleaning up when streaming is unsupported. Once this
// returns ok=true the status code is out: every later failure must close the
// stream with an in-stream error chunk, not an HTTP error.
func sseHandshake(w http.ResponseWriter, ready <-chan error, handle *procHandle, lines <-chan string) (http.Flusher, *time.Ticker, bool) {
	flusher, ticker, ok := beginSSEHandshake(w)
	if !ok {
		// 后台等进程起来后杀掉排空。
		go func() {
			if err := <-ready; err == nil {
				if cmd := handle.abort(); cmd != nil {
					proc.KillGroup(cmd)
				}
			}
			for range lines {
			}
		}()
		return nil, nil, false
	}
	return flusher, ticker, true
}

// streamCompactionNotice tells the user why the turn is slow, then waits for
// the compaction job to finish while sending keepalive comments. false means
// the client went away; the compaction keeps running in the background.
func streamCompactionNotice(w http.ResponseWriter, r *http.Request, flusher http.Flusher, job *compactJob, chatID string, created int64, model string) bool {
	chunk := openai.ChatCompletionResponse{
		ID:      chatID,
		Object:  "chat.completion.chunk",
		Created: created,
		Model:   model,
		Choices: []openai.ChatCompletionChoice{{
			Index: 0,
			Delta: openai.NewChatMessage("assistant", compactingNotice),
		}},
	}
	data, _ := json.Marshal(chunk)
	fmt.Fprintf(w, "data: %s\n\n", data)
	flusher.Flush()
	return awaitCompaction(r.Context(), job, func() {
		fmt.Fprintf(w, ": keepalive\n\n")
		flusher.Flush()
	})
}

// streamCompactionPrelude opens the SSE stream ahead of claude when the resumed
// session needs compaction, emits the notice and waits the compaction out.
// opened says the headers are already sent; ok=false means the handler must
// stop (client gone or streaming unsupported).
func streamCompactionPrelude(w http.ResponseWriter, r *http.Request, args []string, chatID string, created int64, model, workingDir, sessionID string, maxContextTokens int, envVars map[string]string) (flusher http.Flusher, ticker *time.Ticker, opened, ok bool) {
	job := compactionJobFor(args, sessionID, workingDir, model, maxContextTokens, envVars)
	if job == nil {
		return nil, nil, false, true
	}
	flusher, ticker, ok = beginSSEHandshake(w)
	if !ok {
		return nil, nil, false, false
	}
	if !streamCompactionNotice(w, r, flusher, job, chatID, created, model) {
		ticker.Stop()
		return nil, nil, false, false
	}
	return flusher, ticker, true, true
}

// waitClaudeReady blocks until startClaudeStream's ready fires, keeping the
// (already-started) SSE stream alive with comment heartbeats and honoring
// client disconnects. Startup failures — fork error, zero-output crash,
// first-line watchdog kill, failed resume retry — are emitted as a visible
// in-stream error chunk + [DONE] (the status code is long gone), so the
// upstream client renders the reason instead of an empty reply or a timeout.
// Returns false when the handler must stop (error emitted or client gone).
func waitClaudeReady(w http.ResponseWriter, r *http.Request, flusher http.Flusher, heartbeatTicker *time.Ticker, ready <-chan error, handle *procHandle, lines <-chan string, chatID string, created int64, model, sessionID string) bool {
	for {
		select {
		case err := <-ready:
			if err != nil {
				log.Printf("claude startup failed: chat=%s session=%s: %v", chatID, sessionID, err)
				emitStreamError(w, flusher, chatID, created, model, sessionID, err.Error())
				sessionStore.LogDone(sessionID, nil)
				for range lines {
				}
				return false
			}
			return true
		case <-heartbeatTicker.C:
			fmt.Fprintf(w, ": keepalive\n\n")
			flusher.Flush()
		case <-r.Context().Done():
			// Client gone while claude was still starting: same treatment as a
			// mid-stream disconnect.
			if cmd := handle.abort(); cmd != nil {
				abortClaudeAndHarvestUsage(cmd, lines, model, sessionID)
			} else {
				for range lines {
				}
			}
			return false
		}
	}
}

// handleStreamResponse streams Claude output without tool-call detection.
// Used when no tools are defined in the request (fast path). The stream-json →
// OpenAI SSE translation is delegated to sseTranslator (shared with the
// channel-mode handler); this function owns only the per-request process
// lifecycle, heartbeats and disconnect handling.
func handleStreamResponse(w http.ResponseWriter, r *http.Request, args []string, prompt, chatID string, created int64, model string, includeUsage bool, workingDir string, envVars map[string]string, sessionID string, maxContextTokens int) {
	handleStreamResponseLive(w, r, args, prompt, chatID, created, model, includeUsage, workingDir, envVars, sessionID, nil, maxContextTokens)
}

// handleStreamResponseLive is handleStreamResponse with live set: the process
// keeps stdin open, so the turn takes more messages (see steer.go). With a
// deadline it also has a background phase: the stream reports background task
// changes, and a turn that ends with background tasks running hands the
// process to the live registry (see live.go). Without one stdin is closed at
// the result, and the CLI then waits for such tasks and reports on them as if
// it had been closed after the first message (verified on 2.1.353).
func handleStreamResponseLive(w http.ResponseWriter, r *http.Request, args []string, prompt, chatID string, created int64, model string, includeUsage bool, workingDir string, envVars map[string]string, sessionID string, live *liveStart, maxContextTokens int) {
	flusher, heartbeatTicker, preopened, ok := streamCompactionPrelude(w, r, args, chatID, created, model, workingDir, sessionID, maxContextTokens, envVars)
	if !ok {
		return
	}
	lines, ready, handle := startClaudeStreamOpts(args, prompt, workingDir, envVars, live != nil)
	if live != nil {
		defer registerSteer(sessionID, handle)()
	}

	if !preopened {
		flusher, heartbeatTicker, ok = sseHandshake(w, ready, handle, lines)
		if !ok {
			return
		}
	}
	defer heartbeatTicker.Stop()

	// Disconnect handling is inline in the loops below (single goroutine
	// watching ctx), so there is no watcher/loop race on ctx.

	if !waitClaudeReady(w, r, flusher, heartbeatTicker, ready, handle, lines, chatID, created, model, sessionID) {
		return
	}

	t := newSSETranslator(chatID, created, model, sessionID, identityMeter{}, "")
	t.private = openai.PersonalPrivate(envVars)

	var frames *taskFrames
	if live != nil {
		t.proc = handle.current()
	}
	if live != nil && live.deadline > 0 {
		frames = newTaskFrames(t.proc.tasks)
		defer frames.stop()
	}

processLines:
	for {
		var line string
		var ok bool
		select {
		case <-r.Context().Done():
			// disconnect (= upstream stop): SIGINT + harvest the aborted turn's
			// usage before the backstop kill (A3).
			abortTurn(handle, lines, model, sessionID)
			return
		case <-heartbeatTicker.C:
			fmt.Fprintf(w, ": keepalive\n\n")
			flusher.Flush()
			continue
		case <-frames.due():
			if b := frames.poll(true); b != nil {
				w.Write(b)
				flusher.Flush()
			}
			continue
		case line, ok = <-lines:
			if !ok {
				break processLines
			}
		}
		if line == "" {
			continue
		}

		if live != nil {
			var d resultDecision
			if typ, _ := lineHead(line); typ == "result" {
				d = t.proc.takeResult()
			}
			t.more = d.more
			if d.open && !d.more && live.deadline == 0 {
				t.proc.closeStdin()
			} else if d.open && !d.more {
				// The turn is over but background tasks still run: answer now
				// and leave the process to the session's background phase.
				p := t.proc
				tasks, sent := p.tasks.snapshot()
				w.Write(runtimeFrame("background", map[string]any{"tasks": tasksOrEmpty(tasks), "deadline": live.deadline}))
				flusher.Flush()
				t.feed(w, flusher, line, includeUsage)
				t.flushAggLog()
				sessionStore.LogDone(sessionID, t.StreamUsage())
				startLive(sessionID, p, lines, model, live, sent)
				fmt.Fprintf(w, "data: [DONE]\n\n")
				flusher.Flush()
				return
			}
		}

		if t.feed(w, flusher, line, includeUsage) == outcomeAskUserDone {
			if cmd := handle.abort(); cmd != nil && cmd.Process != nil {
				log.Printf("[ASK_USER_QUESTION] interrupting Claude process group pid=%d (usage harvest, then kill)", cmd.Process.Pid)
			}
			abortTurn(handle, lines, model, sessionID)
			return
		}
		if b := frames.poll(false); b != nil {
			w.Write(b)
			flusher.Flush()
		}
	}

	t.flushAggLog()
	// Process exited without a result event (crash / scanner truncation): give
	// the client a terminal finish chunk before [DONE] (A2).
	t.EmitFinishIfNoResult(w, flusher, handle.current())
	sessionStore.LogDone(sessionID, t.StreamUsage())

	fmt.Fprintf(w, "data: [DONE]\n\n")
	flusher.Flush()
}

// handleBufferedStreamResponse streams text deltas in real-time while also
// collecting full output text to detect tool calls at the end. Used when
// tools are defined in the request.
func handleBufferedStreamResponse(w http.ResponseWriter, r *http.Request, args []string, prompt, chatID string, created int64, model string, includeUsage bool, workingDir string, envVars map[string]string, sessionID string, maxContextTokens int) {
	flusher, heartbeatTicker, preopened, ok := streamCompactionPrelude(w, r, args, chatID, created, model, workingDir, sessionID, maxContextTokens, envVars)
	if !ok {
		return
	}
	lines, ready, handle := startClaudeStream(args, prompt, workingDir, envVars)

	if !preopened {
		flusher, heartbeatTicker, ok = sseHandshake(w, ready, handle, lines)
		if !ok {
			return
		}
	}
	defer heartbeatTicker.Stop()

	// Disconnect handling is inline in the loops below (single goroutine
	// watching ctx), so there is no watcher/loop race on ctx.

	if !waitClaudeReady(w, r, flusher, heartbeatTicker, ready, handle, lines, chatID, created, model, sessionID) {
		return
	}

	var fullText strings.Builder
	var filter toolCallFilter
	var streamDeltaSent bool
	var finalUsage *openai.UsageInfo
	var actualModel string
	sawResult := false
	sawRateLimit := false

	nativeTCs := map[int]*nativeToolCall{}
	var nativeTCOrder []int
	var askUserIdx int = -1

processLines:
	for {
		var line string
		var ok bool
		select {
		case <-r.Context().Done():
			// disconnect (= upstream stop): SIGINT + harvest the aborted turn's
			// usage before the backstop kill (A3).
			if cmd := handle.abort(); cmd != nil {
				abortClaudeAndHarvestUsage(cmd, lines, model, sessionID)
			} else {
				for range lines {
				}
			}
			return
		case <-heartbeatTicker.C:
			fmt.Fprintf(w, ": keepalive\n\n")
			flusher.Flush()
			continue
		case line, ok = <-lines:
			if !ok {
				break processLines
			}
		}
		if line == "" {
			continue
		}

		if openai.DebugLogging() && !openai.PersonalPrivate(envVars) {
			log.Printf("[BUFFERED STREAM RAW] %s", line)
		}

		var event claudeEvent
		if err := json.Unmarshal([]byte(line), &event); err != nil {
			log.Printf("Failed to parse claude event: %v", err)
			continue
		}
		noteAssistantContextUsage(sessionID, &event)
		if observed := event.observedModel(); observed != "" {
			actualModel = observed
		}
		noteTurnEvent(sessionID, &event)
		if rateLimits.observe(event.RateLimitInfo) {
			sawRateLimit = true
		}

		if event.Type == "stream_event" && event.Event != nil {
			var streamEvt streamAPIEvent
			if err := json.Unmarshal(event.Event, &streamEvt); err != nil {
				continue
			}

			switch streamEvt.Type {
			case "content_block_start":
				if streamEvt.ContentBlock != nil {
					var block streamContentBlock
					if err := json.Unmarshal(streamEvt.ContentBlock, &block); err == nil && block.Type == "tool_use" {
						tc := &nativeToolCall{ID: block.ID, Name: block.Name}
						nativeTCs[streamEvt.Index] = tc
						nativeTCOrder = append(nativeTCOrder, streamEvt.Index)
						log.Printf("[NATIVE TOOL_USE START] index=%d name=%s id=%s", streamEvt.Index, block.Name, block.ID)
						if block.Name == "AskUserQuestion" {
							askUserIdx = streamEvt.Index
							log.Printf("[ASK_USER_QUESTION] detected at index=%d", streamEvt.Index)
						}
					}
				}

			case "content_block_stop":
				if tc, ok := nativeTCs[streamEvt.Index]; ok {
					sessionStore.LogToolUse(sessionID, tc.Name, tc.ID, tc.Args.String())
				}
				if askUserIdx >= 0 && streamEvt.Index == askUserIdx {
					tc := nativeTCs[askUserIdx]
					log.Printf("[ASK_USER_QUESTION] complete, emitting tool_call and closing stream")

					toolCall := openai.ToolCall{
						ID:   tc.ID,
						Type: "function",
						Function: openai.ToolCallFunction{
							Name:      "AskUserQuestion",
							Arguments: tc.Args.String(),
						},
					}
					chunk := openai.ChatCompletionResponse{
						ID:      chatID,
						Object:  "chat.completion.chunk",
						Created: created,
						Model:   model,
						Choices: []openai.ChatCompletionChoice{{
							Index: 0,
							Delta: &openai.ChatMessage{Role: "assistant", ToolCalls: []openai.ToolCall{toolCall}},
						}},
					}
					data, _ := json.Marshal(chunk)
					fmt.Fprintf(w, "data: %s\n\n", data)
					flusher.Flush()

					finishReason := "stop"
					finishChunk := openai.ChatCompletionResponse{
						ID:           chatID,
						Object:       "chat.completion.chunk",
						Created:      created,
						Model:        model,
						XActualModel: actualModel,
						Choices: []openai.ChatCompletionChoice{
							{Index: 0, Delta: openai.NewChatMessage("", ""), FinishReason: &finishReason},
						},
					}
					data, _ = json.Marshal(finishChunk)
					fmt.Fprintf(w, "data: %s\n\n", data)
					flusher.Flush()

					fmt.Fprintf(w, "data: [DONE]\n\n")
					flusher.Flush()

					if cmd := handle.abort(); cmd != nil && cmd.Process != nil {
						log.Printf("[ASK_USER_QUESTION] interrupting Claude process group pid=%d (usage harvest, then kill)", cmd.Process.Pid)
						abortClaudeAndHarvestUsage(cmd, lines, model, sessionID)
					} else {
						for range lines {
						}
					}
					return
				}

			case "content_block_delta":
				if streamEvt.Delta != nil {
					var delta streamTextDelta
					if err := json.Unmarshal(streamEvt.Delta, &delta); err != nil {
						continue
					}
					switch delta.Type {
					case "text_delta":
						if delta.Text != "" {
							streamDeltaSent = true
							fullText.WriteString(delta.Text)
							sessionStore.LogDelta(sessionID, delta.Text)
							safeText := filter.Feed(delta.Text)
							if safeText != "" {
								log.Printf("[BUFFERED STREAM DELTA] %s", openai.PrivateContentPreview(safeText, 200, openai.PersonalPrivate(envVars)))
								chunk := openai.ChatCompletionResponse{
									ID:      chatID,
									Object:  "chat.completion.chunk",
									Created: created,
									Model:   model,
									Choices: []openai.ChatCompletionChoice{{
										Index: 0,
										Delta: openai.NewChatMessage("assistant", safeText),
									}},
								}
								data, _ := json.Marshal(chunk)
								fmt.Fprintf(w, "data: %s\n\n", data)
								flusher.Flush()
							}
						}
					case "input_json_delta":
						if tc, ok := nativeTCs[streamEvt.Index]; ok {
							tc.Args.WriteString(delta.PartialJSON)
						}
					}
				}
			}
			continue
		}

		if !streamDeltaSent && event.Type == "assistant" {
			text := extractTextFromEvent(&event)
			if text != "" {
				fullText.WriteString(text)
				sessionStore.LogDelta(sessionID, text)
				safeText := filter.Feed(text)
				if safeText != "" {
					log.Printf("[BUFFERED STREAM FALLBACK] %s", openai.PrivateContentPreview(safeText, 200, openai.PersonalPrivate(envVars)))
					chunk := openai.ChatCompletionResponse{
						ID:      chatID,
						Object:  "chat.completion.chunk",
						Created: created,
						Model:   model,
						Choices: []openai.ChatCompletionChoice{{
							Index: 0,
							Delta: openai.NewChatMessage("assistant", safeText),
						}},
					}
					data, _ := json.Marshal(chunk)
					fmt.Fprintf(w, "data: %s\n\n", data)
					flusher.Flush()
				}
			}
		}

		if event.Type == "result" {
			sawResult = true
			meterResult(sessionID, &event)
			// Mirror translate.go's error transparency: an error result whose
			// explanation only lives in Result (nothing streamed yet) must be
			// surfaced as a content delta, or the turn ends cleanly but empty —
			// this path is hit by resume-sniff-forwarded error results too.
			if event.IsError || strings.HasPrefix(event.Subtype, "error") {
				if event.Result == "" {
					event.Result = "Claude execution failed: " + event.Subtype
				}
				log.Printf("result reports error (buffered path): subtype=%s is_error=%v chat=%s session=%s",
					event.Subtype, event.IsError, chatID, sessionID)
				sessionStore.LogError(sessionID, event.Result)
				chunk := openai.ChatCompletionResponse{
					ID: chatID, Object: "chat.completion.chunk", Created: created, Model: model,
					Choices: []openai.ChatCompletionChoice{{
						Index: 0,
						Delta: openai.NewChatMessage("assistant", "⚠️ "+event.Result),
					}},
					XRelayError: true,
				}
				data, _ := json.Marshal(chunk)
				fmt.Fprintf(w, "data: %s\n\n", data)
				flusher.Flush()
			}
			if event.Result != "" {
				fullText.Reset()
				fullText.WriteString(event.Result)
			}
			if eu := effectiveUsage(&event); eu != nil {
				finalUsage = openai.BuildUsageInfo(eu.InputTokens, eu.OutputTokens, eu.CacheReadInputTokens, eu.CacheCreationInputTokens)
				// V1 每请求进程：按实际消费模型归属（A4）；下游 usage chunk 仍用聚合值。
				stats.RecordTurn(model, perModelCounts(&event, model))
				log.Printf("Token usage: model=%s input=%d output=%d cache_read=%d cache_create=%d cost=$%.4f (per-model attribution, models=%d)",
					model, eu.InputTokens, eu.OutputTokens,
					eu.CacheReadInputTokens, eu.CacheCreationInputTokens, event.TotalCostUSD,
					len(event.ModelUsage))
			}
		}
	}

	if !sawResult {
		emitStreamError(w, flusher, chatID, created, model, sessionID, "incomplete_result: Claude exited without result"+handle.current().outputNote())
		sessionStore.LogDone(sessionID, finalUsage)
		return
	}
	if remaining, _ := filter.Finish(); remaining != "" && !strings.HasPrefix(remaining, "<tool_call") {
		chunk := openai.ChatCompletionResponse{
			ID:      chatID,
			Object:  "chat.completion.chunk",
			Created: created,
			Model:   model,
			Choices: []openai.ChatCompletionChoice{{
				Index: 0,
				Delta: openai.NewChatMessage("assistant", remaining),
			}},
		}
		data, _ := json.Marshal(chunk)
		fmt.Fprintf(w, "data: %s\n\n", data)
		flusher.Flush()
	}

	var toolCalls []openai.ToolCall
	for _, idx := range nativeTCOrder {
		tc := nativeTCs[idx]
		summary, _ := toolCallDetail(tc.Name, []byte(tc.Args.String()))
		toolCalls = append(toolCalls, openai.ToolCall{
			ID:   tc.ID,
			Type: "function",
			Function: openai.ToolCallFunction{
				Name:      tc.Name,
				Arguments: tc.Args.String(),
			},
			Summary: summary,
		})
	}
	if len(toolCalls) > 0 {
		log.Printf("Detected %d native tool_use calls", len(toolCalls))
	} else {
		collected := fullText.String()
		_, toolCalls = parseToolCalls(collected)
		if len(toolCalls) > 0 {
			log.Printf("Detected %d XML tool calls (fallback)", len(toolCalls))
		}
	}

	if len(toolCalls) > 0 {
		for _, tc := range toolCalls {
			chunk := openai.ChatCompletionResponse{
				ID:      chatID,
				Object:  "chat.completion.chunk",
				Created: created,
				Model:   model,
				Choices: []openai.ChatCompletionChoice{{
					Index: 0,
					Delta: &openai.ChatMessage{Role: "assistant", ToolCalls: []openai.ToolCall{tc}},
				}},
			}
			data, _ := json.Marshal(chunk)
			fmt.Fprintf(w, "data: %s\n\n", data)
			flusher.Flush()
		}

		finishReason := "tool_calls"
		finishChunk := openai.ChatCompletionResponse{
			ID:           chatID,
			Object:       "chat.completion.chunk",
			Created:      created,
			Model:        model,
			XActualModel: actualModel,
			Choices: []openai.ChatCompletionChoice{
				{Index: 0, Delta: openai.NewChatMessage("", ""), FinishReason: &finishReason},
			},
		}
		data, _ := json.Marshal(finishChunk)
		fmt.Fprintf(w, "data: %s\n\n", data)
		flusher.Flush()
	} else {
		finishReason := "stop"
		finishChunk := openai.ChatCompletionResponse{
			ID:           chatID,
			Object:       "chat.completion.chunk",
			Created:      created,
			Model:        model,
			XActualModel: actualModel,
			Choices: []openai.ChatCompletionChoice{
				{Index: 0, Delta: openai.NewChatMessage("", ""), FinishReason: &finishReason},
			},
		}
		data, _ := json.Marshal(finishChunk)
		fmt.Fprintf(w, "data: %s\n\n", data)
		flusher.Flush()
	}

	if includeUsage && finalUsage != nil {
		usageChunk := openai.ChatCompletionResponse{
			ID:          chatID,
			Object:      "chat.completion.chunk",
			Created:     created,
			Model:       model,
			Choices:     []openai.ChatCompletionChoice{},
			Usage:       finalUsage,
			XRateLimits: requestRateLimits(sawRateLimit),
		}
		data, _ := json.Marshal(usageChunk)
		fmt.Fprintf(w, "data: %s\n\n", data)
		flusher.Flush()
	}

	sessionStore.LogDone(sessionID, finalUsage)

	fmt.Fprintf(w, "data: [DONE]\n\n")
	flusher.Flush()
}

// handleNonStreamResponse runs Claude to completion and returns one JSON
// response (as opposed to SSE chunks).
func handleNonStreamResponse(w http.ResponseWriter, r *http.Request, args []string, prompt, chatID string, created int64, model string, hasTools bool, workingDir string, envVars map[string]string, sessionID string, maxContextTokens int) {
	if job := compactionJobFor(args, sessionID, workingDir, model, maxContextTokens, envVars); job != nil {
		if !awaitCompaction(r.Context(), job, nil) {
			return
		}
	}
	events, lastText, result, usage, rawUsage, costUSD, err := runClaude(args, prompt, workingDir, envVars)
	if err != nil {
		sessionStore.LogError(sessionID, err.Error())
		sessionStore.LogDone(sessionID, nil)
		openai.WriteError(w, http.StatusInternalServerError, "server_error", err.Error())
		return
	}

	fullText := lastText
	if result != "" {
		fullText = result
	}

	if rawUsage != nil {
		// V1 每请求进程：从收集到的事件里找 result，按实际消费模型归属（A4）。
		var resultEv *claudeEvent
		for i := range events {
			if events[i].Type == "result" {
				resultEv = &events[i]
			}
		}
		stats.RecordTurn(model, perModelCounts(resultEv, model))
		log.Printf("Token usage: model=%s input=%d output=%d cache_read=%d cache_create=%d cost=$%.4f",
			model, rawUsage.InputTokens, rawUsage.OutputTokens,
			rawUsage.CacheReadInputTokens, rawUsage.CacheCreationInputTokens, costUSD)
	}

	var (
		finishReason string
		msg          *openai.ChatMessage
	)

	askUserCalls := extractAskUserQuestionCalls(events)
	if len(askUserCalls) > 0 {
		finishReason = "stop"
		msg = openai.NewChatMessage("assistant", fullText)
		msg.ToolCalls = askUserCalls
		log.Printf("Non-stream: detected AskUserQuestion, returning as tool_call with finish_reason=stop")
	} else if hasTools {
		toolCalls := extractNativeToolCalls(events)
		if len(toolCalls) > 0 {
			finishReason = "tool_calls"
			msg = openai.NewChatMessage("assistant", fullText)
			msg.ToolCalls = toolCalls
			log.Printf("Non-stream: detected %d native tool_use calls", len(toolCalls))
		} else {
			cleanText, xmlCalls := parseToolCalls(fullText)
			if len(xmlCalls) > 0 {
				finishReason = "tool_calls"
				msg = openai.NewChatMessage("assistant", cleanText)
				msg.ToolCalls = xmlCalls
				log.Printf("Non-stream: detected %d XML tool calls (fallback)", len(xmlCalls))
			} else {
				finishReason = "stop"
				msg = openai.NewChatMessage("assistant", fullText)
			}
		}
	} else {
		finishReason = "stop"
		msg = openai.NewChatMessage("assistant", fullText)
	}

	if msg == nil || (msg.ContentString() == "" && len(msg.ToolCalls) == 0) {
		sessionStore.LogError(sessionID, "Empty response from Claude")
		sessionStore.LogDone(sessionID, usage)
		openai.WriteError(w, http.StatusInternalServerError, "server_error", "Empty response from Claude")
		return
	}

	resp := openai.ChatCompletionResponse{
		ID:      chatID,
		Object:  "chat.completion",
		Created: created,
		Model:   model,
		Choices: []openai.ChatCompletionChoice{{
			Index:        0,
			Message:      msg,
			FinishReason: &finishReason,
		}},
		Usage: usage,
	}
	// A failed result (credits required, usage limit, API error) carries the
	// explanation as text; flag it so the health check does not count it as a reply.
	for i := range events {
		if events[i].Type == "result" && events[i].IsError {
			resp.XRelayError = true
		}
		if observed := events[i].observedModel(); observed != "" {
			resp.XActualModel = observed
		}
	}

	sessionStore.LogDelta(sessionID, fullText)
	sessionStore.LogDone(sessionID, usage)

	w.Header().Set("Content-Type", "application/json")
	json.NewEncoder(w).Encode(resp)
}

func emitStreamError(w http.ResponseWriter, flusher http.Flusher, chatID string, created int64, model, sessionID, msg string) {
	sessionStore.LogError(sessionID, msg)
	chunk := openai.ChatCompletionResponse{
		ID: chatID, Object: "chat.completion.chunk", Created: created, Model: model,
		Choices:     []openai.ChatCompletionChoice{{Index: 0, Delta: openai.NewChatMessage("assistant", "⚠️ "+msg)}},
		XRelayError: true,
	}
	data, _ := json.Marshal(chunk)
	fmt.Fprintf(w, "data: %s\n\n", data)

	finish := "stop"
	fin := openai.ChatCompletionResponse{
		ID: chatID, Object: "chat.completion.chunk", Created: created, Model: model,
		Choices:     []openai.ChatCompletionChoice{{Index: 0, Delta: openai.NewChatMessage("", ""), FinishReason: &finish}},
		XRelayError: true,
	}
	data, _ = json.Marshal(fin)
	fmt.Fprintf(w, "data: %s\n\n", data)
	fmt.Fprintf(w, "data: [DONE]\n\n")
	flusher.Flush()
}
