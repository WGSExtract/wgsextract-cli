package library

import (
	"bytes"
	"compress/gzip"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/dataless"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/testruntime"
)

// Finding 3 (P0): [entry].excluded without a matching [[files]] record must be hidden (unlisted),
// never placed in unassigned or returned remotely.
func TestMyGenomesExcludedIsHiddenNotUnassigned(t *testing.T) {
	root := realTempDir(t)
	carolDir := filepath.Join(root, "carol")
	writeFile(t, filepath.Join(carolDir, "visible.bam"), buildTestBAM(t, "@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:248956422\n"))
	writeFile(t, filepath.Join(carolDir, "excluded_only.bam"), buildTestBAM(t, "@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:248956422\n"))
	// Intentionally NO [[files]] record for excluded_only.bam!
	writeFile(t, filepath.Join(carolDir, GenomeConfigFileName), []byte(`
[entry]
name = "Carol Example"
excluded = ["excluded_only.bam"]
`))

	svc := NewService(Options{
		AllowedRoots:  []string{root},
		MyGenomesRoot: root,
	})

	full, err := svc.Snapshot(context.Background(), SnapshotOptions{IncludeUnlisted: true})
	if err != nil {
		t.Fatalf("Snapshot full: %v", err)
	}
	carol := findPersonByName(t, full, "Carol Example")
	if len(carol.Files) != 1 || carol.Files[0].Name != "visible.bam" {
		t.Fatalf("expected only visible.bam in Carol's files, got %+v", carol.Files)
	}
	if len(full.Unassigned) != 0 {
		t.Fatalf("excluded file must NOT become unassigned, got %+v", full.Unassigned)
	}
	if len(full.Unlisted) != 1 || full.Unlisted[0].Name != "excluded_only.bam" {
		t.Fatalf("expected excluded_only.bam in unlisted, got %+v", full.Unlisted)
	}

	remote, err := svc.Snapshot(context.Background(), SnapshotOptions{RedactRemote: true})
	if err != nil {
		t.Fatalf("Snapshot remote: %v", err)
	}
	raw, _ := json.Marshal(remote)
	if strings.Contains(string(raw), "excluded_only.bam") {
		t.Fatalf("excluded file leaked into remote response: %s", raw)
	}
}

func TestRegistryUnreadableOnThreadPolicyFailure(t *testing.T) {
	path := filepath.Join(realTempDir(t), "library.json")
	writeFile(t, path, []byte(`{}`))
	failure := errors.New("could not set thread policy")
	defer dataless.SetThreadPolicyHookForTest(func(int32, func() error) error { return failure })()
	if got := ReadRegistryFile(context.Background(), path, nil); got.Status != RegistryUnreadable || !errors.Is(got.Err, failure) {
		t.Fatalf("expected unreadable registry with thread policy failure, got %+v", got)
	}
}

// Finding 4 (P0): Unavailable registry (online-only or corrupt JSON) must fail closed for remote,
// and truncated directory listings must still probe genome-config.toml independently of budget.
func TestUnavailableVisibilityMetadataFailsClosedAndProbesIndependently(t *testing.T) {
	t.Run("OnlineOnlyAndInvalidRegistryFailClosedRemote", func(t *testing.T) {
		root := realTempDir(t)
		regDir := realTempDir(t)
		regPath := filepath.Join(regDir, "library.json")
		writeFile(t, filepath.Join(root, "dana", "d.bam"), buildTestBAM(t, "@HD\tVN:1.6\n"))

		// 1. Missing registry -> absent, remote succeeds.
		svc := NewService(Options{AllowedRoots: []string{root}, RegistryPath: regPath})
		if _, err := svc.Snapshot(context.Background(), SnapshotOptions{RedactRemote: true}); err != nil {
			t.Fatalf("absent registry should allow remote snapshot, got %v", err)
		}

		// 2. Online-only registry -> fail closed for remote!
		writeFile(t, regPath, []byte(`{"revision":"r1","visibility":{},"people":{},"origins":{}}`))
		svcOnline := NewService(Options{
			AllowedRoots: []string{root},
			RegistryPath: regPath,
			IsOnlineOnlyPath: func(_ context.Context, p string) (bool, error) {
				return p == regPath, nil
			},
		})
		if res := ReadRegistryFile(context.Background(), regPath, svcOnline.opts.IsOnlineOnlyPath); res.Status != RegistryOnlineOnly {
			t.Fatalf("expected RegistryOnlineOnly, got %v", res.Status)
		}
		if _, err := svcOnline.Snapshot(context.Background(), SnapshotOptions{RedactRemote: true}); !errors.Is(err, ErrVisibilityPolicyUnavailable) {
			t.Fatalf("expected ErrVisibilityPolicyUnavailable for online-only registry, got %v", err)
		}

		// 3. Invalid JSON registry -> fail closed for remote!
		writeFile(t, regPath, []byte(`{not valid json`))
		if res := ReadRegistryFile(context.Background(), regPath, nil); res.Status != RegistryUnreadable {
			t.Fatalf("expected RegistryUnreadable for invalid JSON, got %v", res.Status)
		}
		if _, err := svc.Snapshot(context.Background(), SnapshotOptions{RedactRemote: true}); !errors.Is(err, ErrVisibilityPolicyUnavailable) {
			t.Fatalf("expected ErrVisibilityPolicyUnavailable for invalid JSON registry, got %v", err)
		}
	})

	t.Run("UnreadableGenomeConfigWithheldFromRemote", func(t *testing.T) {
		root := realTempDir(t)
		badDir := filepath.Join(root, "bad_cat")
		goodDir := filepath.Join(root, "good_cat")
		writeFile(t, filepath.Join(badDir, "secret.bam"), buildTestBAM(t, "@HD\tVN:1.6\n"))
		writeFile(t, filepath.Join(badDir, "sub", "nested_secret.bam"), buildTestBAM(t, "@HD\tVN:1.6\n"))
		writeFile(t, filepath.Join(badDir, GenomeConfigFileName), []byte("invalid = [toml\xff"))
		writeFile(t, filepath.Join(goodDir, "ok.bam"), buildTestBAM(t, "@HD\tVN:1.6\n"))
		writeFile(t, filepath.Join(goodDir, GenomeConfigFileName), []byte("[entry]\nname = \"Good Person\"\n"))

		svc := NewService(Options{AllowedRoots: []string{root}, MyGenomesRoot: root})
		remote, err := svc.Snapshot(context.Background(), SnapshotOptions{RedactRemote: true})
		if err != nil {
			t.Fatalf("remote Snapshot: %v", err)
		}
		raw, _ := json.Marshal(remote)
		body := string(raw)
		if strings.Contains(body, "secret.bam") || strings.Contains(body, "nested_secret.bam") {
			t.Fatalf("files under unreadable genome-config.toml must not publish remotely: %s", body)
		}
		if len(remote.People) != 1 || remote.People[0].Name != "Good Person" {
			t.Fatalf("expected only Good Person in remote, got %+v", remote.People)
		}
	})

	t.Run("TruncatedListingStillProbesGenomeConfigHidden", func(t *testing.T) {
		root := realTempDir(t)
		pdir := filepath.Join(root, "trunc_person")
		bam := buildTestBAM(t, "@HD\tVN:1.6\n")
		// Files sort alphabetically BEFORE "genome-config.toml"!
		for i := 1; i <= 10; i++ {
			writeFile(t, filepath.Join(pdir, fmt.Sprintf("a%02d.bam", i)), bam)
		}
		writeFile(t, filepath.Join(pdir, GenomeConfigFileName), []byte(`
[entry]
name = "Trunc Person"
excluded = ["a02.bam"]

[[files]]
path = "a01.bam"
role = "alignment"
hidden = true
`))

		// MaxEntries = 4 truncates the directory well before genome-config.toml in alphabetical order.
		// Entry 1 = root->trunc_person; then inside trunc_person up to 3 entries (a01, a02, a03).
		svc := NewService(Options{
			AllowedRoots:  []string{root},
			MyGenomesRoot: root,
			MaxEntries:    4,
		})
		remote, err := svc.Snapshot(context.Background(), SnapshotOptions{RedactRemote: true})
		if err != nil {
			t.Fatalf("remote Snapshot: %v", err)
		}
		raw, _ := json.Marshal(remote)
		body := string(raw)
		if strings.Contains(body, "a01.bam") || strings.Contains(body, "a02.bam") {
			t.Fatalf("truncated listing missed genome-config.toml hidden/excluded records: %s", body)
		}
	})
}

// Finding 6 (P1): Concurrent invalidation and SetAllowedRoots never yield nil or obsolete snapshots.
func TestConcurrentInvalidationAndRootSwapNeverNilOrObsolete(t *testing.T) {
	t.Run("MidValidationInvalidateNeverReturnsNil", func(t *testing.T) {
		root := realTempDir(t)
		writeFile(t, filepath.Join(root, "alice", "a.bam"), buildTestBAM(t, "@HD\tVN:1.6\n"))

		var svc *Service
		var trigger atomic.Bool
		svc = NewService(Options{
			AllowedRoots: []string{root},
			IsOnlineOnlyPath: func(_ context.Context, _ string) (bool, error) {
				if trigger.CompareAndSwap(true, false) {
					// Simulate concurrent Invalidate() right between canFastCheck and reloading lastSnapshot.
					svc.Invalidate()
				}
				return false, nil
			},
		})

		// Prime cache.
		if _, err := svc.Snapshot(context.Background(), SnapshotOptions{}); err != nil {
			t.Fatalf("prime Snapshot: %v", err)
		}
		// Trigger invalidation mid-validateCachedTree!
		trigger.Store(true)
		snap, err := svc.Snapshot(context.Background(), SnapshotOptions{})
		if err != nil || snap == nil {
			t.Fatalf("mid-validation invalidation returned nil or error: snap=%v err=%v", snap, err)
		}
		if len(snap.People) != 1 || snap.People[0].Name != "Alice" {
			t.Fatalf("unexpected snapshot after retry: %+v", snap.People)
		}
	})

	t.Run("MidColdScanSetAllowedRootsDiscardsObsoleteResult", func(t *testing.T) {
		root1 := realTempDir(t)
		root2 := realTempDir(t)
		writeFile(t, filepath.Join(root1, "old_person", "old.bam"), buildTestBAM(t, "@HD\tVN:1.6\n"))
		writeFile(t, filepath.Join(root2, "new_person", "new.bam"), buildTestBAM(t, "@HD\tVN:1.6\n"))

		var svc *Service
		var swapped atomic.Bool
		svc = NewService(Options{
			AllowedRoots: []string{root1},
			IsOnlineOnlyPath: func(_ context.Context, p string) (bool, error) {
				if strings.HasSuffix(p, "old.bam") && swapped.CompareAndSwap(false, true) {
					// Swap roots while cold scan of root1 is in flight!
					svc.SetAllowedRoots([]string{root2})
				}
				return false, nil
			},
		})

		snap, err := svc.Snapshot(context.Background(), SnapshotOptions{})
		if err != nil || snap == nil {
			t.Fatalf("Snapshot during root swap: snap=%v err=%v", snap, err)
		}
		if len(snap.People) != 1 || snap.People[0].Name != "New Person" {
			t.Fatalf("expected obsolete root1 result discarded and root2 returned, got %+v", snap.People)
		}
	})

	t.Run("ConcurrentStressRace", func(t *testing.T) {
		root1 := realTempDir(t)
		root2 := realTempDir(t)
		writeFile(t, filepath.Join(root1, "p1", "a.bam"), buildTestBAM(t, "@HD\tVN:1.6\n"))
		writeFile(t, filepath.Join(root2, "p2", "b.bam"), buildTestBAM(t, "@HD\tVN:1.6\n"))

		svc := NewService(Options{AllowedRoots: []string{root1}})
		var wg sync.WaitGroup
		stop := make(chan struct{})
		wg.Add(1)
		go func() {
			defer wg.Done()
			for i := 0; i < 40; i++ {
				if i%2 == 0 {
					svc.SetAllowedRoots([]string{root2})
				} else {
					svc.SetAllowedRoots([]string{root1})
				}
				svc.Invalidate()
				time.Sleep(time.Millisecond)
			}
			close(stop)
		}()

		for w := 0; w < 4; w++ {
			wg.Add(1)
			go func() {
				defer wg.Done()
				for {
					select {
					case <-stop:
						return
					default:
						snap, err := svc.Snapshot(context.Background(), SnapshotOptions{})
						if err != nil {
							t.Errorf("concurrent Snapshot error: %v", err)
							return
						}
						if snap == nil {
							t.Errorf("concurrent Snapshot returned nil")
							return
						}
					}
				}
			}()
		}
		wg.Wait()
	})
}

// Finding 7 (P1): In-place edit of a rejected non-genomic .txt into a microarray invalidates cache
// even when parent dir mtime is unchanged; cancelled scan never caches partial directory.
func TestRejectedCandidateEditAndCancelledPartialScan(t *testing.T) {
	t.Run("InPlaceEditOfNonGenomicTxtInvalidatesWarmCache", func(t *testing.T) {
		root := realTempDir(t)
		pdir := filepath.Join(root, "erin")
		writeFile(t, filepath.Join(pdir, "a.bam"), buildTestBAM(t, "@HD\tVN:1.6\n"))
		txtPath := filepath.Join(pdir, "notes.txt")
		writeFile(t, txtPath, []byte("plain non-genomic notes"))

		dirInfoBefore, err := os.Stat(pdir)
		if err != nil {
			t.Fatal(err)
		}

		svc := NewService(Options{AllowedRoots: []string{root}})
		s1, err := svc.Snapshot(context.Background(), SnapshotOptions{})
		if err != nil {
			t.Fatalf("s1: %v", err)
		}
		erin1 := findPersonByName(t, s1, "Erin")
		if len(erin1.Files) != 1 {
			t.Fatalf("expected 1 file initially, got %+v", erin1.Files)
		}

		// Edit notes.txt in-place into a valid 23andMe microarray and restore parent dir mtime!
		writeFile(t, txtPath, []byte("# This data file generated by 23andMe\n# build 37\n# rsid\tchromosome\tposition\tgenotype\nrs12345\t1\t100\tAA\n"))
		later := time.Now().Add(4 * time.Second)
		_ = os.Chtimes(txtPath, later, later)
		_ = os.Chtimes(pdir, dirInfoBefore.ModTime(), dirInfoBefore.ModTime())

		s2, err := svc.Snapshot(context.Background(), SnapshotOptions{})
		if err != nil {
			t.Fatalf("s2: %v", err)
		}
		if s2.Version == s1.Version {
			t.Fatal("expected Version to change after in-place edit of rejected .txt into microarray")
		}
		erin2 := findPersonByName(t, s2, "Erin")
		if len(erin2.Files) != 2 {
			t.Fatalf("expected 2 files after notes.txt became microarray, got %+v", erin2.Files)
		}
		raw := findFileByName(t, erin2.Files, "notes.txt")
		if raw.Kind != KindRAW {
			t.Fatalf("expected KindRAW for notes.txt, got %+v", raw)
		}
	})

	t.Run("CancelledScanDoesNotCachePartialListing", func(t *testing.T) {
		root := realTempDir(t)
		pdir := filepath.Join(root, "frank")
		bam := buildTestBAM(t, "@HD\tVN:1.6\n")
		for i := 0; i < 5; i++ {
			writeFile(t, filepath.Join(pdir, fmt.Sprintf("f%d.bam", i)), bam)
		}

		ctx, cancel := context.WithCancel(context.Background())
		var calls atomic.Int32
		svc := NewService(Options{
			AllowedRoots: []string{root},
			IsOnlineOnlyPath: func(c context.Context, _ string) (bool, error) {
				if c.Err() != nil {
					return false, c.Err()
				}
				if calls.Add(1) == 2 {
					cancel()
					return false, context.Canceled
				}
				return false, nil
			},
		})

		if _, err := svc.Snapshot(ctx, SnapshotOptions{}); !errors.Is(err, context.Canceled) {
			t.Fatalf("expected context.Canceled from aborted scan, got %v", err)
		}

		// Subsequent full scan with fresh context MUST see all 5 files (no cached partial dir!).
		snap, err := svc.Snapshot(context.Background(), SnapshotOptions{})
		if err != nil {
			t.Fatalf("follow-up Snapshot: %v", err)
		}
		frank := findPersonByName(t, snap, "Frank")
		if len(frank.Files) != 5 {
			t.Fatalf("expected all 5 files after cancelled scan, got %d: %+v", len(frank.Files), frank.Files)
		}
	})
}

// Finding 8 (P1): Directory opening and ReadDir must run inside dataless.WithoutMaterialization
// even when a directory has zero files to inspect.
func TestDirectoryEnumerationProtectedByWithoutMaterialization(t *testing.T) {
	root := realTempDir(t)
	if err := os.MkdirAll(filepath.Join(root, "empty_person"), 0o755); err != nil {
		t.Fatal(err)
	}

	var offCalls atomic.Int64
	restore := dataless.SetThreadPolicyHookForTest(func(policy int32, fn func() error) error {
		if policy == dataless.IOPolMaterializeDatalessFilesOff {
			offCalls.Add(1)
		}
		return fn()
	})
	defer restore()

	svc := NewService(Options{AllowedRoots: []string{root}})
	if _, err := svc.Snapshot(context.Background(), SnapshotOptions{}); err != nil {
		t.Fatalf("cold Snapshot: %v", err)
	}
	coldCalls := offCalls.Load()
	if coldCalls == 0 {
		t.Fatal("expected cold directory walk/ReadDir wrapped in WithoutMaterialization")
	}

	// Warm validation must also wrap OpenDirNoFollow/OpenChildDirNoFollow in WithoutMaterialization.
	if _, err := svc.Snapshot(context.Background(), SnapshotOptions{}); err != nil {
		t.Fatalf("warm Snapshot: %v", err)
	}
	if offCalls.Load() <= coldCalls {
		t.Fatalf("expected warm validateCachedTree wrapped in WithoutMaterialization: cold=%d total=%d", coldCalls, offCalls.Load())
	}
}

// Python consumes browse fingerprints and implements the matching file-version format;
// Go enforces versions. Windows BirthTimeNs separates Python generation stamps from ChangeTime.
func TestPythonVersionCompatibilityAndBirthTimeStamp(t *testing.T) {
	t.Run("FileStampBirthTimeVsChangeTime", func(t *testing.T) {
		st1 := FileStamp{Dev: 1, Ino: 2, Size: 100, MtimeNs: 1000, CtimeNs: 2000, BirthTimeNs: 500}
		st2 := FileStamp{Dev: 1, Ino: 2, Size: 100, MtimeNs: 1000, CtimeNs: 3000, BirthTimeNs: 500}
		// Internal cache sees ChangeTime diff (st1 != st2).
		if st1 == st2 {
			t.Fatal("expected internal FileStamp to distinguish CtimeNs/ChangeTime")
		}
		// Python-compatible tuple uses BirthTimeNs (identical when only ChangeTime changed).
		if st1.PythonTuple() != st2.PythonTuple() {
			t.Fatalf("expected identical PythonTuple using BirthTimeNs: %v vs %v", st1.PythonTuple(), st2.PythonTuple())
		}
		if st1.PythonTuple()[4] != 500 {
			t.Fatalf("expected BirthTimeNs=500 in PythonTuple[4], got %d", st1.PythonTuple()[4])
		}
	})

	t.Run("NativeBrowseFileVersionMatchesPython", func(t *testing.T) {
		pyBin, srcDir := findRepoPython(t)
		bam := buildTestBAM(t, "@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:248956422\n")
		// Fingerprints treat files as bytes. Vary the padding so an off-by-one
		// middle sample changes the digest; an odd size exercises floor division.
		sampled := make([]byte, 4*4096+1)
		for i := range sampled {
			sampled[i] = byte(i % 251)
		}
		copy(sampled, bam)
		for _, tc := range []struct {
			name string
			data []byte
		}{
			{"WholeFile", bam},
			{"OddSizeSampled", sampled},
		} {
			t.Run(tc.name, func(t *testing.T) {
				root := realTempDir(t)
				name := "josé-garcía.bam"
				path := filepath.Join(root, name)
				writeFile(t, path, tc.data)
				dir, err := confined.OpenDirNoFollow(root)
				if err != nil {
					t.Fatal(err)
				}
				defer dir.Close()
				fingerprint, stamp, err := ComputeBrowseFingerprint(dir, name)
				if err != nil {
					t.Fatal(err)
				}
				version := ComputeFileVersion(path, stamp, fingerprint)
				if version == "" {
					t.Fatal("native browse file version is empty")
				}

				// Call the surviving Python browse implementation, not a copy of its hashing logic.
				cmd := exec.Command(pyBin, "-c", `
import json, sys
from pathlib import Path
from wgsextract_cli.server.library_browse import _file_version, _fingerprint

root = Path(sys.argv[1])
name = sys.argv[2]
path = root / name
info = path.stat()
with path.open("rb") as stream:
    fingerprint = _fingerprint(stream, info)
print(json.dumps({"fingerprint": fingerprint, "version": _file_version(root, (name,), info, fingerprint)}))
`, root, name)
				cmd.Env = append(os.Environ(), "PYTHONPATH="+srcDir)
				out, err := cmd.CombinedOutput()
				if err != nil {
					t.Fatalf("Python browse file version: %v\n%s\nInstall the locked dependencies from the repo root with `pixi install --locked -e dev`, then run `pixi run --locked -e dev go -C daemon test ./internal/library`.", err, out)
				}
				var result struct {
					Fingerprint string `json:"fingerprint"`
					Version     string `json:"version"`
				}
				if err := json.Unmarshal(bytes.TrimSpace(out), &result); err != nil {
					t.Fatalf("unmarshal Python browse result %q: %v", out, err)
				}
				if result.Fingerprint != fingerprint || result.Version != version {
					t.Fatalf("browse identity mismatch: Python=%+v Go fingerprint=%s version=%s", result, fingerprint, version)
				}
			})
		}
	})

	t.Run("NativeVersionAcceptedByEditPerson", func(t *testing.T) {
		root := realTempDir(t)
		regDir := realTempDir(t)
		regPath := filepath.Join(regDir, "library.json")

		// Keep the original mixed-file, non-ASCII folder fixture for native snapshot/edit coverage.
		personDir := filepath.Join(root, "josé-garcía")
		writeFile(t, filepath.Join(personDir, "sample.bam"), buildTestBAM(t, "@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:248956422\n"))
		writeFile(t, filepath.Join(personDir, "reads.fastq"), []byte("@r1\nACGT\n+\nIIII\n"))

		svc := NewService(Options{
			AllowedRoots: []string{root},
			RegistryPath: regPath,
		})
		snap, err := svc.Snapshot(context.Background(), SnapshotOptions{IncludeUnlisted: true})
		if err != nil {
			t.Fatalf("native Snapshot: %v", err)
		}
		if len(snap.People) != 1 {
			t.Fatalf("expected 1 person, got %+v", snap.People)
		}
		personID := snap.People[0].ID

		rev, err := svc.EditPerson(context.Background(), personID, EditPersonRequest{
			Version: snap.Version, Name: "Jose Updated", Note: "Verified edit", HasNote: true,
		})
		if err != nil {
			t.Fatalf("EditPerson rejected native snapshot version %q: %v", snap.Version, err)
		}
		if rev.Version == "" || rev.Version == snap.Version || rev.RefreshRequired {
			t.Fatalf("expected updated version after edit, got %+v (prev %q)", rev, snap.Version)
		}

		// The next snapshot must match the edit receipt without manual invalidation.
		snap2, err := svc.Snapshot(context.Background(), SnapshotOptions{})
		if err != nil {
			t.Fatalf("post-edit native Snapshot: %v", err)
		}
		if len(snap2.People) != 1 || snap2.People[0].Name != "Jose Updated" || snap2.People[0].Note != "Verified edit" {
			t.Fatalf("unexpected person after edit: %+v", snap2.People)
		}
		if snap2.Version != rev.Version {
			t.Fatalf("post-edit version mismatch: snapshot=%s receipt=%s", snap2.Version, rev.Version)
		}

		persisted, err := os.ReadFile(regPath)
		if err != nil {
			t.Fatal(err)
		}
		var registry RegistryFile
		if err := json.Unmarshal(persisted, &registry); err != nil {
			t.Fatal(err)
		}
		if person := registry.People[personID]; person.Name != "Jose Updated" || person.Note != "Verified edit" {
			t.Fatalf("edit not persisted in fresh registry: %+v", person)
		}
		_, err = svc.EditPerson(context.Background(), personID, EditPersonRequest{
			Version: snap.Version, Name: "Stale edit",
		})
		if ae, ok := AsAPIError(err); !ok || ae.Status != 409 || ae.Code != "library_changed" {
			t.Fatalf("expected 409 library_changed for stale snapshot version, got %v", err)
		}
		after, err := os.ReadFile(regPath)
		if err != nil {
			t.Fatal(err)
		}
		if !bytes.Equal(after, persisted) {
			t.Fatal("stale edit changed persisted registry bytes")
		}
	})
}

func findRepoPython(t *testing.T) (string, string) {
	t.Helper()
	wd, err := os.Getwd()
	if err != nil {
		t.Fatal(err)
	}
	// daemon/internal/library -> repo root is 3 levels up.
	repoRoot := filepath.Clean(filepath.Join(wd, "..", "..", ".."))
	srcDir := filepath.Join(repoRoot, "src")
	if _, err := os.Stat(filepath.Join(srcDir, "wgsextract_cli", "server", "library_browse.py")); err != nil {
		t.Fatalf("Python browse source unavailable: %v", err)
	}
	candidates := []string{
		filepath.Join(repoRoot, ".pixi", "envs", "default", "bin", "python"),
		filepath.Join(repoRoot, ".pixi", "envs", "default", "python.exe"),
	}
	for _, c := range candidates {
		if _, err := os.Stat(c); err == nil {
			return c, srcDir
		} else if !errors.Is(err, os.ErrNotExist) {
			t.Fatalf("inspect repo Python %q: %v", c, err)
		}
	}
	if p, err := testruntime.Python(t, "python3", "python"); err == nil {
		return p, srcDir
	}
	t.Skip("Python interpreter unavailable; from the repo root run `pixi install --locked -e dev`, then `pixi run --locked -e dev go -C daemon test ./internal/library`")
	return "", ""
}

// Finding 10 (P1): Persisted library.json assignments honored (by verified browse fingerprint)
// and desktop file.selection populated on IncludeUnlisted=true.
func TestPersistedAssignmentsAndDesktopSelections(t *testing.T) {
	base := realTempDir(t)
	// Root named "people" is a people container, so top-level files stay unassigned unless assigned in library.json.
	root := filepath.Join(base, "people")
	regDir := realTempDir(t)
	regPath := filepath.Join(regDir, "library.json")

	goodPath := filepath.Join(root, "assigned.bam")
	badFPPath := filepath.Join(root, "tampered.bam")
	onlinePath := filepath.Join(root, "evicted.bam")
	writeFile(t, goodPath, buildTestBAM(t, "@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:248956422\n"))
	writeFile(t, badFPPath, buildTestBAM(t, "@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:248956422\n"))
	writeFile(t, onlinePath, []byte("placeholder"))

	dirFD, err := confined.OpenDirNoFollow(root)
	if err != nil {
		t.Fatal(err)
	}
	goodFP, goodStamp, err := ComputeBrowseFingerprint(dirFD, "assigned.bam")
	_ = dirFD.Close()
	if err != nil {
		t.Fatalf("ComputeBrowseFingerprint: %v", err)
	}

	regDoc := map[string]any{
		"revision": "rev-assign-1",
		"assignments": map[string]any{
			PathID(goodPath): map[string]any{
				"person":      "person-grace-01",
				"name":        "Grace Hopper",
				"fingerprint": goodFP,
				"location":    goodPath,
			},
			PathID(badFPPath): map[string]any{
				"person":      "person-wrong-02",
				"name":        "Wrong Person",
				"fingerprint": "0000000000000000000000000000000000000000000000000000000000000000",
				"location":    badFPPath,
			},
		},
		"people":     map[string]any{},
		"visibility": map[string]any{},
		"origins":    map[string]any{},
	}
	regRaw, _ := json.Marshal(regDoc)
	writeFile(t, regPath, regRaw)

	svc := NewService(Options{
		AllowedRoots: []string{root},
		RegistryPath: regPath,
		IsOnlineOnlyPath: func(_ context.Context, p string) (bool, error) {
			return p == onlinePath, nil
		},
	})

	// Full desktop view (IncludeUnlisted: true) must honor valid assignment AND attach verified Selection!
	full, err := svc.Snapshot(context.Background(), SnapshotOptions{IncludeUnlisted: true})
	if err != nil {
		t.Fatalf("Snapshot full: %v", err)
	}
	grace := findPersonByName(t, full, "Grace Hopper")
	if len(grace.Files) != 1 || grace.Files[0].Name != "assigned.bam" {
		t.Fatalf("expected assigned.bam assigned to Grace Hopper, got %+v", grace.Files)
	}
	assignedSel := grace.Files[0].Selection
	wantFV := ComputeFileVersion(goodPath, goodStamp, goodFP)
	if assignedSel == nil || assignedSel.Root != PathID(root) || assignedSel.Path != "assigned.bam" || assignedSel.FileVersion != wantFV {
		t.Fatalf("unexpected assigned.bam selection: got=%+v wantFV=%s", assignedSel, wantFV)
	}

	// tampered.bam (mismatched fingerprint) stays unassigned, WITH a valid Selection so desktop UI can reassign it!
	tampered := findFileByName(t, full.Unassigned, "tampered.bam")
	if tampered.Selection == nil || tampered.Selection.Root != PathID(root) || tampered.Selection.Path != "tampered.bam" || tampered.Selection.FileVersion == "" {
		t.Fatalf("expected verified Selection on unassigned local file tampered.bam, got %+v", tampered.Selection)
	}

	// evicted.bam (online-only) stays unassigned WITHOUT Selection!
	evicted := findFileByName(t, full.Unassigned, "evicted.bam")
	if evicted.Status != StatusOnlineOnly || evicted.Selection != nil {
		t.Fatalf("expected online-only file to omit Selection, got %+v", evicted)
	}

	// Summary & remote views MUST strip Selection.
	summary, err := svc.Snapshot(context.Background(), SnapshotOptions{IncludeUnlisted: false})
	if err != nil {
		t.Fatal(err)
	}
	if summary.People[0].Files[0].Selection != nil {
		t.Fatalf("summary view must omit Selection, got %+v", summary.People[0].Files[0].Selection)
	}
}

// Finding 11 (P1): compressed_copy_id must only be set when bounded byte-for-byte equivalence
// with a ready, indexable BGZF copy is established.
func TestCompressedCopyIDRequiresVerifiedEquivalence(t *testing.T) {
	root := realTempDir(t)
	pdir := filepath.Join(root, "helen")

	vcfA := "##fileformat=VCFv4.2\n##contig=<ID=chr1,length=248956422>\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\nchr1\t100\t.\tA\tG\t.\tPASS\t.\n"
	vcfB := "##fileformat=VCFv4.2\n##contig=<ID=chr1,length=248956422>\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\nchr1\t200\t.\tC\tT\t.\tPASS\t.\n"

	// 2. Same-named BGZF sibling with DIFFERENT content -> compressed_copy_id MUST BE EMPTY!
	writeFile(t, filepath.Join(pdir, "mismatch.vcf"), []byte(vcfA))
	writeFile(t, filepath.Join(pdir, "mismatch.vcf.gz"), buildTestBGZF(t, []byte(vcfB)))

	// 3. Same-named plain-gzip (NOT BGZF) sibling with identical content -> MUST BE EMPTY!
	writeFile(t, filepath.Join(pdir, "plain_gz.vcf"), []byte(vcfA))
	var gzBuf bytes.Buffer
	gz := gzip.NewWriter(&gzBuf)
	_, _ = gz.Write([]byte(vcfA))
	_ = gz.Close()
	writeFile(t, filepath.Join(pdir, "plain_gz.vcf.gz"), gzBuf.Bytes())

	// 4. Same-named ONLINE-ONLY sibling -> MUST BE EMPTY (and never opened)!
	writeFile(t, filepath.Join(pdir, "cloud.vcf"), []byte(vcfA))
	cloudCopy := filepath.Join(pdir, "cloud.vcf.gz")
	writeFile(t, cloudCopy, []byte("not-opened-cloud-placeholder"))

	// 5. Same-named BGZF sibling with STALE .tbi -> MUST BE EMPTY!
	writeFile(t, filepath.Join(pdir, "stale.vcf"), []byte(vcfA))
	staleCopy := filepath.Join(pdir, "stale.vcf.gz")
	writeFile(t, staleCopy, buildTestBGZF(t, []byte(vcfA)))
	staleTBI := staleCopy + ".tbi"
	writeFile(t, staleTBI, []byte("TBI"))
	past := time.Now().Add(-30 * time.Second)
	_ = os.Chtimes(staleTBI, past, past)

	svc := NewService(Options{
		AllowedRoots: []string{root},
		IsOnlineOnlyPath: func(_ context.Context, p string) (bool, error) {
			return p == cloudCopy, nil
		},
	})

	lib, err := svc.Snapshot(context.Background(), SnapshotOptions{})
	if err != nil {
		t.Fatalf("Snapshot: %v", err)
	}
	helen := findPersonByName(t, lib, "Helen")

	if f := findFileByName(t, helen.Files, "mismatch.vcf"); f.CompressedCopyID != "" {
		t.Fatalf("same-named sibling with different content must NOT set compressed_copy_id, got %q", f.CompressedCopyID)
	}
	if f := findFileByName(t, helen.Files, "plain_gz.vcf"); f.CompressedCopyID != "" {
		t.Fatalf("non-BGZF gzip sibling must NOT set compressed_copy_id, got %q", f.CompressedCopyID)
	}
	if f := findFileByName(t, helen.Files, "cloud.vcf"); f.CompressedCopyID != "" {
		t.Fatalf("online-only sibling must NOT set compressed_copy_id, got %q", f.CompressedCopyID)
	}
	if f := findFileByName(t, helen.Files, "stale.vcf"); f.CompressedCopyID != "" {
		t.Fatalf("stale-indexed sibling must NOT set compressed_copy_id, got %q", f.CompressedCopyID)
	}
}

func TestPythonCanonicalJSONEscapesDEL(t *testing.T) {
	if got := string(encodePythonCanonicalJSON("sample\x7f.vcf")); got != `"sample\u007f.vcf"` {
		t.Fatalf("canonical JSON = %s", got)
	}
}

func TestBGZFEOFReadFailureIsNotVerified(t *testing.T) {
	f, err := os.Open(realTempDir(t))
	if err != nil {
		t.Fatal(err)
	}
	defer f.Close()
	_, _, verified := checkBGZFEOFMissing(f, 100)
	if verified {
		t.Fatal("failed trailer read was treated as verified EOF")
	}
}

func TestRegistryLocationExtrasRecordDependencies(t *testing.T) {
	root := realTempDir(t)
	path := filepath.Join(root, ".hidden", "sample.vcf")
	writeFile(t, path, []byte("##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"))
	svc := NewService(Options{AllowedRoots: []string{root}})
	reg := &RegistryFile{Visibility: map[string]RegistryVisEntry{PathID(path): {Location: path}}}
	for _, exists := range []bool{true, false} {
		if !exists {
			if err := os.Remove(path); err != nil {
				t.Fatal(err)
			}
		}
		entries, files, truncated := 0, 0, false
		_, _, deps, err := svc.resolveRegistryExtras(context.Background(), []string{root}, []string{root}, Options{MaxEntries: 100, MaxFiles: 100}, &entries, &files, &truncated, reg, nil, false, dataless.IsOnlineOnlyPath)
		if err != nil {
			t.Fatal(err)
		}
		if len(deps) != 1 || deps[0].Path != path || deps[0].Exists != exists {
			t.Fatalf("location dependency exists=%v: %+v", exists, deps)
		}
	}
}

func TestCancelledVCFCopyComparisonDoesNotCacheInequality(t *testing.T) {
	root := realTempDir(t)
	src := filepath.Join(root, "sample.vcf")
	dest := vcfCopyDestination(src)
	raw := []byte("##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n")
	writeFile(t, src, raw)
	var compressed bytes.Buffer
	gz := gzip.NewWriter(&compressed)
	_, _ = gz.Write(raw)
	if err := gz.Close(); err != nil {
		t.Fatal(err)
	}
	writeFile(t, dest, compressed.Bytes())
	old := time.Now().Add(-time.Hour)
	stamps := map[string]FileStamp{}
	for id, path := range map[string]string{"src": src, "dest": dest} {
		if err := os.Chtimes(path, old, old); err != nil {
			t.Fatal(err)
		}
		meta, err := confined.StatPath(path, false)
		if err != nil {
			t.Fatal(err)
		}
		stamps[id] = stampFromMeta(meta)
	}
	files := []LibraryFile{{ID: "src", Kind: KindVCF, Readiness: &LibraryReadiness{PlainVCF: true}}, {ID: "dest", Kind: KindVCF, Status: StatusReady, Readiness: &LibraryReadiness{Index: "missing"}}}
	svc := NewService(Options{AllowedRoots: []string{root}})
	svc.observationClockNs = func() int64 { return time.Now().Add(time.Hour).UnixNano() }
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	svc.relateVCFCopies(ctx, files, map[string]string{"src": src, "dest": dest}, stamps, false, dataless.IsOnlineOnlyPath)
	key := vcfCopyCacheKey{SourcePath: src, CopyPath: dest, SourceStamp: stamps["src"], CopyStamp: stamps["dest"]}
	if _, cached := svc.cache.getVCFCopy(key); cached {
		t.Fatal("cancelled comparison poisoned negative cache")
	}
}

func TestVCFOrderMissingProbeIsNotConclusive(t *testing.T) {
	path := filepath.Join(realTempDir(t), "missing.vcf.gz")
	if got, completed := checkVCFOrderOnDisk(path, FileStamp{Size: 100}, true); got == "" || completed {
		t.Fatal("missing probe returned conclusive empty order result")
	}
}
