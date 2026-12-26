package main

import (
	"context"
	"fmt"
	"net/http/httptest"
	"strings"
	"testing"
	"time"
)

// turnWithLine runs a turn whose tool returns an image of this size inline.
func turnWithLine(t *testing.T, bytes int) string {
	t.Helper()
	fakeOpencode(t, fmt.Sprintf(`cat >/dev/null
printf '{"type":"tool_use","sessionID":"ses_a","part":{"type":"tool","callID":"c","tool":"read","state":{"status":"completed","output":"'
head -c %d /dev/zero
echo '"}}}'
echo '{"type":"text","sessionID":"ses_a","part":{"type":"text","text":"I see the picture"}}'
echo '{"type":"step_finish","sessionID":"ses_a","part":{"reason":"stop","tokens":{"input":1,"output":1,"cache":{}}}}'
`, bytes))
	withSessionState(t)
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	defer cancel()
	rec := httptest.NewRecorder()
	handleStreamResponse(rec, httptest.NewRequest("POST", "/", nil).WithContext(ctx), opencodeInput{}, "r", 1, "m", false, "", nil, "s", nil)
	if ctx.Err() != nil {
		t.Fatal("the turn did not end by itself")
	}
	return rec.Body.String()
}

func TestLargeImageInAToolResultDoesNotEndTheTurn(t *testing.T) {
	if body := turnWithLine(t, 9<<20); !strings.Contains(body, "I see the picture") || !strings.Contains(body, `"finish_reason":"stop"`) {
		t.Fatalf("%.500s", body)
	}
}

func TestUnreadableLineFailsTheTurnWithTheReason(t *testing.T) {
	if body := turnWithLine(t, 65<<20); !strings.Contains(body, "a line of its output was over 64 MB") || !strings.Contains(body, `"finish_reason":"`) {
		t.Fatalf("%.500s", body)
	}
}
