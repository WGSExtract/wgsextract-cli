package server

import (
	"context"
	"fmt"
	"os"
	"path/filepath"
	"testing"
	"time"
)

func TestViewerSettingsReadAllowsConcurrentSave(t *testing.T) {
	for _, kind := range []string{"viewer_toml", "bundle_state"} {
		t.Run(kind, func(t *testing.T) {
			dir := t.TempDir()
			name, before, after := "config.toml", "mygenomes_library = 'before'\n", "mygenomes_library = 'after'\n"
			if kind == "bundle_state" {
				name, before, after = bundleStateFileName, `{"configFilePaths":{"wgs_settings":"before"}}`, `{"configFilePaths":{"wgs_settings":"after"}}`
			}
			path := filepath.Join(dir, name)
			if err := os.WriteFile(path, []byte(before), 0600); err != nil {
				t.Fatal(err)
			}
			srv := &Server{}
			read := func() (string, error) {
				if kind == "bundle_state" {
					return srv.readViewerBundleSavedConfigPath(context.Background(), dir), nil
				}
				got, exists, err := srv.readViewerSettingsTOMLCached(context.Background(), path)
				if !exists && err == nil {
					return "", fmt.Errorf("config unexpectedly missing")
				}
				return got.MyGenomesLibrary, err
			}
			var saveErr error
			called := false
			srv.onSettingsReadComplete = func(gotKind, _ string) {
				called = true
				if gotKind != kind {
					saveErr = fmt.Errorf("read kind %s, want %s", gotKind, kind)
					return
				}
				// Force a distinct handle stamp even on coarse/deferred-timestamp volumes,
				// then atomically save while the old read handle is still open.
				later := time.Now().Add(time.Hour)
				if saveErr = os.Chtimes(path, later, later); saveErr != nil {
					return
				}
				saveErr = writeFileAtomic(path, []byte(after), 0600)
			}
			got, err := read()
			if !called || saveErr != nil || err != nil || got != "before" {
				t.Fatalf("save during read: called=%v save=%v read=%v got=%q", called, saveErr, err, got)
			}
			if len(srv.settingsCache.viewerTOML) != 0 || len(srv.settingsCache.bundleState) != 0 {
				t.Fatal("unstable read was cached")
			}
			srv.onSettingsReadComplete = nil
			got, err = read()
			if err != nil || got != "after" {
				t.Fatalf("next read: got=%q err=%v", got, err)
			}
		})
	}
}
