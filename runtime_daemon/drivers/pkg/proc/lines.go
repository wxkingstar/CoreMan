package proc

import (
	"bufio"
	"errors"
	"fmt"
	"io"
	"time"
)

// maxLine bounds one line of a CLI's stdout. Images travel inside a line as
// base64, those of the user's message included.
const maxLine = 64 << 20

// stopGrace is how long a CLI whose output cannot be followed any more may
// take to end by itself.
const stopGrace = 5 * time.Second

// ReadLines calls each with every line of a CLI's stdout until it ends. A line
// over maxLine cannot be read, and with it the turn's end may be lost: the CLI
// is then asked to stop, killed if it does not, and the reason is returned.
// The pipe is drained until then, or a CLI blocked on writing would never exit.
// Call it before Wait. The line is only valid during the call.
func ReadLines(stdout io.Reader, stop, kill func(), each func(line []byte)) error {
	s := bufio.NewScanner(stdout)
	s.Buffer(make([]byte, 0, 64*1024), maxLine)
	for s.Scan() {
		each(s.Bytes())
	}
	err := s.Err()
	if err == nil {
		return nil
	}
	if errors.Is(err, bufio.ErrTooLong) {
		err = fmt.Errorf("a line of its output was over %d MB", maxLine>>20)
	}
	drained := make(chan struct{})
	go func() {
		defer close(drained)
		io.Copy(io.Discard, stdout) //nolint:errcheck // only to unblock the CLI
	}()
	timer := time.AfterFunc(stopGrace, kill)
	defer timer.Stop()
	stop()
	<-drained
	return err
}
