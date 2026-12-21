package main

import (
	"bytes"
	"errors"
	"fmt"
	"hash/crc32"
	"io"
	"os"
	"runtime"
	"strings"
	"testing"
	"time"
)

// finishPromptly runs f, fails the test if it has not returned within a
// few seconds, and checks that it left no goroutines behind.
func finishPromptly(t *testing.T, f func() error) error {
	t.Helper()
	before := runtime.NumGoroutine()
	result := make(chan error, 1)
	go func() { result <- f() }()
	var err error
	select {
	case err = <-result:
	case <-time.After(10 * time.Second):
		t.Fatal("pipeline still running after a failure")
	}
	// Goroutines that exited may take a moment to be counted out.
	deadline := time.Now().Add(2 * time.Second)
	for runtime.NumGoroutine() > before && time.Now().Before(deadline) {
		time.Sleep(time.Millisecond)
	}
	if n := runtime.NumGoroutine(); n > before {
		t.Fatalf("%d goroutines left running", n-before)
	}
	return err
}

// openPipe returns an in-memory pipe, or with file set an operating system
// pipe, as the command reads from a FIFO.
func openPipe(t *testing.T, file bool) (io.Reader, io.WriteCloser) {
	t.Helper()
	if !file {
		return io.Pipe()
	}
	r, w, err := os.Pipe()
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { r.Close() })
	return r, w
}

// A block that fails to restore must stop the reader even while it waits
// for the next frame on an input that stays open.
func TestRestoreStopsOnBadBlockWithOpenInput(t *testing.T) {
	for _, tc := range []struct {
		procs int
		file  bool
	}{{1, false}, {2, false}, {4, false}, {1, true}, {2, true}, {4, true}} {
		procs := tc.procs
		t.Run(fmt.Sprint(procs, tc.file), func(t *testing.T) {
			defer runtime.GOMAXPROCS(runtime.GOMAXPROCS(procs))
			data := bytes.Clone(golden(t))
			const header = len(magic) + 2
			frame := data[header:]
			n := le.Uint32(frame)
			payload := frame[8 : 8+n]
			le.PutUint32(payload, maxRecords+1)
			le.PutUint32(frame[4:], crc32.ChecksumIEEE(payload))
			src, w := openPipe(t, tc.file)
			defer w.Close()
			wrote := make(chan struct{})
			err := finishPromptly(t, func() error {
				go func() {
					defer close(wrote)
					w.Write(data[:header+8+int(n)])
				}()
				err := decode(src, []io.Writer{io.Discard, io.Discard}, nil)
				<-wrote
				return err
			})
			if !errors.Is(err, corrupt) {
				t.Fatalf("error %v, want %v", err, corrupt)
			}
		})
	}
}

type failingWriter struct {
	writes int
	err    error
}

func (w *failingWriter) Write(b []byte) (int, error) {
	if w.writes == 0 {
		return 0, w.err
	}
	w.writes--
	return len(b), nil
}

// An output error must stop encoding even while the reader waits for more
// FASTQ on an input that stays open.
func TestEncodeStopsOnOutputErrorWithOpenInput(t *testing.T) {
	for _, tc := range []struct {
		procs int
		file  bool
	}{{1, false}, {2, false}, {4, false}, {1, true}, {2, true}, {4, true}} {
		procs := tc.procs
		t.Run(fmt.Sprint(procs, tc.file), func(t *testing.T) {
			defer runtime.GOMAXPROCS(runtime.GOMAXPROCS(procs))
			// One full block, then the first record of the next.
			fastq := strings.Repeat("@x\nT\n+\n!\n", maxRecords+1)
			src, w := openPipe(t, tc.file)
			defer w.Close()
			wrote := make(chan struct{})
			full := errors.New("disk full")
			err := finishPromptly(t, func() error {
				go func() {
					defer close(wrote)
					w.Write([]byte(fastq))
				}()
				// The header write succeeds and the first frame fails.
				err := encode([]io.Reader{src}, &failingWriter{writes: 1, err: full}, nil)
				<-wrote
				return err
			})
			if !errors.Is(err, full) {
				t.Fatalf("error %v, want %v", err, full)
			}
		})
	}
}
