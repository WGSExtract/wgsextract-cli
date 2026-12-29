package library

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/dataless"
)

func captureMigrationLogs(t *testing.T) *bytes.Buffer {
	t.Helper()
	var logs bytes.Buffer
	old := log.Writer()
	log.SetOutput(&logs)
	t.Cleanup(func() { log.SetOutput(old) })
	return &logs
}

func assertMigrationLog(t *testing.T, logs, folder, reason string, count int) {
	t.Helper()
	if strings.Count(logs, "migration deferred") != 1 || !strings.Contains(logs, fmt.Sprintf("folder %q", folder)) || !strings.Contains(logs, reason) || !strings.Contains(logs, fmt.Sprintf("count=%d", count)) {
		t.Errorf("want one deferral for %q, reason %q, count %d; got %q", folder, reason, count, logs)
	}
}

func TestReadMigrationRegistryDiagnostics(t *testing.T) {
	for _, mode := range []string{"absent", "online-only", "unreadable"} {
		t.Run(mode, func(t *testing.T) {
			root := realTempDir(t)
			registry := filepath.Join(root, "state", "library.json")
			if mode != "absent" {
				writeFile(t, registry, []byte("invalid JSON"))
			}
			logs := captureMigrationLogs(t)
			migrateLegacyRegistryToMyGenomes(t.Context(), filepath.Join(root, "genomes"), registry, func(context.Context, string) (bool, error) { return mode == "online-only", nil })
			if mode == "absent" {
				if logs.Len() != 0 {
					t.Errorf("absent registry logged: %q", logs.String())
				}
			} else {
				assertMigrationLog(t, logs.String(), filepath.Dir(registry), "registry read failed", 1)
			}
		})
	}
}

func TestReadMigrationWriteDiagnostics(t *testing.T) {
	for _, mode := range []string{"metadata-write", "assignment-write", "create", "registry-write"} {
		t.Run(mode, func(t *testing.T) {
			root := realTempDir(t)
			genomes := filepath.Join(root, "genomes")
			folder := filepath.Join(genomes, "Imported")
			legacy := newHexToken16()
			if mode != "create" {
				writeFile(t, filepath.Join(folder, GenomeConfigFileName), []byte("[entry]\nname='Imported'\nlegacy_person_id='"+legacy+"'\n"))
			}
			source := filepath.Join(root, "reads", "sample.fq")
			writeFile(t, source, []byte("@r\nA\n+\nI\n"))
			reg := RegistryFile{Revision: newHexToken16(), People: map[string]RegistryPerson{legacy: {Name: "Renamed"}}}
			if mode == "assignment-write" || mode == "create" {
				reg.Assignments = map[string]RegistryAssignment{PathID(source): {Person: legacy, Location: source}}
			}
			registry := filepath.Join(root, "state", "library.json")
			before, err := json.Marshal(reg)
			if err != nil {
				t.Fatal(err)
			}
			writeFile(t, registry, before)
			logs := captureMigrationLogs(t)
			depth, scopes, registryProbes := 0, 0, 0
			refuseScope := 4 // registry read, discovery, existing catalog read, write
			if mode == "assignment-write" || mode == "registry-write" {
				refuseScope = 5
			}
			defer dataless.SetThreadPolicyHookForTest(func(_ int32, fn func() error) error {
				if depth == 0 {
					scopes++
					if scopes == refuseScope {
						if mode == "create" {
							return errCatalogSaveFailed(filepath.Join(genomes, "PrivatePerson"), os.ErrPermission)
						}
						return errors.New("write policy refused")
					}
				}
				depth++
				defer func() { depth-- }()
				return fn()
			})()
			migrateLegacyRegistryToMyGenomes(t.Context(), genomes, registry, func(_ context.Context, path string) (bool, error) {
				if path == registry {
					registryProbes++
					if depth == 0 {
						t.Error("registry write probe outside no-materialization scope")
					}
				}
				return false, nil
			})
			wantFolder, reason := folder, "catalog write failed"
			if mode == "create" {
				wantFolder, reason = genomes, "genome folder creation failed"
			}
			if mode == "registry-write" {
				wantFolder, reason = filepath.Dir(registry), "registry write failed"
				if registryProbes != 1 {
					t.Errorf("refused registry folder allowed %d probes", registryProbes)
				}
			}
			if mode == "create" {
				assertMigrationLog(t, logs.String(), wantFolder, reason+" (count=1)", 1)
				if strings.Contains(logs.String(), "PrivatePerson") {
					t.Errorf("creation error leaked person folder: %q", logs.String())
				}
			} else {
				assertMigrationLog(t, logs.String(), wantFolder, reason+": write policy refused", 1)
			}
			after, err := os.ReadFile(registry)
			if err != nil {
				t.Fatal(err)
			}
			if !bytes.Equal(before, after) {
				t.Error("failed write consumed legacy registry")
			}
		})
	}
}

func TestReadMigrationSourceDiagnosticsCount(t *testing.T) {
	root := realTempDir(t)
	genomes, registry := filepath.Join(root, "genomes"), filepath.Join(root, "state", "library.json")
	reg := RegistryFile{Revision: newHexToken16(), Assignments: map[string]RegistryAssignment{}}
	for i := range 3 {
		source := filepath.Join(root, "unavailable", fmt.Sprintf("private-sample-%d.fq", i))
		reg.Assignments[PathID(source)] = RegistryAssignment{Person: newHexToken16(), Location: source}
	}
	for i := range 2 {
		source := filepath.Join(root, "unavailable", fmt.Sprintf(".private-sample-%d.fq", i))
		reg.Assignments[PathID(source)] = RegistryAssignment{Person: newHexToken16(), Location: source}
	}
	before, err := json.Marshal(reg)
	if err != nil {
		t.Fatal(err)
	}
	writeFile(t, registry, before)
	logs := captureMigrationLogs(t)
	migrateLegacyRegistryToMyGenomes(t.Context(), genomes, registry, nil)
	lines := strings.Split(strings.TrimSpace(logs.String()), "\n")
	if len(lines) != 2 {
		t.Fatalf("want one line per reason, got %q", logs.String())
	}
	for _, line := range lines {
		if strings.Contains(line, "source access failed") {
			assertMigrationLog(t, line, filepath.Join(root, "unavailable"), "source access failed", 3)
		} else {
			assertMigrationLog(t, line, filepath.Join(root, "unavailable"), "source name is hidden or invalid", 2)
		}
	}
	if strings.Contains(logs.String(), "private-sample") {
		t.Errorf("source filename leaked: %q", logs.String())
	}
	after, err := os.ReadFile(registry)
	if err != nil {
		t.Fatal(err)
	}
	if !bytes.Equal(before, after) {
		t.Error("unavailable sources changed registry")
	}
}

func TestInspectMicroarrayCandidateReadErrors(t *testing.T) {
	for _, name := range []string{"sample.txt", "sample.txt.gz", "sample.zip"} {
		t.Run(name, func(t *testing.T) {
			path := filepath.Join(realTempDir(t), name)
			writeFile(t, path, []byte("fixture"))
			f, err := os.Open(path)
			if err != nil {
				t.Fatal(err)
			}
			if err := f.Close(); err != nil {
				t.Fatal(err)
			}
			_, err = inspectMicroarrayCandidate(f, "reads", name, 7)
			if !errors.Is(err, os.ErrClosed) {
				t.Errorf("want read error, got %v", err)
			}
		})
	}
}

func TestReadMigrationMissingDriveWithPersonWork(t *testing.T) {
	for _, assignments := range []bool{false, true} {
		t.Run(fmt.Sprintf("assignments=%v", assignments), func(t *testing.T) {
			root := realTempDir(t)
			genomes := filepath.Join(root, "unavailable-drive", "genomes")
			registry := filepath.Join(root, "state", "library.json")
			person := newHexToken16()
			reg := RegistryFile{Revision: newHexToken16()}
			if assignments {
				source := filepath.Join(root, "reads", "sample.fq")
				reg.Assignments = map[string]RegistryAssignment{PathID(source): {Person: person, Location: source}}
			} else {
				reg.People = map[string]RegistryPerson{person: {Name: "Imported"}}
			}
			before, err := json.Marshal(reg)
			if err != nil {
				t.Fatal(err)
			}
			writeFile(t, registry, before)
			logs := captureMigrationLogs(t)
			depth, scopes := 0, 0
			defer dataless.SetThreadPolicyHookForTest(func(_ int32, fn func() error) error {
				if depth == 0 {
					scopes++
					// Allow registry reading; model an unplugged drive during discovery.
					if scopes == 2 {
						return os.ErrNotExist
					}
				}
				depth++
				defer func() { depth-- }()
				return fn()
			})()
			migrateLegacyRegistryToMyGenomes(t.Context(), genomes, registry, nil)
			assertMigrationLog(t, logs.String(), genomes, os.ErrNotExist.Error(), 1)
			after, err := os.ReadFile(registry)
			if err != nil {
				t.Fatal(err)
			}
			if !bytes.Equal(before, after) {
				t.Error("missing drive changed legacy registry")
			}
			if _, err := os.Stat(genomes); !errors.Is(err, os.ErrNotExist) {
				t.Fatalf("discovery refusal created a genome root: %v", err)
			}
		})
	}
}
