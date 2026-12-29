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

func TestReadMigrationDiscoveryWithoutMaterialization(t *testing.T) {
	for _, mode := range []string{"success", "policy-failure", "refused-catalogue", "refused-directory-listing", "malformed-catalogue", "missing-root"} {
		t.Run(mode, func(t *testing.T) {
			root := realTempDir(t)
			genomes := filepath.Join(root, "genomes")
			folder := filepath.Join(genomes, "Imported")
			config := filepath.Join(folder, GenomeConfigFileName)
			legacy := newHexToken16()
			if mode != "missing-root" {
				writeFile(t, config, []byte("[entry]\nname = 'Imported'\nkind = 'genome'\nlegacy_person_id = '"+legacy+"'\n"))
			}
			if mode == "malformed-catalogue" {
				writeFile(t, config, []byte("[entry]\nname = ["))
			}
			source := filepath.Join(root, "reads", "sample_R1.fq")
			writeFile(t, source, []byte("@r\nA\n+\nI\n"))
			fid := PathID(source)
			reg := &RegistryFile{Revision: newHexToken16(), Visibility: map[string]RegistryVisEntry{fid: {Hidden: true, Primary: &RemovedPrimaryRecord{PersonID: legacy, Slots: []string{"fastq_r1"}}}}}
			if mode == "refused-catalogue" {
				// Discovery must not turn a refused legacy marker into a new Imported-2 folder.
				reg.People = map[string]RegistryPerson{legacy: {Name: "Imported", Created: true}}
				reg.Assignments = map[string]RegistryAssignment{fid: {Person: legacy, Name: "Imported", Location: source}}
			}
			registry := filepath.Join(root, "state", "library.json")
			before, err := json.Marshal(reg)
			if err != nil {
				t.Fatal(err)
			}
			writeFile(t, registry, before)
			var logs bytes.Buffer
			oldOutput := log.Writer()
			log.SetOutput(&logs)
			defer log.SetOutput(oldOutput)
			depth, scopes, probes := 0, 0, 0
			failing := true
			defer dataless.SetThreadPolicyHookForTest(func(policy int32, fn func() error) error {
				if policy != dataless.IOPolMaterializeDatalessFilesOff {
					t.Errorf("unexpected policy: %d", policy)
				}
				if depth == 0 {
					scopes++
					// Allow the registry read; refuse the next top-level scope (discovery).
					if mode == "refused-directory-listing" && failing && scopes == 2 {
						return &os.PathError{Op: "readdir", Path: genomes, Err: os.ErrPermission}
					}
					if mode == "policy-failure" && failing && scopes == 2 {
						return errors.New("policy refused")
					}
				}
				depth++
				defer func() { depth-- }()
				return fn()
			})()
			probe := func(_ context.Context, path string) (bool, error) {
				if PathKey(path) == PathKey(config) {
					probes++
					if depth == 0 {
						t.Error("genome config probed outside no-materialization scope")
					}
					if mode == "refused-catalogue" && failing {
						return true, errors.New("catalogue read refused")
					}
				}
				return false, nil
			}
			migrateLegacyRegistryToMyGenomes(t.Context(), genomes, registry, probe)
			after, err := os.ReadFile(registry)
			if err != nil {
				t.Fatal(err)
			}
			if mode == "success" {
				if probes == 0 {
					t.Error("fixture did not probe the genome config")
				}
				var got RegistryFile
				if err := json.Unmarshal(after, &got); err != nil {
					t.Fatal(err)
				}
				if got.Visibility[fid].Primary.PersonID != PathID(folder) {
					t.Fatal("held legacy ID not rekeyed")
				}
			} else {
				if mode == "missing-root" {
					if strings.Contains(logs.String(), "migration deferred") {
						t.Errorf("missing root logged a deferral: %q", logs.String())
					}
				} else if !strings.Contains(logs.String(), genomes) || !strings.Contains(logs.String(), "migration deferred") {
					t.Errorf("missing blocked migration diagnostic: %q", logs.String())
				}
				if mode == "malformed-catalogue" && (!strings.Contains(logs.String(), folder) || !strings.Contains(logs.String(), "TOML")) {
					t.Errorf("missing malformed folder reason: %q", logs.String())
				}
				if mode == "refused-directory-listing" && !strings.Contains(logs.String(), "permission denied") {
					t.Errorf("missing directory listing reason: %q", logs.String())
				}
				if !bytes.Equal(before, after) {
					t.Error("refused or missing discovery changed registry")
				}
				if mode == "policy-failure" && probes != 0 {
					t.Errorf("policy failure allowed %d catalogue probes", probes)
				}
				if mode == "missing-root" {
					if _, err := os.Stat(genomes); !os.IsNotExist(err) {
						t.Errorf("visibility-only migration created missing root: %v", err)
					}
				} else {
					children, err := os.ReadDir(genomes)
					if err != nil {
						t.Fatal(err)
					}
					if len(children) != 1 || children[0].Name() != "Imported" {
						t.Errorf("refused discovery created duplicate folder: %v", children)
					}
					// The unchanged records must be repairable on the next start.
					failing = false
					if mode == "malformed-catalogue" {
						writeFile(t, config, []byte("[entry]\nname = 'Imported'\nkind = 'genome'\nlegacy_person_id = '"+legacy+"'\n"))
					}
					migrateLegacyRegistryToMyGenomes(t.Context(), genomes, registry, probe)
					got := ReadRegistryFile(t.Context(), registry, nil)
					if got.File == nil || got.File.Visibility[fid].Primary.PersonID != PathID(folder) {
						t.Fatal("retry did not rekey held legacy ID")
					}
				}
			}
		})
	}
}

func TestReadMigrationPlainVisibilitySkipsDiscovery(t *testing.T) {
	for _, existing := range []bool{false, true} {
		for _, emptyPrimary := range []bool{false, true} {
			name := "missing"
			if existing {
				name = "existing"
			}
			if emptyPrimary {
				name += "-empty-person"
			}
			t.Run(name, func(t *testing.T) {
				root := realTempDir(t)
				genomes := filepath.Join(root, "genomes")
				if existing {
					writeFile(t, filepath.Join(genomes, "Imported", GenomeConfigFileName), []byte("[entry]\nname='Imported'\nkind='genome'\n"))
				}
				vis := RegistryVisEntry{Hidden: true}
				if emptyPrimary {
					vis.Primary = &RemovedPrimaryRecord{Slots: []string{"fastq_r1"}}
				}
				reg := RegistryFile{Revision: newHexToken16(), Visibility: map[string]RegistryVisEntry{newHexToken16(): vis}}
				registry := filepath.Join(root, "state", "library.json")
				before, err := json.Marshal(reg)
				if err != nil {
					t.Fatal(err)
				}
				writeFile(t, registry, before)
				depth, scopes, probes := 0, 0, 0
				defer dataless.SetThreadPolicyHookForTest(func(policy int32, fn func() error) error {
					if policy != dataless.IOPolMaterializeDatalessFilesOff {
						t.Errorf("unexpected policy: %d", policy)
					}
					if depth == 0 {
						scopes++
					}
					depth++
					defer func() { depth-- }()
					return fn()
				})()
				migrateLegacyRegistryToMyGenomes(t.Context(), genomes, registry, func(_ context.Context, path string) (bool, error) {
					if filepath.Base(path) == GenomeConfigFileName {
						probes++
					}
					return false, nil
				})
				if scopes != 1 || probes != 0 {
					t.Errorf("plain visibility triggered discovery: scopes=%d catalogue probes=%d", scopes, probes)
				}
				if !existing {
					if _, err := os.Stat(genomes); !os.IsNotExist(err) {
						t.Errorf("plain visibility created missing root: %v", err)
					}
				}
				after, err := os.ReadFile(registry)
				if err != nil {
					t.Fatal(err)
				}
				if !bytes.Equal(before, after) {
					t.Error("plain visibility changed registry")
				}
			})
		}
	}
}

func TestReadMigrationSourceWithoutMaterialization(t *testing.T) {
	for _, mode := range []string{"success", "policy-failure", "online-only", "probe-failure", "content", "content-error", "unrecognized", "hidden", "relative"} {
		t.Run(mode, func(t *testing.T) {
			root := realTempDir(t)
			genomes := filepath.Join(root, "genomes")
			source := filepath.Join(root, "reads", "sample.fq")
			if mode == "content" {
				source = filepath.Join(root, "reads", "sample.txt")
			}
			writeFile(t, source, []byte("@r\nA\n+\nI\n"))
			if mode == "content" {
				writeFile(t, source, []byte("# This data file generated by 23andMe\n# rsid\tchromosome\tposition\tgenotype\nrs12345\t1\t1000\tAA\n"))
			}
			if mode == "content-error" {
				source = filepath.Join(root, "reads", "sample.txt.gz")
				writeFile(t, source, []byte{0x1f, 0x8b})
			}
			if mode == "unrecognized" {
				source = filepath.Join(root, "reads", "sample.unknown")
				writeFile(t, source, []byte("unknown"))
			}
			if mode == "hidden" {
				source = filepath.Join(root, "reads", ".sample.fq")
				writeFile(t, source, []byte("hidden"))
			}
			if mode == "relative" {
				source = filepath.Join("reads", "sample.fq")
			}
			logs := captureMigrationLogs(t)
			legacy, fid := newHexToken16(), PathID(source)
			reg := RegistryFile{Revision: newHexToken16(), People: map[string]RegistryPerson{legacy: {Name: "Imported", Created: true}}, Assignments: map[string]RegistryAssignment{fid: {Person: legacy, Name: "Imported", Location: source}}}
			registry := filepath.Join(root, "state", "library.json")
			before, err := json.Marshal(reg)
			if err != nil {
				t.Fatal(err)
			}
			writeFile(t, registry, before)
			depth, scopes, sourceProbes := 0, 0, 0
			defer dataless.SetThreadPolicyHookForTest(func(policy int32, fn func() error) error {
				if policy != dataless.IOPolMaterializeDatalessFilesOff {
					t.Errorf("unexpected policy: %d", policy)
				}
				if depth == 0 {
					scopes++
					// Registry read and discovery precede the source-folder scope.
					if mode == "policy-failure" && scopes == 3 {
						return errors.New("source policy refused")
					}
				}
				depth++
				defer func() { depth-- }()
				return fn()
			})()
			migrateLegacyRegistryToMyGenomes(t.Context(), genomes, registry, func(_ context.Context, path string) (bool, error) {
				if PathKey(path) == PathKey(source) {
					sourceProbes++
					if depth == 0 {
						t.Error("legacy source probed outside no-materialization scope")
					}
					if mode == "online-only" {
						return true, nil
					}
					if mode == "probe-failure" {
						return false, &os.PathError{Op: "stat", Path: source, Err: os.ErrPermission}
					}
				}
				return false, nil
			})
			after, err := os.ReadFile(registry)
			if err != nil {
				t.Fatal(err)
			}
			if mode == "success" || mode == "content" {
				if sourceProbes == 0 {
					t.Fatal("source was not probed")
				}
				got := ReadRegistryFile(t.Context(), registry, nil)
				if got.File == nil || len(got.File.Assignments) != 0 || len(got.File.People) != 0 {
					t.Fatal("local source not migrated")
				}
			} else {
				if !bytes.Equal(before, after) {
					t.Error("refused source changed registry")
				}
				reason := "source access failed"
				switch mode {
				case "online-only":
					reason = "source is online-only"
				case "content-error":
					reason = "source content read failed"
				case "unrecognized":
					reason = "source type is unrecognized or header-only"
				case "hidden":
					reason = "source name is hidden or invalid"
				case "relative":
					reason = "source location is unusable"
				}
				assertMigrationLog(t, logs.String(), filepath.Dir(source), reason, 1)
				if strings.Contains(logs.String(), filepath.Base(source)) {
					t.Errorf("source filename leaked in diagnostic: %q", logs.String())
				}
				if mode == "policy-failure" && sourceProbes != 0 {
					t.Errorf("policy failure allowed %d source probes", sourceProbes)
				}
				entries, err := os.ReadDir(genomes)
				if err != nil {
					t.Fatal(err)
				}
				if len(entries) != 0 {
					t.Error("refused source created genome folder")
				}
			}
		})
	}
}

func TestReadMigrationExistingFolderReadWithoutMaterialization(t *testing.T) {
	for _, assignments := range []bool{false, true} {
		for _, refuse := range []bool{false, true} {
			t.Run(fmt.Sprintf("assignments=%v/refuse=%v", assignments, refuse), func(t *testing.T) {
				root := realTempDir(t)
				genomes := filepath.Join(root, "genomes")
				folder := filepath.Join(genomes, "Imported")
				config := filepath.Join(folder, GenomeConfigFileName)
				legacy := newHexToken16()
				catalog := []byte("[entry]\nname = 'Imported'\nkind = 'genome'\nlegacy_person_id = '" + legacy + "'\n")
				writeFile(t, config, catalog)
				source := filepath.Join(root, "reads", "sample.fq")
				writeFile(t, source, []byte("@r\nA\n+\nI\n"))
				reg := RegistryFile{Revision: newHexToken16(), People: map[string]RegistryPerson{legacy: {Name: "Renamed"}}}
				if assignments {
					reg.Assignments = map[string]RegistryAssignment{PathID(source): {Person: legacy, Location: source}}
				}
				registry := filepath.Join(root, "state", "library.json")
				before, err := json.Marshal(reg)
				if err != nil {
					t.Fatal(err)
				}
				writeFile(t, registry, before)
				logs := captureMigrationLogs(t)
				depth, probes, scopes := 0, 0, 0
				refuseScope := 3 // after the registry and discovery scopes
				if assignments {
					refuseScope++
				} // source folder comes first
				defer dataless.SetThreadPolicyHookForTest(func(_ int32, fn func() error) error {
					if depth == 0 {
						scopes++
						if refuse && scopes == refuseScope {
							return errors.New("folder evicted after discovery")
						}
					}
					depth++
					defer func() { depth-- }()
					return fn()
				})()
				migrateLegacyRegistryToMyGenomes(t.Context(), genomes, registry, func(_ context.Context, path string) (bool, error) {
					if PathKey(path) == PathKey(config) {
						probes++
						// All catalog probes, including writes, must protect directory access.
						if depth == 0 {
							t.Error("existing catalog probed outside no-materialization scope")
						}
					}
					return false, nil
				})
				after, err := os.ReadFile(registry)
				if err != nil {
					t.Fatal(err)
				}
				if refuse {
					assertMigrationLog(t, logs.String(), folder, "folder evicted after discovery", 1)
					if !bytes.Equal(before, after) {
						t.Error("refused catalog read changed registry")
					}
					got, err := os.ReadFile(config)
					if err != nil {
						t.Fatal(err)
					}
					if !bytes.Equal(catalog, got) {
						t.Error("refused catalog read changed catalog")
					}
					if probes != 1 {
						t.Errorf("refused folder allowed catalog probes: %d", probes)
					}
				} else if bytes.Equal(before, after) {
					t.Error("existing folder not migrated")
				}
			})
		}
	}
}

func TestReadMigrationPrimaryListingRefused(t *testing.T) {
	root := realTempDir(t)
	genomes := filepath.Join(root, "genomes")
	folder := filepath.Join(genomes, "Imported")
	config := filepath.Join(folder, GenomeConfigFileName)
	catalog := []byte("[entry]\nname='Imported'\nkind='genome'\n")
	writeFile(t, config, catalog)
	source := filepath.Join(folder, "sample.bam")
	writeFile(t, source, []byte("local fixture"))
	reg := RegistryFile{Revision: newHexToken16(), People: map[string]RegistryPerson{PathID(folder): {Name: "Renamed", Primary: map[string]string{"alignment": PathID(source)}}}}
	registry := filepath.Join(root, "state", "library.json")
	before, err := json.Marshal(reg)
	if err != nil {
		t.Fatal(err)
	}
	writeFile(t, registry, before)
	depth, scopes, probes := 0, 0, 0
	logs := captureMigrationLogs(t)
	refused := false
	defer dataless.SetThreadPolicyHookForTest(func(_ int32, fn func() error) error {
		if depth == 0 {
			scopes++
			// Registry, discovery, and the existing entry read precede primary listing.
			if scopes == 4 {
				refused = true
				if probes != 2 {
					t.Errorf("listing refusal happened after %d catalog probes, want 2", probes)
				}
				return &os.PathError{Op: "readdir", Path: folder, Err: os.ErrPermission}
			}
		}
		depth++
		defer func() { depth-- }()
		return fn()
	})()
	migrateLegacyRegistryToMyGenomes(t.Context(), genomes, registry, func(_ context.Context, path string) (bool, error) {
		if PathKey(path) == PathKey(config) {
			probes++
		}
		return false, nil
	})
	assertMigrationLog(t, logs.String(), folder, "permission denied", 1)
	if !refused {
		t.Fatal("primary directory listing was not guarded")
	}
	after, err := os.ReadFile(registry)
	if err != nil {
		t.Fatal(err)
	}
	if !bytes.Equal(before, after) {
		t.Error("refused primary listing changed registry")
	}
	got, err := os.ReadFile(config)
	if err != nil {
		t.Fatal(err)
	}
	if !bytes.Equal(catalog, got) {
		t.Error("refused primary listing changed catalog")
	}
}
