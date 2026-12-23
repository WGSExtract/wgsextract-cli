package server

import (
	"errors"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/runner"
)

// #2979: without a desktop launcher, a step started after Close would outlive the daemon.
func TestCloseRefusesLaterProcessLaunches(t *testing.T) {
	pm := runner.NewProcessManager(runner.ProcessManagerOptions{})
	srv, err := New(Config{ProcessManager: pm})
	if err != nil {
		t.Fatal(err)
	}
	_ = srv.Close()
	if _, err := pm.Start(t.Context(), "never-started", nil, runner.RunOptions{}); !errors.Is(err, runner.ErrProcessManagerClosed) {
		t.Fatalf("start after Close: %v, want %v", err, runner.ErrProcessManagerClosed)
	}
}
