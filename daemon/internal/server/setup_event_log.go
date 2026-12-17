package server

import (
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"sync"
)

const (
	autoRunSetupEnv   = "WGSEXTRACT_GUI_AUTO_RUN_SETUP"
	setupEventsLogEnv = "WGSEXTRACT_GUI_SETUP_EVENTS_LOG"
)

// autoRunSetupEnabled reports whether the Tauri lifecycle harness requested
// automatic first-launch setup via WGSEXTRACT_GUI_AUTO_RUN_SETUP.
func autoRunSetupEnabled() bool {
	switch strings.ToLower(strings.TrimSpace(os.Getenv(autoRunSetupEnv))) {
	case "1", "true", "yes", "on":
		return true
	default:
		return false
	}
}

// setupEventLog appends NDJSON setup/uninstall events to WGSEXTRACT_GUI_SETUP_EVENTS_LOG
// when configured, creating parent directories and truncating each path once per server lifetime.
type setupEventLog struct {
	mu          sync.Mutex
	initialized map[string]struct{}
}

func (l *setupEventLog) append(event any) {
	logPath := os.Getenv(setupEventsLogEnv)
	if logPath == "" {
		return
	}
	encoded, err := json.Marshal(event)
	if err != nil {
		fmt.Fprintf(os.Stderr, "Could not encode setup event log %q: %v\n", logPath, err)
		return
	}
	encoded = append(encoded, '\n')

	l.mu.Lock()
	defer l.mu.Unlock()

	if l.initialized == nil {
		l.initialized = make(map[string]struct{})
	}
	if _, ok := l.initialized[logPath]; !ok {
		if err := os.MkdirAll(filepath.Dir(logPath), 0o755); err != nil {
			fmt.Fprintf(os.Stderr, "Could not write setup event log %q: %v\n", logPath, err)
			return
		}
		if err := os.WriteFile(logPath, nil, 0o600); err != nil {
			fmt.Fprintf(os.Stderr, "Could not write setup event log %q: %v\n", logPath, err)
			return
		}
		l.initialized[logPath] = struct{}{}
	}
	f, err := os.OpenFile(logPath, os.O_CREATE|os.O_WRONLY|os.O_APPEND, 0o600)
	if err != nil {
		fmt.Fprintf(os.Stderr, "Could not write setup event log %q: %v\n", logPath, err)
		return
	}
	_, writeErr := f.Write(encoded)
	closeErr := f.Close()
	if writeErr != nil {
		fmt.Fprintf(os.Stderr, "Could not write setup event log %q: %v\n", logPath, writeErr)
	} else if closeErr != nil {
		fmt.Fprintf(os.Stderr, "Could not write setup event log %q: %v\n", logPath, closeErr)
	}
}
