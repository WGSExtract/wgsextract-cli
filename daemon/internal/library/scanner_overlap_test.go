package library

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/dataless"
)

func TestNewServiceOverlapLookupsWithoutMaterialization(t *testing.T) {
	for _, target := range []string{"state", "allowed", "browse", "genomes"} {
		t.Run(target, func(t *testing.T) {
			root := realTempDir(t)
			state, genomes := filepath.Join(root, "state"), filepath.Join(root, "genomes")
			for _, dir := range []string{state, genomes} {
				if err := os.MkdirAll(dir, 0o700); err != nil {
					t.Fatal(err)
				}
			}
			link := filepath.Join(root, "alias")
			outside, inside := genomes, state
			if target == "state" {
				outside, inside = state, genomes
			}
			if err := os.Symlink(outside, link); err != nil {
				t.Fatal(err)
			}
			opts := Options{RegistryPath: filepath.Join(state, "library.json"), MyGenomesRoot: genomes}
			switch target {
			case "state":
				opts.RegistryPath = filepath.Join(link, "library.json")
			case "allowed":
				opts.AllowedRoots = []string{link}
			case "browse":
				opts.BrowseRoots = []string{link}
			case "genomes":
				opts.MyGenomesRoot = link
			}
			probes := 0
			opts.IsOnlineOnlyPath = func(context.Context, string) (bool, error) { probes++; return false, nil }
			scopes := 0
			restore := dataless.SetThreadPolicyHookForTest(func(policy int32, fn func() error) error {
				if policy != dataless.IOPolMaterializeDatalessFilesOff {
					t.Errorf("unexpected policy: %d", policy)
				}
				scopes++
				// Only protected lookups see the overlapping target.
				if err := os.Remove(link); err != nil {
					t.Fatal(err)
				}
				if err := os.Symlink(inside, link); err != nil {
					t.Fatal(err)
				}
				defer func() {
					if err := os.Remove(link); err != nil {
						t.Fatal(err)
					}
					if err := os.Symlink(outside, link); err != nil {
						t.Fatal(err)
					}
				}()
				return fn()
			})
			defer restore()
			svc := NewService(opts)
			defer svc.Close()
			if !svc.StateDirInAllowedRoots() {
				t.Error("overlap lookup ran outside no-materialization scope")
			}
			if scopes == 0 || probes != 0 {
				t.Errorf("startup overlap did not stop migration: scopes=%d probes=%d", scopes, probes)
			}
		})
	}
}

func TestNewServiceUnverifiableOverlapSkipsMigration(t *testing.T) {
	for _, mode := range []string{"policy-setup", "policy-restore", "state-error", "allowed-error", "browse-error", "genomes-error"} {
		t.Run(mode, func(t *testing.T) {
			root := realTempDir(t)
			genomes, registry := filepath.Join(root, "genomes"), filepath.Join(root, "state", "library.json")
			legacy := newHexToken16()
			config := filepath.Join(genomes, "Imported", GenomeConfigFileName)
			catalog := []byte("[entry]\nname='Imported'\nlegacy_person_id='" + legacy + "'\n")
			writeFile(t, config, catalog)
			before, err := json.Marshal(RegistryFile{Revision: newHexToken16(), People: map[string]RegistryPerson{legacy: {Name: "Renamed"}}})
			if err != nil {
				t.Fatal(err)
			}
			writeFile(t, registry, before)
			bad := filepath.Join(root, "private-loop")
			if err := os.Symlink(bad, bad); err != nil {
				t.Fatal(err)
			}
			opts := Options{RegistryPath: registry, MyGenomesRoot: genomes}
			switch mode {
			case "state-error":
				opts.RegistryPath = filepath.Join(bad, "library.json")
			case "allowed-error":
				opts.AllowedRoots = []string{bad}
			case "browse-error":
				opts.BrowseRoots = []string{bad}
			case "genomes-error":
				opts.MyGenomesRoot = bad
			}
			probes := 0
			opts.IsOnlineOnlyPath = func(context.Context, string) (bool, error) { probes++; return false, nil }
			logs := captureMigrationLogs(t)
			defer dataless.SetThreadPolicyHookForTest(func(_ int32, fn func() error) error {
				failure := &os.PathError{Op: "private-op", Path: bad, Err: os.ErrPermission}
				if mode == "policy-setup" {
					return failure
				}
				err := fn()
				if mode == "policy-restore" {
					return failure
				}
				return err
			})()
			svc := NewService(opts)
			defer svc.Close()
			for range 2 {
				if !svc.StateDirInAllowedRoots() {
					t.Error("unverifiable overlap authorized library work")
				}
			}
			if probes != 0 {
				t.Errorf("unverifiable overlap allowed %d migration probes", probes)
			}
			after, err := os.ReadFile(registry)
			if err != nil {
				t.Fatal(err)
			}
			if !bytes.Equal(before, after) {
				t.Error("unverifiable overlap changed legacy registry")
			}
			got, err := os.ReadFile(config)
			if err != nil {
				t.Fatal(err)
			}
			if !bytes.Equal(catalog, got) {
				t.Error("unverifiable overlap changed catalog")
			}
			entries, err := os.ReadDir(genomes)
			if err != nil {
				t.Fatal(err)
			}
			if len(entries) != 1 || entries[0].Name() != "Imported" {
				t.Errorf("duplicate catalog created: %v", entries)
			}
			if strings.Count(logs.String(), "state-directory overlap could not be verified") != 1 || strings.Count(strings.TrimSpace(logs.String()), "\n") != 0 {
				t.Errorf("want one fixed diagnostic, got %q", logs.String())
			}
			if strings.Contains(logs.String(), root) || strings.Contains(logs.String(), "private-op") {
				t.Errorf("lookup error leaked paths: %q", logs.String())
			}
		})
	}
}

func TestStateDirInRootsOverlapAndMissingPaths(t *testing.T) {
	root := realTempDir(t)
	state, genomes := filepath.Join(root, "state"), filepath.Join(root, "genomes")
	for _, dir := range []string{state, genomes} {
		if err := os.MkdirAll(dir, 0o700); err != nil {
			t.Fatal(err)
		}
	}
	alias := filepath.Join(root, "alias")
	if err := os.Symlink(genomes, alias); err != nil {
		t.Fatal(err)
	}
	for _, tc := range []struct {
		name, state, root string
		overlap           bool
	}{
		{"local", state, genomes, false},
		{"lexical", genomes, genomes, true},
		{"symlink", alias, genomes, true},
		{"missing-state", filepath.Join(state, "future"), genomes, false},
		{"missing-root", state, filepath.Join(genomes, "future"), false},
		{"missing-overlap", filepath.Join(alias, "future"), filepath.Join(genomes, "future"), true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if got := stateDirInRoots(filepath.Join(tc.state, "library.json"), []string{tc.root}); got != tc.overlap {
				t.Errorf("overlap=%v, want %v", got, tc.overlap)
			}
		})
	}
	defer dataless.SetThreadPolicyHookForTest(func(int32, func() error) error { return errors.New("refused") })()
	if !stateDirInRoots(filepath.Join(state, "library.json"), []string{genomes}) {
		t.Error("refusal authorized overlap-dependent work")
	}
}

func TestNewServiceNonOverlapMigratesMissingGenomesRoot(t *testing.T) {
	root := realTempDir(t)
	genomes, registry := filepath.Join(root, "genomes"), filepath.Join(root, "state", "library.json")
	source := filepath.Join(root, "reads", "sample.fq")
	writeFile(t, source, []byte("@r\nA\n+\nI\n"))
	legacy := newHexToken16()
	before, err := json.Marshal(RegistryFile{Revision: newHexToken16(), People: map[string]RegistryPerson{legacy: {Name: "Imported", Created: true}}, Assignments: map[string]RegistryAssignment{PathID(source): {Person: legacy, Name: "Imported", Location: source}}})
	if err != nil {
		t.Fatal(err)
	}
	writeFile(t, registry, before)
	logs := captureMigrationLogs(t)
	svc := NewService(Options{MyGenomesRoot: genomes, RegistryPath: registry})
	defer svc.Close()
	if svc.StateDirInAllowedRoots() {
		t.Fatal("confirmed non-overlap blocked library work")
	}
	after, err := os.ReadFile(registry)
	if err != nil {
		t.Fatal(err)
	}
	if bytes.Equal(before, after) {
		t.Error("confirmed non-overlap did not migrate legacy records")
	}
	if _, err := os.Stat(filepath.Join(genomes, "Imported", GenomeConfigFileName)); err != nil {
		t.Fatal(err)
	}
	if logs.Len() != 0 {
		t.Errorf("successful migration logged deferral: %q", logs.String())
	}
}

func TestCacheDirConfigOverlapPolicyFailure(t *testing.T) {
	root := realTempDir(t)
	genomes, cache := filepath.Join(root, "genomes"), filepath.Join(root, "cache")
	for _, dir := range []string{genomes, cache} {
		if err := os.MkdirAll(dir, 0o700); err != nil {
			t.Fatal(err)
		}
	}
	for _, failScope := range []int{1, 2} {
		t.Run(fmt.Sprint(failScope), func(t *testing.T) {
			scopes := 0
			defer dataless.SetThreadPolicyHookForTest(func(_ int32, fn func() error) error {
				scopes++
				if scopes == failScope {
					return os.ErrPermission
				}
				return fn()
			})()
			svc := &Service{opts: Options{CacheDir: cache, MyGenomesRoot: genomes}}
			if _, _, ok, _ := svc.cacheDirConfig(); ok {
				t.Error("refused overlap lookup admitted disk cache")
			}
			if scopes != failScope {
				t.Errorf("want refusal at scope %d, got %d", failScope, scopes)
			}
		})
	}
}
