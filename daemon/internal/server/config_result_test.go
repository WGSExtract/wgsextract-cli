package server

import (
	"context"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
)

func TestCurrentResultTracksInheritedConfig(t *testing.T) {
	for _, change := range []string{"edit", "add", "remove", "machine", "explicit", "legacy", "missing_workspace", "touch", "restore", "edit_restored_mtime", "oversized", "online_only", "online_to_local", "local_to_online", "local_to_online_changed"} {
		t.Run(change, func(t *testing.T) {
			home := t.TempDir()
			legacy := setupIsolatedLegacyPath(t, home)
			workspace := filepath.Join(home, "workspace")
			write := func(path, body string) {
				t.Helper()
				if err := os.MkdirAll(filepath.Dir(path), 0o700); err != nil {
					t.Fatal(err)
				}
				if err := os.WriteFile(path, []byte(body), 0o600); err != nil {
					t.Fatal(err)
				}
			}
			config := filepath.Join(workspace, "config.toml")
			machine := filepath.Join(home, "machine.toml")
			if change != "missing_workspace" {
				write(config, "version = 1\n")
			}
			write(machine, "version = 1\n")
			if change != "add" {
				write(legacy, "reference_library = '/old/reference'\n")
			}
			input := filepath.Join(workspace, "sample.vcf")
			data := "##fileformat=VCFv4.2\n"
			write(input, data)
			info, err := os.Stat(input)
			if err != nil {
				t.Fatal(err)
			}
			spawner := &staticResultSpawner{buildResult: func(jobs.WorkerLaunchSpec) map[string]any {
				return map[string]any{
					"schema": "wgsextract.result/1", "status": "ok", "exit_code": 0,
					"inputs": []any{map[string]any{
						"path": input, "exists": true, "size_bytes": info.Size(),
						"mtime":       info.ModTime().UTC().Format(time.RFC3339Nano),
						"fingerprint": testWGSEFP1(t, []byte(data)),
					}},
				}
			}}
			mgr, err := jobs.NewManager(testManagerOptions(t, jobs.ManagerOptions{
				JobsDir: filepath.Join(home, "jobs"), WorkspaceDir: workspace, Spawner: spawner,
			}))
			if err != nil {
				t.Fatal(err)
			}
			t.Cleanup(func() { _ = mgr.Close(context.Background()) })
			configPath := config
			if change == "missing_workspace" {
				configPath = ""
			}
			onlineOnly := change == "online_only" || change == "online_to_local"
			srv, err := New(Config{
				APIToken: testDesktopToken, WorkspaceDir: workspace, ConfigFilePath: configPath,
				MachineConfigFilePath: machine, ExplicitConfigFile: change == "explicit",
				NativeJobManager: mgr,
				IsOnlineOnlyPath: func(_ context.Context, path string) (bool, error) {
					return onlineOnly && filepath.Clean(path) == filepath.Clean(legacy), nil
				},
			})
			if err != nil {
				t.Fatal(err)
			}
			t.Cleanup(func() { _ = srv.Close() })
			sub, err := mgr.Submit(jobs.SubmitRequest{
				Op: "lineage/y", Kind: jobs.KindJob, Params: map[string]any{"input": input},
			})
			if err != nil {
				t.Fatal(err)
			}
			final, err := mgr.Wait(context.Background(), sub.ID(), 5*time.Second)
			if err != nil || final.Status() != jobs.StatusSucceeded {
				t.Fatalf("Wait: %v, %v", final, err)
			}
			initial := acquireTestWorkspace(t, srv)
			job, herr := srv.readJobSnapshotWithSnapshot(context.Background(), initial.mustSnapshot(), sub.ID(), true)
			initial.Release()
			if herr != nil {
				t.Fatal(herr)
			}
			for i := 0; i < 2; i++ {
				if !srv.isCurrentJobResult(context.Background(), job, []string{workspace}) {
					t.Fatal("unchanged configuration must keep the result current")
				}
			}
			// The persisted identity survives history reload but stays off the public wire.
			raw, err := os.ReadFile(filepath.Join(home, "jobs", sub.ID()+".json"))
			if err != nil {
				t.Fatal(err)
			}
			var record map[string]any
			if err := json.Unmarshal(raw, &record); err != nil {
				t.Fatal(err)
			}
			fingerprint, _ := record["config_fingerprint"].(string)
			if metadata, _ := record["config_metadata_fingerprint"].(string); metadata == "" {
				t.Fatal("job start did not persist a metadata fingerprint")
			}
			wire, err := json.Marshal(final.View(jobs.ViewOptions{Full: true, IncludeInputs: true}))
			if err != nil {
				t.Fatal(err)
			}
			if strings.Contains(string(wire), "config_fingerprint") || strings.Contains(string(wire), "config_metadata_fingerprint") || strings.Contains(string(wire), "config_all_local") {
				t.Fatal("internal config fingerprint leaked into job response")
			}
			if err := mgr.Close(context.Background()); err != nil {
				t.Fatal(err)
			}
			if change == "legacy" {
				delete(record, "config_fingerprint")
				delete(record, "config_metadata_fingerprint")
				delete(record, "config_all_local")
				raw, err = json.Marshal(record)
				if err != nil {
					t.Fatal(err)
				}
				write(filepath.Join(home, "jobs", sub.ID()+".json"), string(raw))
			}
			reloaded, err := jobs.NewManager(testManagerOptions(t, jobs.ManagerOptions{JobsDir: filepath.Join(home, "jobs")}))
			if err != nil {
				t.Fatal(err)
			}
			t.Cleanup(func() { _ = reloaded.Close(context.Background()) })
			srv.UpdateNativeJobManager(reloaded, true)
			job, herr = srv.readJobSnapshotWithSnapshot(context.Background(), acquireTestWorkspace(t, srv).mustSnapshot(), sub.ID(), true)
			if herr != nil {
				t.Fatal(herr)
			}
			if !srv.isCurrentJobResult(context.Background(), job, []string{workspace}) {
				t.Fatal("unchanged configuration must remain current after history reload")
			}
			if change == "legacy" {
				// Old receipts keep their existing timestamp/input/output checks.
				return
			}
			switch change {
			case "online_to_local":
				onlineOnly = false
			case "local_to_online":
				onlineOnly = true
			case "local_to_online_changed":
				onlineOnly = true
				write(legacy, "reference_library = '/different/reference'\n")
			case "touch":
				for _, path := range []string{config, legacy, machine} {
					future := time.Now().Add(time.Hour)
					if err := os.Chtimes(path, future, future); err != nil {
						t.Fatal(err)
					}
				}
			case "restore":
				for _, path := range []string{config, legacy, machine} {
					body, err := os.ReadFile(path)
					if err != nil {
						t.Fatal(err)
					}
					write(path+".backup", string(body))
					if err := os.Rename(path+".backup", path); err != nil {
						t.Fatal(err)
					}
				}
			case "edit_restored_mtime", "online_only":
				info, err := os.Stat(legacy)
				if err != nil {
					t.Fatal(err)
				}
				write(legacy, "reference_library = '/new/reference'\n")
				if err := os.Chtimes(legacy, info.ModTime(), info.ModTime()); err != nil {
					t.Fatal(err)
				}
			case "oversized":
				write(legacy, "#"+strings.Repeat("x", 1<<20))
			case "remove":
				if err := os.Remove(legacy); err != nil {
					t.Fatal(err)
				}
			case "machine":
				write(machine, "reference_library = '/machine/reference'\n")
			default:
				write(legacy, "reference_library = '/new/reference'\n")
			}
			want := change == "explicit" || change == "touch" || change == "restore" || change == "online_only" || change == "online_to_local" || change == "local_to_online"
			if got := srv.isCurrentJobResult(context.Background(), job, []string{workspace}); got != want {
				t.Fatalf("current result after inherited config %s = %v, want %v", change, got, want)
			}
			if fingerprint == "" {
				t.Fatal("job start did not persist a config fingerprint")
			}
		})
	}
}

func TestConfigLayerFingerprintContentIdentity(t *testing.T) {
	t.Parallel()
	original := configLayerSnapshot{
		Path:     filepath.Join("settings", "config.toml"),
		Identity: FileIdentity{Dev: 1, Ino: 2, Size: 12, MtimeNs: 3, CtimeNs: 4, IsRegular: true},
		Content:  []byte("version = 1\n"),
	}
	baseline := configLayerFingerprint([]configLayerSnapshot{original})
	if !strings.HasPrefix(baseline, "config-layers-v1:") {
		t.Fatalf("unexpected fingerprint %q", baseline)
	}
	for _, tc := range []struct {
		name      string
		change    func(*configLayerSnapshot)
		unchanged bool
	}{
		{"device", func(layer *configLayerSnapshot) { layer.Identity.Dev++ }, true},
		{"inode", func(layer *configLayerSnapshot) { layer.Identity.Ino++ }, true},
		{"windows_inode", func(layer *configLayerSnapshot) { layer.Identity.Ino128 = "new-id" }, true},
		{"mtime", func(layer *configLayerSnapshot) { layer.Identity.MtimeNs++ }, true},
		{"ctime", func(layer *configLayerSnapshot) { layer.Identity.CtimeNs++ }, true},
		{"normalized_path", func(layer *configLayerSnapshot) {
			layer.Path = "settings" + string(os.PathSeparator) + "." + string(os.PathSeparator) + "config.toml"
		}, true},
		{"content_same_size", func(layer *configLayerSnapshot) { layer.Content = []byte("version = 2\n") }, false},
		{"path", func(layer *configLayerSnapshot) { layer.Path = filepath.Join("other", "config.toml") }, false},
		{"presence", func(layer *configLayerSnapshot) { layer.Identity.IsRegular = false; layer.Content = nil }, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			changed := original
			tc.change(&changed)
			got := configLayerFingerprint([]configLayerSnapshot{changed})
			if (got == baseline) != tc.unchanged {
				t.Fatalf("fingerprint unchanged = %v, want %v", got == baseline, tc.unchanged)
			}
		})
	}
	absent := configLayerSnapshot{Path: original.Path}
	empty := absent
	empty.Identity.IsRegular = true
	if configLayerFingerprint([]configLayerSnapshot{absent}) == configLayerFingerprint([]configLayerSnapshot{empty}) {
		t.Fatal("absent and empty layers must differ")
	}
	if configLayerFingerprint([]configLayerSnapshot{original, absent}) == configLayerFingerprint([]configLayerSnapshot{absent, original}) {
		t.Fatal("layer order must affect the fingerprint")
	}
}

func TestConfigFingerprintReadLimit(t *testing.T) {
	t.Parallel()
	path := filepath.Join(t.TempDir(), "config.toml")
	srv := &Server{cfg: Config{ExplicitConfigFile: true}, configFilePath: path}
	for _, size := range []int{maxConfigFingerprintBytes, maxConfigFingerprintBytes + 1} {
		body := []byte("#" + strings.Repeat("x", size-1))
		if err := os.WriteFile(path, body, 0o600); err != nil {
			t.Fatal(err)
		}
		wantValid := size == maxConfigFingerprintBytes
		if got := srv.configFingerprint().Content; (got != "") != wantValid {
			t.Fatalf("%d-byte config fingerprint valid = %v, want %v", size, got != "", wantValid)
		}
		layer := configLayerSnapshot{Path: path, Identity: FileIdentity{IsRegular: true}, Content: body}
		if got := configLayerFingerprint([]configLayerSnapshot{layer}); (got != "") != wantValid {
			t.Fatalf("%d-byte pure fingerprint valid = %v, want %v", size, got != "", wantValid)
		}
	}
}

// Windows os.FileInfo stats have no object IDs. Use the same shape everywhere
// so this regression also detects object-ID comparisons in Linux/macOS checks.
type configFileInfoWithoutObjectID struct {
	os.FileInfo
	size  int64
	mtime time.Time
}

func (info configFileInfoWithoutObjectID) Sys() any           { return nil }
func (info configFileInfoWithoutObjectID) Size() int64        { return info.size }
func (info configFileInfoWithoutObjectID) ModTime() time.Time { return info.mtime }

func TestConfigReadMetadataEqualWithoutObjectIDs(t *testing.T) {
	t.Parallel()
	path := filepath.Join(t.TempDir(), "config.toml")
	if err := os.WriteFile(path, []byte("version = 1\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	info, err := os.Stat(path)
	if err != nil {
		t.Fatal(err)
	}
	before := configFileInfoWithoutObjectID{FileInfo: info, size: info.Size(), mtime: info.ModTime()}
	if !configReadMetadataEqual(before, before) {
		t.Fatal("identical same-handle metadata must match without object IDs")
	}
	after := before
	after.size++
	if configReadMetadataEqual(before, after) {
		t.Fatal("changed size must not match")
	}
	after = before
	after.mtime = after.mtime.Add(time.Second)
	if configReadMetadataEqual(before, after) {
		t.Fatal("changed mtime must not match")
	}
}

func TestConfigLayerPathResolutionFallback(t *testing.T) {
	t.Parallel()
	path := "settings" + string(os.PathSeparator) + "." + string(os.PathSeparator) + "config.toml"
	canonical := filepath.Join("resolved", "config.toml")
	if got := configLayerPath(path, canonical, nil); got != canonical {
		t.Fatalf("resolved path = %q, want %q", got, canonical)
	}
	if got := configLayerPath(path, "", errors.New("resolution failed")); got != filepath.Clean(path) {
		t.Fatalf("fallback path = %q, want %q", got, filepath.Clean(path))
	}
}

func TestConfigFingerprintOnlineOnlyDoesNotRead(t *testing.T) {
	path := filepath.Join(t.TempDir(), "config.toml")
	// Removing the file after its metadata probe makes any subsequent content
	// open fail, on Windows too. A real placeholder must likewise stay unopened.
	srv := &Server{cfg: Config{ExplicitConfigFile: true, IsOnlineOnlyPath: func(_ context.Context, checked string) (bool, error) {
		return true, os.Remove(checked)
	}}, configFilePath: path}
	mtime := time.Date(2026, 1, 2, 3, 4, 5, 0, time.UTC)
	capture := func(body string, timestamp time.Time) string {
		t.Helper()
		if err := os.WriteFile(path, []byte(body), 0o600); err != nil {
			t.Fatal(err)
		}
		if err := os.Chtimes(path, timestamp, timestamp); err != nil {
			t.Fatal(err)
		}
		got := srv.configFingerprint().Metadata
		if got == "" {
			t.Fatal("online-only metadata must produce a stable fingerprint without reading")
		}
		if _, err := os.Stat(path); !errors.Is(err, os.ErrNotExist) {
			t.Fatalf("online-only hook was not called: %v", err)
		}
		return got
	}
	baseline := capture("version = 1\n", mtime)
	if got := capture("version = 2\n", mtime); got != baseline {
		t.Fatal("online-only fingerprint must use metadata, not unavailable contents or inode")
	}
	if got := capture("version = 10\n", mtime); got == baseline {
		t.Fatal("online-only size change must invalidate the fingerprint")
	}
	if got := capture("version = 1\n", mtime.Add(time.Second)); got == baseline {
		t.Fatal("online-only mtime change must invalidate the fingerprint")
	}
	large := "#" + strings.Repeat("x", maxConfigFingerprintBytes)
	if capture(large, mtime) != capture(large, mtime) {
		t.Fatal("online-only metadata must not depend on the content read limit")
	}
}

type configIrregularFileInfo struct{ os.FileInfo }

func (configIrregularFileInfo) Mode() os.FileMode { return os.ModeIrregular }

func TestConfigLayerCloudIrregularMetadata(t *testing.T) {
	for _, onlineOnly := range []bool{false, true} {
		t.Run(map[bool]string{false: "local", true: "online_only"}[onlineOnly], func(t *testing.T) {
			path := filepath.Join(t.TempDir(), "config.toml")
			body := "version = 1\n"
			if err := os.WriteFile(path, []byte(body), 0o600); err != nil {
				t.Fatal(err)
			}
			info, err := os.Stat(path)
			if err != nil {
				t.Fatal(err)
			}
			probed := false
			srv := &Server{cfg: Config{IsOnlineOnlyPath: func(_ context.Context, checked string) (bool, error) {
				probed = true
				if onlineOnly {
					return true, os.Remove(checked)
				}
				return false, nil
			}}}
			layer, err := srv.readConfigLayerInfo(configLayerSnapshot{Path: path}, configIrregularFileInfo{info})
			if err != nil || !probed {
				t.Fatalf("irregular cloud layer must be probed before rejection: probed=%v, err=%v", probed, err)
			}
			if onlineOnly {
				if !layer.OnlineOnly || len(layer.Content) != 0 {
					t.Fatalf("online-only layer read contents: %+v", layer)
				}
			} else if !layer.Identity.IsRegular || string(layer.Content) != body {
				t.Fatalf("local cloud layer must use its open-handle regular-file identity: %+v", layer)
			}
			if fingerprints := configLayerFingerprints([]configLayerSnapshot{layer}); fingerprints.Metadata == "" || fingerprints.AllLocal == onlineOnly {
				t.Fatalf("wrong fingerprints for onlineOnly=%v: %+v", onlineOnly, fingerprints)
			}
		})
	}
}

func TestConfigLayerMetadataFingerprintIgnoresResidency(t *testing.T) {
	t.Parallel()
	local := configLayerSnapshot{Path: "config.toml", Identity: FileIdentity{IsRegular: true, Size: 12, MtimeNs: 10}, Content: []byte("version = 1\n")}
	online := local
	online.OnlineOnly = true
	online.Content = nil
	before := configLayerFingerprints([]configLayerSnapshot{local})
	after := configLayerFingerprints([]configLayerSnapshot{online})
	if before.Metadata != after.Metadata || !before.AllLocal || after.AllLocal {
		t.Fatalf("unchanged metadata must survive residency changes: before=%+v, after=%+v", before, after)
	}
	for _, change := range []string{"path", "presence", "size", "mtime"} {
		t.Run(change, func(t *testing.T) {
			layer := local
			switch change {
			case "path":
				layer.Path = "other.toml"
			case "presence":
				layer.Identity.IsRegular = false
				layer.Content = nil
			case "size":
				layer.Identity.Size++
			case "mtime":
				layer.Identity.MtimeNs++
			}
			if got := configLayerFingerprints([]configLayerSnapshot{layer}); got.Metadata == before.Metadata {
				t.Fatal("changed layer metadata must change its fingerprint")
			}
		})
	}
}
