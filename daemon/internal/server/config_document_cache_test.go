package server

import (
	"os"
	"path/filepath"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
)

func TestConfigDocumentCacheRejectsStampCollision(t *testing.T) {
	for _, changed := range []string{"output_directory = 'other'\n", "output_directory = [broken\n"} {
		t.Run(changed, func(t *testing.T) {
			dir := t.TempDir()
			path := filepath.Join(dir, "config.toml")
			if err := os.WriteFile(path, []byte("output_directory = 'saved'\n"), 0o600); err != nil {
				t.Fatal(err)
			}
			srv := &Server{}
			if _, err := srv.readCachedConfigTOMLDoc(path); err != nil {
				t.Fatal(err)
			}
			if err := os.WriteFile(path, []byte(changed), 0o600); err != nil {
				t.Fatal(err)
			}
			meta, err := confined.StatInDirNoFollow(dir, "config.toml")
			if err != nil {
				t.Fatal(err)
			}
			// Model the equal stamps observed on ReFS, without depending on the
			// host filesystem's timestamp resolution or preserving timestamps.
			entry := srv.settingsCache.configDocs[path]
			entry.stamp = stampFromMeta(meta)
			srv.settingsCache.configDocs[path] = entry
			want, wantErr := readConfigTOMLDoc(path)
			got, gotErr := srv.readCachedConfigTOMLDoc(path)
			if wantErr != nil {
				if gotErr == nil {
					t.Fatalf("stamp collision returned stale document %v instead of parse error", got)
				}
			} else if gotErr != nil || got["output_directory"] != want["output_directory"] {
				t.Fatalf("stamp collision: got %v, %v; want %v", got, gotErr, want)
			}
		})
	}
}

func TestConfigDocumentCacheReusesParsedDocument(t *testing.T) {
	path := filepath.Join(t.TempDir(), "config.toml")
	if err := os.WriteFile(path, []byte("output_directory = 'saved'\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	srv := &Server{}
	if _, err := srv.readCachedConfigTOMLDoc(path); err != nil {
		t.Fatal(err)
	}
	// An internal marker distinguishes reuse of the parsed document from a
	// fresh parse. It is not present in the unchanged file.
	srv.settingsCache.configDocs[path].doc["cache_marker"] = "retained"
	got, err := srv.readCachedConfigTOMLDoc(path)
	if err != nil || got["cache_marker"] != "retained" {
		t.Fatalf("unchanged content did not reuse parsed document: %v, %v", got, err)
	}
	got["cache_marker"] = "caller mutation"
	if srv.settingsCache.configDocs[path].doc["cache_marker"] != "retained" {
		t.Fatal("cached document was not cloned")
	}
}

func BenchmarkReadCachedConfigTOMLDoc(b *testing.B) {
	path := filepath.Join(b.TempDir(), "config.toml")
	if err := os.WriteFile(path, []byte("output_directory = 'saved'\nreference_library = '/data/reference'\n"), 0o600); err != nil {
		b.Fatal(err)
	}
	srv := &Server{}
	if _, err := srv.readCachedConfigTOMLDoc(path); err != nil {
		b.Fatal(err)
	}
	b.ReportAllocs()
	b.ResetTimer()
	for i := 0; i < b.N; i++ {
		if _, err := srv.readCachedConfigTOMLDoc(path); err != nil {
			b.Fatal(err)
		}
	}
}
