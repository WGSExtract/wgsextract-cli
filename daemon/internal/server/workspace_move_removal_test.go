package server

import (
	"context"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"sync"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/library"
)

// Keep the generated file outside the workspace so moving either directory
// tests a different part of removal cleanup: the registry or the catalog.
func removalMoveFixture(t *testing.T, afterUnlink func()) (*Server, string, string, string) {
	t.Helper()
	dir := realServerTempDir(t)
	ws, bundle, root := filepath.Join(dir, "ws"), filepath.Join(dir, "bundle"), filepath.Join(dir, "genomes")
	folder := filepath.Join(root, "Alice")
	file := filepath.Join(folder, "wgse", "output.vcf")
	catalog := filepath.Join(folder, library.GenomeConfigFileName)
	registry := filepath.Join(ws, "server", "library.json")
	cfg := filepath.Join(ws, "config.toml")
	write := func(path, data string) {
		t.Helper()
		if err := os.MkdirAll(filepath.Dir(path), 0700); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(path, []byte(data), 0600); err != nil {
			t.Fatal(err)
		}
	}
	write(filepath.Join(bundle, "manifest.json"), `{"id":"test","pages":[{"sections":[{"controls":[{"id":"settings","kind":"configEditor","configFile":{"path":"{{usersWorkspace}}/config.toml","format":"toml"},"settings":[{"id":"mygenomes_library","kind":"path"}]}]}]}]}`)
	write(cfg, "mygenomes_library = "+mustJSON(t, root)+"\n")
	write(file, "##fileformat=VCFv4.2\n")
	write(catalog, "[entry]\nname = 'Alice'\nkind = 'genome'\n[[files]]\npath = 'wgse/output.vcf'\nrole = 'vcf'\norigin = 'generated'\n")
	write(registry, mustJSON(t, library.RegistryFile{Revision: "initial", Origins: map[string]library.Origin{library.PathID(file): library.OriginGenerated}}))
	lib := library.NewService(library.Options{
		AllowedRoots: []string{root}, MyGenomesRoot: root, RegistryPath: registry, AllowDestructive: true,
		IsOnlineOnlyPath: func(_ context.Context, path string) (bool, error) {
			if afterUnlink != nil && path == catalog {
				if _, err := os.Stat(file); os.IsNotExist(err) {
					afterUnlink()
				}
			}
			return false, nil
		},
	})
	s, err := New(Config{
		APIToken: testDesktopToken, BundleRoot: bundle, WorkspaceDir: ws, ConfigFilePath: cfg,
		AppSettingsFilePath: filepath.Join(dir, "settings.json"), NativeLibrary: lib, AllowDestructive: true,
	})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = s.Close() })
	pid := library.PathID(folder)
	preview, err := lib.PreviewRemovableOutputs(t.Context(), pid)
	if err != nil || len(preview.Files) != 1 {
		t.Fatalf("preview=%+v err=%v", preview, err)
	}
	return s, file, pid, preview.Version
}

func TestWorkspaceMoveWaitsForRemovalCleanup(t *testing.T) {
	for _, target := range []string{"workspace", "mygenomes_library"} {
		for _, operation := range []string{"DeleteOutputs", "RemovePerson"} {
			t.Run(target+"/"+operation, func(t *testing.T) {
				paused, resume := make(chan struct{}), make(chan struct{})
				s, file, pid, version := removalMoveFixture(t, sync.OnceFunc(func() {
					close(paused)
					<-resume
				}))
				dest := filepath.Join(filepath.Dir(s.activeWorkspaceDir()), "moved")
				move := map[string]any{"folder": dest}
				record, key := filepath.Join(dest, "server", "library.json"), library.PathID(file)
				if target == "mygenomes_library" {
					// Exercise the copy fallback. A same-volume rename can
					// let cleanup follow its open catalog directory handle.
					s.renameForMove = func(from, to string) error {
						if to == dest {
							return os.ErrInvalid
						}
						return os.Rename(from, to)
					}
					move["controlID"], move["key"] = "settings", target
					record, key = filepath.Join(dest, "Alice", library.GenomeConfigFileName), "output.vcf"
				}
				moveReq := desktopJSONRequest(t.Context(), http.MethodPost, "/api/workspace-location/move", []byte(mustJSON(t, move)), nil)
				ids := []string{library.PathID(file)}
				path := "/v1/library/outputs/delete"
				body := map[string]any{"version": version, "confirmed": true}
				if operation == "RemovePerson" {
					path = "/v1/library/people/" + pid + "/remove"
					body["delete_outputs"], body["delete_file_ids"] = true, ids
				} else {
					body["person_id"], body["file_ids"] = pid, ids
				}
				removeReq := desktopJSONRequest(t.Context(), http.MethodPost, path, []byte(mustJSON(t, body)), nil)
				removed, moved := httptest.NewRecorder(), httptest.NewRecorder()
				removalDone, moveDone := make(chan struct{}), make(chan struct{})
				go func() {
					defer close(removalDone)
					s.Handler().ServeHTTP(removed, removeReq)
				}()
				select {
				case <-paused:
				case <-removalDone:
					t.Fatalf("removal did not reach cleanup: %d %s", removed.Code, removed.Body)
				}
				// If cleanup is unprotected, let the move finish first to expose the
				// stale record deterministically. Otherwise wait for lock contention.
				unprotected := s.workspaceMoveMu.TryLock()
				if unprotected {
					s.workspaceMoveMu.Unlock()
				}
				go func() {
					defer close(moveDone)
					s.Handler().ServeHTTP(moved, moveReq)
				}()
				if unprotected {
					<-moveDone
					t.Error("move finished during removal cleanup")
				} else {
					for s.bundleTransitionMu.TryLock() {
						s.bundleTransitionMu.Unlock()
						select {
						case <-moveDone:
							close(resume)
							<-removalDone
							t.Fatalf("move exited before cleanup: %s", moved.Body)
						default:
							runtime.Gosched()
						}
					}
				}
				close(resume)
				<-removalDone
				<-moveDone
				if moved.Code != http.StatusOK || !strings.Contains(moved.Body.String(), `"type":"complete"`) {
					t.Fatalf("move: %d %s", moved.Code, moved.Body)
				}
				if removed.Code != http.StatusOK {
					t.Errorf("removal: %d %s", removed.Code, removed.Body)
				}
				data, err := os.ReadFile(record)
				if err != nil || strings.Contains(string(data), key) {
					t.Errorf("moved record still lists deleted output: %s err=%v", data, err)
				}
			})
		}
	}
}

func TestRemovalRejectsMovingOrReboundLibrary(t *testing.T) {
	for _, scenario := range []string{"moving", "moved", "failed move"} {
		t.Run(scenario, func(t *testing.T) {
			s, file, pid, version := removalMoveFixture(t, nil)
			body := map[string]any{"version": version, "confirmed": true, "person_id": pid, "file_ids": []string{library.PathID(file)}}
			remove := desktopJSONRequest(t.Context(), http.MethodPost, "/v1/library/outputs/delete", []byte(mustJSON(t, body)), nil)
			dest := filepath.Join(filepath.Dir(s.activeWorkspaceDir()), "moved")
			event := `"type":"complete"`
			if scenario == "failed move" {
				dest = filepath.Join(s.activeWorkspaceDir(), "inside")
				event = `"type":"error"`
			}
			move := func() {
				req := desktopJSONRequest(t.Context(), http.MethodPost, "/api/workspace-location/move", []byte(mustJSON(t, map[string]string{"folder": dest})), nil)
				rec := httptest.NewRecorder()
				s.Handler().ServeHTTP(rec, req)
				if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), event) {
					t.Fatalf("move: %d %s", rec.Code, rec.Body)
				}
			}
			rec := httptest.NewRecorder()
			want := "workspace_changed"
			if scenario == "moving" {
				want = "workspace_move_busy"
				s.renameForMove = func(from, to string) error {
					s.Handler().ServeHTTP(rec, remove)
					return os.Rename(from, to)
				}
				move()
			} else {
				// The dispatcher has selected the old service before reading the body.
				remove.Body = io.NopCloser(&generationChangingReader{Reader: remove.Body, change: move})
				s.Handler().ServeHTTP(rec, remove)
			}
			if rec.Code != http.StatusConflict || !strings.Contains(rec.Body.String(), want) {
				t.Errorf("want 409 %s, got %d %s", want, rec.Code, rec.Body)
			}
			if _, err := os.Stat(file); err != nil {
				t.Fatalf("output not preserved: %v", err)
			}
		})
	}
}
