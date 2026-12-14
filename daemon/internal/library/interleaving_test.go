package library

import (
	"bytes"
	"context"
	"net/http"
	"os"
	"path/filepath"
	"sync"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
)

// TestInterleavingConcurrentCatalogRegistryAndWorkspaceSavesRejectStaleStamp verifies
// optimistic-concurrency protection across all three confined library writers: when two
// goroutines load the same FileStamp/Revision and race from a channel barrier to save
// conflicting updates, strictly one succeeds and the second fails with 409 library_changed.
func TestInterleavingConcurrentCatalogRegistryAndWorkspaceSavesRejectStaleStamp(t *testing.T) {
	noOnline := func(context.Context, string) (bool, error) { return false, nil }

	t.Run("genome-config.toml", func(t *testing.T) {
		folder := realTempDir(t)
		initial := &MyGenomesEntry{
			Folder:           folder,
			Name:             "Initial",
			Kind:             "genome",
			PrimaryBySlot:    map[string]string{},
			PrimaryByPathKey: map[string]string{},
			OriginByPathKey:  map[string]Origin{},
			ExcludedPathKeys: map[string]struct{}{},
			Raw:              map[string]any{},
		}
		if err := WriteGenomeConfigConfined(context.Background(), initial, noOnline); err != nil {
			t.Fatalf("initial WriteGenomeConfigConfined: %v", err)
		}
		stamp := *initial.ConfigStamp

		makeCandidate := func(name string) *MyGenomesEntry {
			st := stamp
			return &MyGenomesEntry{
				Folder:           folder,
				Name:             name,
				Kind:             "genome",
				ConfigStamp:      &st,
				PrimaryBySlot:    map[string]string{},
				PrimaryByPathKey: map[string]string{},
				OriginByPathKey:  map[string]Origin{},
				ExcludedPathKeys: map[string]struct{}{},
				Raw:              map[string]any{},
			}
		}

		cands := []*MyGenomesEntry{makeCandidate("Alice-Writer"), makeCandidate("Bob-Writer")}
		start := make(chan struct{})
		errs := make([]error, 2)
		var wg sync.WaitGroup
		for i := range 2 {
			wg.Add(1)
			go func(idx int) {
				defer wg.Done()
				<-start
				errs[idx] = WriteGenomeConfigConfined(context.Background(), cands[idx], noOnline)
			}(i)
		}
		close(start)
		wg.Wait()

		winnerIdx := assertExactlyOneWonAndOneLibraryChanged(t, errs)
		dirFD, derr := confined.OpenDirNoFollow(folder)
		if derr != nil {
			t.Fatal(derr)
		}
		defer dirFD.Close()
		reloaded, _ := ReadGenomeConfigConfined(context.Background(), dirFD, folder, noOnline)
		if reloaded.Unreadable || reloaded.Entry == nil {
			t.Fatalf("reloaded genome-config unreadable: %+v", reloaded)
		}
		if reloaded.Entry.Name != cands[winnerIdx].Name {
			t.Fatalf("on-disk name %q does not match winner %q", reloaded.Entry.Name, cands[winnerIdx].Name)
		}
	})

	t.Run("library.json", func(t *testing.T) {
		regPath := filepath.Join(realTempDir(t), "library.json")
		initReg := &RegistryFile{
			Revision:    "rev-0",
			Assignments: map[string]RegistryAssignment{},
			People:      map[string]RegistryPerson{},
			Visibility:  map[string]RegistryVisEntry{},
		}
		initStamp, err := WriteRegistryFileConfined(context.Background(), regPath, initReg, nil, "", noOnline)
		if err != nil {
			t.Fatalf("initial WriteRegistryFileConfined: %v", err)
		}

		revs := []string{"rev-writer-a", "rev-writer-b"}
		start := make(chan struct{})
		errs := make([]error, 2)
		var wg sync.WaitGroup
		for i := range 2 {
			wg.Add(1)
			go func(idx int) {
				defer wg.Done()
				st := *initStamp
				reg := &RegistryFile{
					Revision:    revs[idx],
					Assignments: map[string]RegistryAssignment{},
					People:      map[string]RegistryPerson{},
					Visibility:  map[string]RegistryVisEntry{},
				}
				<-start
				_, errs[idx] = WriteRegistryFileConfined(context.Background(), regPath, reg, &st, "rev-0", noOnline)
			}(i)
		}
		close(start)
		wg.Wait()

		winnerIdx := assertExactlyOneWonAndOneLibraryChanged(t, errs)
		reloaded := ReadRegistryFile(context.Background(), regPath, noOnline)
		if reloaded.Status != RegistryOK || reloaded.File == nil {
			t.Fatalf("reloaded registry unreadable: %+v", reloaded)
		}
		if reloaded.File.Revision != revs[winnerIdx] {
			t.Fatalf("on-disk revision %q does not match winner %q", reloaded.File.Revision, revs[winnerIdx])
		}
	})

	t.Run("wgsextract.sample.toml", func(t *testing.T) {
		folder := realTempDir(t)
		sampleFile := filepath.Join(folder, "sample.bam")
		if err := os.WriteFile(sampleFile, []byte("BAM\x01payload"), 0o600); err != nil {
			t.Fatal(err)
		}
		if err := WriteSampleWorkspaceOverrideConfined(context.Background(), folder, sampleFile, true, map[string]string{"sex": "Unknown"}, nil, noOnline); err != nil {
			t.Fatalf("initial WriteSampleWorkspaceOverrideConfined: %v", err)
		}
		wsPath := filepath.Join(folder, WorkspaceFileName)
		meta, err := statLocalPathNoFollow(wsPath)
		if err != nil {
			t.Fatal(err)
		}
		initStamp := stampFromMeta(meta)

		sexes := []string{"Male", "Female"}
		start := make(chan struct{})
		errs := make([]error, 2)
		var wg sync.WaitGroup
		for i := range 2 {
			wg.Add(1)
			go func(idx int) {
				defer wg.Done()
				st := initStamp
				<-start
				errs[idx] = WriteSampleWorkspaceOverrideConfined(
					context.Background(),
					folder,
					sampleFile,
					true,
					map[string]string{"sex": sexes[idx]},
					&st,
					noOnline,
				)
			}(i)
		}
		close(start)
		wg.Wait()

		winnerIdx := assertExactlyOneWonAndOneLibraryChanged(t, errs)
		dirFD, derr := confined.OpenDirNoFollow(folder)
		if derr != nil {
			t.Fatal(derr)
		}
		defer dirFD.Close()
		ws, _ := ReadSampleWorkspaceConfined(context.Background(), dirFD, folder, true, false, noOnline)
		if ws == nil || !ws.Valid {
			t.Fatalf("reloaded workspace invalid: %+v", ws)
		}
		if got := ws.FolderOverride["sex"]; got != sexes[winnerIdx] {
			t.Fatalf("on-disk workspace sex %q does not match winner %q", got, sexes[winnerIdx])
		}
	})
}

func assertExactlyOneWonAndOneLibraryChanged(t *testing.T, errs []error) int {
	t.Helper()
	winnerIdx := -1
	conflicts := 0
	for i, err := range errs {
		if err == nil {
			if winnerIdx >= 0 {
				t.Fatalf("both concurrent stale-stamp writers succeeded (lost update!)")
			}
			winnerIdx = i
			continue
		}
		apiErr, ok := AsAPIError(err)
		if !ok || apiErr.Status != http.StatusConflict || apiErr.Code != "library_changed" {
			t.Fatalf("writer %d expected 409 library_changed, got %v", i, err)
		}
		conflicts++
	}
	if winnerIdx < 0 || conflicts != 1 {
		t.Fatalf("expected 1 winner and 1 library_changed conflict, got winner=%d conflicts=%d errs=%v", winnerIdx, conflicts, errs)
	}
	return winnerIdx
}

// TestInterleavingSaveAndDeletePersonPhotoStrictlySerialized races JPEG upload, PNG
// upload, and photo deletion on the same person folder from a channel barrier, proving
// lockPersonPhotoFolder serializes all operations cleanly, releases its refcounted entry,
// and leaves at most one active person_photo.* file with no stale shadowed sibling.
func TestInterleavingSaveAndDeletePersonPhotoStrictlySerialized(t *testing.T) {
	tmp := realTempDir(t)
	root := filepath.Join(tmp, "genomes")
	personDir := filepath.Join(root, "Ada Lovelace")
	stateDir := filepath.Join(tmp, "state")
	if err := os.MkdirAll(personDir, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(stateDir, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(personDir, "ada.vcf"), []byte("##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"), 0o600); err != nil {
		t.Fatal(err)
	}

	svc := NewService(Options{
		AllowedRoots: []string{root},
		RegistryPath: filepath.Join(stateDir, "library.json"),
		IsOnlineOnlyPath: func(context.Context, string) (bool, error) {
			return false, nil
		},
	})
	snap, err := svc.Snapshot(context.Background(), SnapshotOptions{IncludeUnlisted: true})
	if err != nil {
		t.Fatalf("Snapshot: %v", err)
	}
	if len(snap.People) != 1 {
		t.Fatalf("expected 1 person, got %d", len(snap.People))
	}
	personID := snap.People[0].ID

	// Minimal valid JPEG & PNG magic headers matching SniffImageType.
	jpegBytes := append([]byte{0xFF, 0xD8, 0xFF, 0xE0, 0x00, 0x10, 'J', 'F', 'I', 'F', 0x00}, bytes.Repeat([]byte{0x01}, 32)...)
	pngBytes := append([]byte{0x89, 'P', 'N', 'G', '\r', '\n', 0x1A, '\n'}, bytes.Repeat([]byte{0x02}, 32)...)

	start := make(chan struct{})
	errs := make([]error, 3)
	var wg sync.WaitGroup

	wg.Add(3)
	go func() {
		defer wg.Done()
		<-start
		_, errs[0] = svc.UploadPersonPhoto(context.Background(), personID, jpegBytes)
	}()
	go func() {
		defer wg.Done()
		<-start
		_, errs[1] = svc.UploadPersonPhoto(context.Background(), personID, pngBytes)
	}()
	go func() {
		defer wg.Done()
		<-start
		_, _, errs[2] = svc.DeletePersonPhoto(context.Background(), personID)
	}()

	close(start)
	wg.Wait()

	for i, opErr := range errs {
		if opErr != nil {
			t.Fatalf("photo op %d failed: %v", i, opErr)
		}
	}

	// Refcounted folder lock map must have no leaked entry for personDir.
	folderPhotoLocksMu.Lock()
	_, leaked := folderPhotoLocks[PathKey(personDir)]
	folderPhotoLocksMu.Unlock()
	if leaked {
		t.Fatal("folderPhotoLocks leaked entry after concurrent photo ops completed")
	}

	// At most one person_photo.* file may remain (no stale superseded extension left behind).
	entries, err := os.ReadDir(personDir)
	if err != nil {
		t.Fatal(err)
	}
	photoCount := 0
	for _, de := range entries {
		if isUploadPhotoName(de.Name()) {
			photoCount++
		}
	}
	if photoCount > 1 {
		t.Fatalf("expected at most 1 person_photo.* file after serialized upload/delete race, found %d", photoCount)
	}
}
