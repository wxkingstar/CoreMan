package main

import (
	"context"
	"flag"
	"net"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

// TestSandboxedDriverProcess is no test of its own: started again with
// SANDBOXED_DRIVER set, the test binary is the driver, with the real main.
func TestSandboxedDriverProcess(t *testing.T) {
	if os.Getenv("SANDBOXED_DRIVER") == "" {
		return
	}
	os.Args = append([]string{"relay-codex"}, flag.Args()...)
	flag.CommandLine = flag.NewFlagSet(os.Args[0], flag.ExitOnError)
	main()
}

// A driver in an assistant's sandbox is started with the arguments of
// driver_command in runtime_daemon/sandbox.py. There is no way out of the
// sandbox but the given proxy, so codex has to be told about it.
func TestSandboxedDriverSendsCodexThroughTheProxy(t *testing.T) {
	// t.TempDir is too long for a socket's path on macOS.
	dir, err := os.MkdirTemp("", "cm-box-")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { os.RemoveAll(dir) })
	stub := "#!/bin/sh\necho \"$HTTP_PROXY $HTTPS_PROXY $http_proxy $https_proxy\" > \"$HOME/proxy\"\n"
	if err := os.WriteFile(filepath.Join(dir, "codex"), []byte(stub), 0o700); err != nil {
		t.Fatal(err)
	}
	const proxy = "http://127.0.0.1:3128"
	socket, output := filepath.Join(dir, "s"), filepath.Join(dir, "output")
	log, err := os.Create(output)
	if err != nil {
		t.Fatal(err)
	}
	defer log.Close()
	driver := exec.Command(os.Args[0], "-test.run=^TestSandboxedDriverProcess$", "-test.timeout=60s", "--",
		"--socket", socket, "--sessions-dir", filepath.Join(dir, "sessions"), "--log-file", "-", "--proxy", proxy)
	driver.Dir = dir
	driver.Env = []string{"SANDBOXED_DRIVER=1", "HOME=" + dir, "TMPDIR=" + dir, "PATH=" + dir + ":/bin:/usr/bin"}
	driver.Stdout, driver.Stderr = log, log
	if err := driver.Start(); err != nil {
		t.Fatal(err)
	}
	exited := make(chan struct{})
	go func() { _ = driver.Wait(); close(exited) }()
	t.Cleanup(func() { _ = driver.Process.Kill(); <-exited })

	client := &http.Client{Timeout: 10 * time.Second, Transport: &http.Transport{DisableKeepAlives: true, DialContext: func(ctx context.Context, _, _ string) (net.Conn, error) {
		return (&net.Dialer{}).DialContext(ctx, "unix", socket)
	}}}
	said := func() string { data, _ := os.ReadFile(output); return string(data) }
	for deadline := time.Now().Add(10 * time.Second); ; {
		resp, err := client.Get("http://runtime/health") // asks codex for its version
		if err == nil {
			resp.Body.Close()
			if resp.StatusCode != http.StatusOK {
				t.Fatalf("/health: %d\n%s", resp.StatusCode, said())
			}
			break
		}
		select {
		case <-exited:
			t.Fatalf("the driver did not take its arguments:\n%s", said())
		case <-time.After(20 * time.Millisecond):
		}
		if time.Now().After(deadline) {
			t.Fatalf("the driver does not answer: %v\n%s", err, said())
		}
	}
	got, _ := os.ReadFile(filepath.Join(dir, "proxy"))
	if want := strings.Join([]string{proxy, proxy, proxy, proxy}, " "); strings.TrimSpace(string(got)) != want {
		t.Errorf("codex got the proxies %q, want %q", strings.TrimSpace(string(got)), want)
	}
}
