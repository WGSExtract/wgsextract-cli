//go:build windows

package server

import (
	"encoding/json"
	"errors"
	"io"
	"os"
	"path/filepath"
	"strings"
	"syscall"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
)

func TestConfigReadOnlyRepairSerializesAtomicSavesWindows(t *testing.T) {
	for _, writer := range []string{"desktop", "remote access"} {
		t.Run(writer, func(t *testing.T) {
			cfg, path := configRepairFixture(t)
			reader, err := openConfigFile(path)
			if err != nil {
				t.Fatal(err)
			}
			defer reader.Close()
			// Pause repair after it takes the config lock but before it can
			// update the marker. Both save paths must wait on that config lock.
			settingsLock := holdForeignSettingsLock(t, cfg.AppSettingsFilePath)
			defer os.Remove(settingsLock)
			repaired := make(chan error, 1)
			go func() {
				_, err := (&Server{cfg: cfg}).repairConfigReadOnly(path)
				repaired <- err
			}()
			defer func() {
				_ = os.Remove(settingsLock)
				if repaired != nil {
					<-repaired
				}
			}()
			configLock := filepath.Join(filepath.Dir(path), "."+filepath.Base(path)+".lock")
			deadline := time.Now().Add(5 * time.Second)
			for {
				if _, err := os.Stat(configLock); err == nil {
					break
				}
				select {
				case err := <-repaired:
					repaired = nil
					t.Fatalf("repair ended before taking config lock: %v", err)
				default:
				}
				if time.Now().After(deadline) {
					t.Fatal("repair did not take config lock")
				}
				time.Sleep(time.Millisecond)
			}
			saved := make(chan error, 1)
			go func() {
				if writer == "remote access" {
					saved <- auth.WriteRemoteAccessConfig(path, false, "")
					return
				}
				saved <- auth.WithSettingsFileLock(path, func(target string) error {
					return writeConfigTOMLDocAtomically(target, map[string]any{"cpu_threads": 3})
				})
			}()
			defer func() {
				_ = os.Remove(settingsLock)
				if saved != nil {
					<-saved
				}
			}()
			select {
			case err := <-saved:
				saved = nil
				t.Fatalf("save completed while repair held config lock: %v", err)
			case <-time.After(100 * time.Millisecond):
			}
			// A polling lock reader may briefly deny deletion on Windows.
			// Keep retries well below repair's one-second acquisition timeout.
			deadline = time.Now().Add(200 * time.Millisecond)
			for {
				err := os.Remove(settingsLock)
				if err == nil {
					break
				}
				if (!errors.Is(err, syscall.Errno(32)) && !errors.Is(err, syscall.ERROR_ACCESS_DENIED)) || time.Now().After(deadline) {
					t.Fatal(err)
				}
				time.Sleep(5 * time.Millisecond)
			}
			err = <-repaired
			repaired = nil
			if err != nil {
				t.Fatal(err)
			}
			err = <-saved
			saved = nil
			if err != nil {
				t.Fatalf("save after repair: %v", err)
			}
			old, err := io.ReadAll(reader)
			if err != nil || string(old) != "cpu_threads = 2\n" {
				t.Fatalf("existing reader: %q (%v)", old, err)
			}
			want := "cpu_threads = 3\n"
			if writer == "remote access" {
				want = "cpu_threads = 2\n\n[remote_access]\nenabled = false\n"
			}
			current, err := os.ReadFile(path)
			if err != nil || string(current) != want {
				t.Fatalf("saved config: got %q, want %q (%v)", current, want, err)
			}
			info, err := os.Stat(path)
			if err != nil || info.Mode().Perm()&0o200 == 0 {
				t.Fatalf("saved config is not writable: %v (%v)", info, err)
			}
		})
	}
}

func holdForeignSettingsLock(t *testing.T, path string) string {
	t.Helper()
	host, err := os.Hostname()
	if err != nil {
		t.Fatal(err)
	}
	record, err := json.Marshal(map[string]any{"pid": 1, "host": host + "-another-host", "token": "startup-contention"})
	if err != nil {
		t.Fatal(err)
	}
	lock := filepath.Join(filepath.Dir(path), "."+filepath.Base(path)+".lock")
	if err := os.WriteFile(lock, record, 0o600); err != nil {
		t.Fatal(err)
	}
	return lock
}

func newRepairServerWithDeadline(t *testing.T, cfg Config, release func()) *Server {
	t.Helper()
	type result struct {
		srv *Server
		err error
	}
	done := make(chan result, 1)
	start := time.Now()
	go func() {
		srv, err := New(cfg)
		done <- result{srv, err}
	}()
	select {
	case got := <-done:
		if got.err != nil {
			t.Fatal(got.err)
		}
		t.Cleanup(func() { _ = got.srv.Close() })
		t.Logf("New returned after %s", time.Since(start))
		return got.srv
	case <-time.After(5 * time.Second):
		// Release the fixture locks and drain New before failing, rather than
		// leave a background repair writing into a removed temporary directory.
		release()
		got := <-done
		if got.srv != nil {
			_ = got.srv.Close()
		}
		t.Fatal("startup exceeded 5 seconds while a repair lock was held")
		return nil
	}
}

func TestStartupConfigReadOnlyRepairLockContentionWindows(t *testing.T) {
	for _, locked := range []string{"config", "app settings"} {
		for _, writable := range []bool{false, true} {
			name := locked + "/read-only"
			if writable {
				name = locked + "/writable"
			}
			t.Run(name, func(t *testing.T) {
				cfg, path := configRepairFixture(t)
				if writable {
					if err := os.Chmod(path, 0o600); err != nil {
						t.Fatal(err)
					}
				}
				const settings = "{\"existingPreference\":true}\n"
				if err := os.WriteFile(cfg.AppSettingsFilePath, []byte(settings), 0o600); err != nil {
					t.Fatal(err)
				}
				target := path
				if locked == "app settings" {
					target = cfg.AppSettingsFilePath
				}
				lock := holdForeignSettingsLock(t, target)
				release := func() { _ = os.Remove(lock) }
				defer release()
				srv := newRepairServerWithDeadline(t, cfg, release)
				if raw, err := os.ReadFile(path); err != nil || string(raw) != "cpu_threads = 2\n" {
					t.Fatalf("config changed: %q (%v)", raw, err)
				}
				info, err := os.Stat(path)
				if err != nil || (info.Mode().Perm()&0o200 != 0) != writable {
					t.Fatalf("config permissions changed: %v (%v)", info, err)
				}
				if raw, err := os.ReadFile(cfg.AppSettingsFilePath); err != nil || string(raw) != settings {
					t.Fatalf("timed-out repair recorded completion: %q (%v)", raw, err)
				}
				if _, err := os.Stat(lock); err != nil {
					t.Fatalf("startup reclaimed another host's lock: %v", err)
				}
				if err := srv.Close(); err != nil {
					t.Fatal(err)
				}
				release()
				startRepairServer(t, cfg)
				info, err = os.Stat(path)
				if err != nil || info.Mode().Perm()&0o200 == 0 {
					t.Fatalf("next startup did not retry repair: %v (%v)", info, err)
				}
			})
		}
	}
}

func TestStartupConfigReadOnlyRepairRecordedPathSkipsLocksWindows(t *testing.T) {
	cfg, path := configRepairFixture(t)
	raw, err := json.Marshal(map[string]any{configReadOnlyRepairKey: map[string]bool{strings.ToLower(path): true}})
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(cfg.AppSettingsFilePath, raw, 0o600); err != nil {
		t.Fatal(err)
	}
	configLock := holdForeignSettingsLock(t, path)
	settingsLock := holdForeignSettingsLock(t, cfg.AppSettingsFilePath)
	release := func() { _ = os.Remove(configLock); _ = os.Remove(settingsLock) }
	defer release()
	srv := newRepairServerWithDeadline(t, cfg, release)
	if changed, err := srv.repairConfigReadOnly(path); err != nil || changed {
		t.Fatalf("recorded path attempted lock acquisition: changed=%v, err=%v", changed, err)
	}
	info, err := os.Stat(path)
	if err != nil || info.Mode().Perm()&0o200 != 0 {
		t.Fatalf("recorded file changed: %v (%v)", info, err)
	}
}
