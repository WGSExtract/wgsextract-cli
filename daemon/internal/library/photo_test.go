package library

import (
	"bytes"
	"context"
	"encoding/binary"
	"errors"
	"fmt"
	"image"
	"image/jpeg"
	"image/png"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/testruntime"
)

var (
	testPNGBytes  = []byte{0x89, 'P', 'N', 'G', '\r', '\n', 0x1a, '\n', 0, 0, 0, 13, 'I', 'H', 'D', 'R'}
	testJPEGBytes = []byte{0xff, 0xd8, 0xff, 0xe0, 0x00, 0x10, 'J', 'F', 'I', 'F', 0x00, 0x01}
	testWebPBytes = []byte{'R', 'I', 'F', 'F', 0x24, 0x00, 0x00, 0x00, 'W', 'E', 'B', 'P', 'V', 'P', '8', ' '}
	testGIFBytes  = []byte("GIF89a\x01\x00\x01\x00\x00\x00\x00;")
	testAVIFBytes = []byte{0, 0, 0, 20, 'f', 't', 'y', 'p', 'a', 'v', 'i', 'f', 0, 0, 0, 0, 'm', 'i', 'f', '1'}
	testHEICBytes = []byte{0, 0, 0, 20, 'f', 't', 'y', 'p', 'h', 'e', 'i', 'c', 0, 0, 0, 0, 'm', 'i', 'f', '1'}
)

func TestPhotoETagMatchesPythonOnDisk(t *testing.T) {
	python, err := testruntime.Python(t, "python3", "python")
	if err != nil {
		t.Skipf("Python unavailable: %v", err)
	}
	dir := realTempDir(t)
	path := filepath.Join(dir, "avatar.png")
	if err := os.WriteFile(path, testPNGBytes, 0o600); err != nil {
		t.Fatal(err)
	}
	got := DetectPersonPhoto(context.Background(), dir, "Alice", nil)
	if got == nil {
		t.Fatal("Go did not find the local test photo")
	}
	src, err := filepath.Abs(filepath.Join("..", "..", "..", "src"))
	if err != nil {
		t.Fatal(err)
	}
	cmd := exec.CommandContext(t.Context(), python, "-c", `
import os, sys
from wgsextract_cli.core._person_photo_common import photo_etag
info = os.stat(sys.argv[1])
print(info.st_ino.bit_length(), photo_etag(info))
`, path)
	cmd.Env = append(os.Environ(), "PYTHONPATH="+src)
	out, err := cmd.CombinedOutput()
	if err != nil {
		t.Fatalf("Python could not read photo metadata: %v\n%s", err, out)
	}
	fields := strings.Fields(string(out))
	if len(fields) != 2 || got.ETag != fields[1] {
		t.Fatalf("Go photo ETag %s disagrees with Python (file ID bits and ETag): %s", got.ETag, out)
	}
	t.Logf("Python file ID width: %s bits", fields[0])
}

func TestPhotoETagDistinguishesCompleteFileIDs(t *testing.T) {
	t.Parallel()
	first := confined.FileMeta{Dev: 17, Ino: 42, Ino128: "18446744073709551658", Size: 512, MtimeNs: 123}
	second := first
	second.Ino128 = "36893488147419103274"
	if PhotoETag(first) == PhotoETag(second) {
		t.Error("different photographs with the same legacy index share an ETag")
	}
	unavailable := first
	unavailable.Ino128 = ""
	unavailable.Ino128Unavailable = true
	if got := PhotoETag(unavailable); got != "" {
		t.Errorf("unavailable full ID must not publish a legacy ETag, got %q", got)
	}
}

func TestShouldRemoveSupersededPhoto(t *testing.T) {
	t.Parallel()
	full := confined.FileMeta{Dev: 17, Ino: 42, Ino128: "18446744073709551658"}
	colliding := full
	colliding.Ino128 = "36893488147419103274"
	alias := full
	alias.Ino = 99 // The complete ID, not the independent legacy index, identifies the file.
	unknown := full
	unknown.Ino128Unavailable = true
	legacy := confined.FileMeta{Dev: 17, Ino: 42}
	for _, tc := range []struct {
		name         string
		entry, saved confined.FileMeta
		remove       bool
		wantErr      error
	}{
		{"colliding legacy index", colliding, full, true, nil},
		{"same complete ID", alias, full, false, nil},
		{"same legacy ID", legacy, legacy, false, nil},
		{"distinct legacy ID", confined.FileMeta{Dev: 17, Ino: 43}, legacy, true, nil},
		{"different volume", confined.FileMeta{Dev: 18, Ino: 42, Ino128: full.Ino128}, full, true, nil},
		{"unavailable entry ID", unknown, full, false, confined.ErrUnknownIdentity},
		{"empty entry ID", confined.FileMeta{}, full, false, confined.ErrUnknownIdentity},
		{"unavailable saved ID", full, unknown, false, confined.ErrUnknownIdentity},
		{"empty saved ID", full, confined.FileMeta{}, false, confined.ErrUnknownIdentity},
	} {
		t.Run(tc.name, func(t *testing.T) {
			remove, err := shouldRemoveSupersededPhoto(tc.entry, tc.saved)
			if remove != tc.remove || !errors.Is(err, tc.wantErr) {
				t.Fatalf("shouldRemoveSupersededPhoto = (%v, %v), want (%v, %v)", remove, err, tc.remove, tc.wantErr)
			}
		})
	}
}

func TestUploadPersonPhotoCleanup(t *testing.T) {
	t.Parallel()
	saved := confined.FileMeta{Dev: 17, Ino: 42, Ino128: "18446744073709551658", IsRegular: true}
	collision := saved
	collision.Ino128 = "36893488147419103274"
	alias := saved
	alias.Ino = 99
	unknown := collision
	unknown.Ino = 100
	unknown.Ino128Unavailable = true
	for _, tc := range []struct {
		name       string
		meta       confined.FileMeta
		wantUnlink bool
		wantErr    error
	}{
		{"colliding legacy index", collision, true, nil},
		{"alias", alias, false, nil},
		{"unknown ID", unknown, false, confined.ErrUnknownIdentity},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var unlinked []string
			err := cleanupSupersededPhotos([]string{"person_photo.png", "avatar.jpg", "person_photo.jpg"}, "person_photo.png", saved,
				func(name string) (confined.FileMeta, error) {
					if name != "person_photo.jpg" {
						t.Fatalf("unexpected stat: %s", name)
					}
					return tc.meta, nil
				},
				func(name string) error { unlinked = append(unlinked, name); return nil })
			if !errors.Is(err, tc.wantErr) {
				t.Errorf("cleanup error = %v, want %v", err, tc.wantErr)
			}
			wantCount := 0
			if tc.wantUnlink {
				wantCount = 1
			}
			if len(unlinked) != wantCount || (len(unlinked) == 1 && unlinked[0] != "person_photo.jpg") {
				t.Fatalf("unlinked = %v, want person_photo.jpg unlinked = %v", unlinked, tc.wantUnlink)
			}
		})
	}
}

func TestUploadPersonPhotoCleanupPrefersIOError(t *testing.T) {
	t.Parallel()
	for _, operation := range []string{"stat", "unlink"} {
		for _, unknownFirst := range []bool{true, false} {
			t.Run(fmt.Sprintf("%s/unknownFirst=%v", operation, unknownFirst), func(t *testing.T) {
				names := []string{"person_photo.jpg", "person_photo.gif"}
				if !unknownFirst {
					names[0], names[1] = names[1], names[0]
				}
				err := cleanupSupersededPhotos(names, "person_photo.png", confined.FileMeta{Dev: 17, Ino: 42},
					func(name string) (confined.FileMeta, error) {
						if name == "person_photo.jpg" {
							return confined.FileMeta{IsRegular: true}, nil
						}
						if operation == "stat" {
							return confined.FileMeta{}, os.ErrPermission
						}
						return confined.FileMeta{Dev: 17, Ino: 43, IsRegular: true}, nil
					},
					func(name string) error {
						if name != "person_photo.gif" {
							t.Fatalf("unlinked unknown identity: %s", name)
						}
						return os.ErrPermission
					})
				if !errors.Is(err, os.ErrPermission) {
					t.Fatalf("cleanup error = %v, want permission error", err)
				}
			})
		}
	}
}

func TestPhotoCleanupUnknownIdentityReportsSavedUpload(t *testing.T) {
	t.Parallel()
	err := mapPhotoCleanupError(confined.ErrUnknownIdentity)
	apiErr, ok := err.(*APIError)
	if !ok || apiErr.Code != "photo_saved_not_selected" || apiErr.Status != http.StatusConflict ||
		!strings.Contains(apiErr.Message, "uploaded photo was saved") || !strings.Contains(apiErr.Message, "remove the older person_photo file") {
		t.Fatalf("cleanup error must explain the saved upload and leftover file: %#v", err)
	}
}

func TestUploadPersonPhotoMissingSavedIDInvalidatesCaches(t *testing.T) {
	root := realTempDir(t)
	stateDir := realTempDir(t)
	personDir := filepath.Join(root, "Alice")
	if err := os.MkdirAll(personDir, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(personDir, GenomeConfigFileName), []byte("name = \"Alice\"\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	svc := NewService(Options{AllowedRoots: []string{root}, RegistryPath: filepath.Join(stateDir, "library.json")})
	snap, err := svc.Snapshot(t.Context(), SnapshotOptions{})
	if err != nil || len(snap.People) != 1 {
		t.Fatalf("seed snapshot: %v, %v", snap, err)
	}
	personID := snap.People[0].ID
	svc.cache.mu.Lock()
	hadSnapshot := svc.cache.lastSnapshot != nil
	svc.cache.mu.Unlock()
	if !hadSnapshot {
		t.Fatal("expected a cached snapshot before upload")
	}
	etag := strings.Repeat("a", 32)
	WriteCachedPhotoThumbnail(stateDir, personID, etag, 64, GeneratePhotoThumbnail(makeTestJPEG(t, 64, 64, 1), 64))
	if ReadCachedPhotoThumbnail(stateDir, personID, etag, 64) == nil {
		t.Fatal("expected a cached thumbnail before upload")
	}
	statCalls := 0
	avatar, err := svc.uploadPersonPhoto(t.Context(), personID, testPNGBytes, func(dir *os.File, name string) (confined.FileMeta, error) {
		statCalls++
		meta, err := confined.StatChildNoFollow(dir, name)
		meta.Ino128Unavailable = true
		return meta, err
	})
	if apiErr, ok := AsAPIError(err); !ok || apiErr.Code != "photo_saved_not_selected" || apiErr.Status != http.StatusConflict {
		t.Fatalf("missing saved ID must report 409 photo_saved_not_selected, got %v", err)
	}
	if avatar != nil || statCalls != 1 {
		t.Fatalf("expected no avatar and one saved stat, got %v, %d", avatar, statCalls)
	}
	if data, err := os.ReadFile(filepath.Join(personDir, "person_photo.png")); err != nil || !bytes.Equal(data, testPNGBytes) {
		t.Fatalf("upload was not saved: %v", err)
	}
	svc.cache.mu.Lock()
	hasSnapshot := svc.cache.lastSnapshot != nil
	svc.cache.mu.Unlock()
	if hasSnapshot {
		t.Error("saved upload left the old Library snapshot cached")
	}
	if ReadCachedPhotoThumbnail(stateDir, personID, etag, 64) != nil {
		t.Error("saved upload left the old thumbnail cached")
	}
}

func TestPhotoCleanupErrorsReportSavedUpload(t *testing.T) {
	t.Parallel()
	for _, tc := range []struct {
		cause   error
		message string
	}{
		{os.ErrPermission, "Permission was denied while cleaning up older photos."},
		{confined.ErrSymlink, "A symbolic link or reparse point prevented photo cleanup."},
		{confined.ErrOutsideRoot, "Photo cleanup was refused outside the allowed folder."},
		{errPhotoDirTruncated, "The person's folder has too many entries to confirm the selected photo."},
		{errors.New("older photo stat failed"), "An I/O error prevented photo cleanup."},
	} {
		t.Run(tc.cause.Error(), func(t *testing.T) {
			err := mapPhotoCleanupError(tc.cause)
			apiErr, ok := AsAPIError(err)
			if !ok || apiErr.Status != http.StatusConflict || apiErr.Code != "photo_saved_not_selected" {
				t.Fatalf("cleanup after save must report 409 photo_saved_not_selected, got %#v", err)
			}
			if want := "The uploaded photo was saved, but could not be selected. " + tc.message; apiErr.Message != want {
				t.Fatalf("cleanup message = %q, want %q", apiErr.Message, want)
			}
		})
	}
}

func TestPhotoCleanupPathErrorDoesNotExposePath(t *testing.T) {
	t.Parallel()
	path := filepath.Join(t.TempDir(), "private-person", "person_photo.jpg")
	if !filepath.IsAbs(path) {
		t.Fatalf("expected an absolute test path, got %q", path)
	}
	for _, cause := range []error{os.ErrPermission, confined.ErrSymlink, confined.ErrOutsideRoot, errPhotoDirTruncated, confined.ErrUnknownIdentity, errors.New("device unavailable")} {
		t.Run(cause.Error(), func(t *testing.T) {
			pathErr := &os.PathError{Op: "remove", Path: path, Err: cause}
			apiErr, ok := AsAPIError(mapPhotoCleanupError(pathErr))
			if !ok || apiErr.Status != http.StatusConflict || apiErr.Code != "photo_saved_not_selected" {
				t.Fatalf("expected saved upload error, got %#v", apiErr)
			}
			if strings.Contains(apiErr.Message, "private-person") || apiErr.Path != "" {
				t.Fatalf("cleanup API error exposes the absolute photo path: %#v", apiErr)
			}
			if want := mapPhotoCleanupError(cause).Error(); apiErr.Message != want {
				t.Fatalf("wrapped cleanup message = %q, want cause-only message %q", apiErr.Message, want)
			}
		})
	}
}

func TestPersonPhotoReportsMissingFileIdentity(t *testing.T) {
	t.Parallel()
	for _, err := range []error{
		mapPhotoOpenError(confined.ErrUnknownIdentity),
		mapPhotoWriteError(confined.ErrUnknownIdentity, "Could not save person photo."),
	} {
		result, ok := err.(*APIError)
		if !ok || result.Status != http.StatusConflict || result.Code != "file_identity_unavailable" ||
			!strings.Contains(result.Message, "file ID") {
			t.Errorf("missing file ID reported as %#v", err)
		}
	}
}

func TestSniffImageTypeAndRejectsSVG(t *testing.T) {
	t.Parallel()
	cases := []struct {
		name string
		data []byte
		want string
	}{
		{"png", testPNGBytes, "image/png"},
		{"jpeg", testJPEGBytes, "image/jpeg"},
		{"webp", testWebPBytes, "image/webp"},
		{"gif", testGIFBytes, "image/gif"},
		{"avif", testAVIFBytes, "image/avif"},
		{"heic", testHEICBytes, "image/heic"},
		{"svg", []byte(`<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>`), ""},
		{"html", []byte("<!DOCTYPE html><html></html>"), ""},
		{"short", []byte{0xff, 0xd8}, ""},
	}
	for _, tc := range cases {
		if got := SniffImageType(tc.data); got != tc.want {
			t.Errorf("%s: SniffImageType = %q, want %q", tc.name, got, tc.want)
		}
	}
}

func TestDetectUploadAndDeletePersonPhotoPrecedence(t *testing.T) {
	root := realTempDir(t)
	aliceDir := filepath.Join(root, "Alice_Smith")
	if err := os.MkdirAll(aliceDir, 0o755); err != nil {
		t.Fatal(err)
	}
	// Seed a genomic file so Alice is discovered as a person.
	if err := os.WriteFile(filepath.Join(aliceDir, "alice.vcf"), []byte("##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	// Generic stem avatar.png detected first.
	if err := os.WriteFile(filepath.Join(aliceDir, "avatar.png"), testPNGBytes, 0o644); err != nil {
		t.Fatal(err)
	}
	// Person-named alice_smith.webp outranks avatar.png.
	if err := os.WriteFile(filepath.Join(aliceDir, "alice_smith.webp"), testWebPBytes, 0o644); err != nil {
		t.Fatal(err)
	}

	svc := NewService(Options{AllowedRoots: []string{root}})
	snap, err := svc.Snapshot(context.Background(), SnapshotOptions{IncludeUnlisted: true})
	if err != nil {
		t.Fatalf("Snapshot: %v", err)
	}
	if len(snap.People) != 1 {
		t.Fatalf("expected 1 person, got %d", len(snap.People))
	}
	alice := snap.People[0]
	if alice.Avatar == nil || alice.Avatar.Path != "alice_smith.webp" || alice.Avatar.MediaType != "image/webp" || alice.Avatar.Removable {
		t.Fatalf("expected alice_smith.webp non-removable avatar, got %+v", alice.Avatar)
	}

	// Upload JPEG -> writes person_photo.jpg and outranks alice_smith.webp.
	saved, err := svc.UploadPersonPhoto(context.Background(), alice.ID, testJPEGBytes)
	if err != nil {
		t.Fatalf("UploadPersonPhoto JPEG: %v", err)
	}
	if saved.Path != "person_photo.jpg" || saved.MediaType != "image/jpeg" || !saved.Removable || saved.ETag == "" {
		t.Fatalf("unexpected uploaded avatar: %+v", saved)
	}

	// Upload PNG -> writes person_photo.png and cleans up superseded person_photo.jpg.
	savedPNG, err := svc.UploadPersonPhoto(context.Background(), alice.ID, testPNGBytes)
	if err != nil {
		t.Fatalf("UploadPersonPhoto PNG: %v", err)
	}
	if savedPNG.Path != "person_photo.png" || savedPNG.MediaType != "image/png" {
		t.Fatalf("unexpected PNG avatar: %+v", savedPNG)
	}
	if _, err := os.Stat(filepath.Join(aliceDir, "person_photo.jpg")); !os.IsNotExist(err) {
		t.Fatalf("expected older person_photo.jpg to be cleaned up, stat err=%v", err)
	}

	// OpenPersonPhoto returns exact bytes and metadata.
	opened, err := svc.OpenPersonPhoto(context.Background(), alice.ID, SnapshotOptions{})
	if err != nil {
		t.Fatalf("OpenPersonPhoto: %v", err)
	}
	gotBytes, rerr := os.ReadFile(filepath.Join(aliceDir, opened.Detected.RelPath))
	_ = opened.Close()
	if rerr != nil || !bytes.Equal(gotBytes, testPNGBytes) {
		t.Fatalf("opened photo bytes mismatch: err=%v len=%d", rerr, len(gotBytes))
	}

	// Reject SVG upload with 415 unsupported_media_type.
	_, err = svc.UploadPersonPhoto(context.Background(), alice.ID, []byte(`<svg xmlns="http://www.w3.org/2000/svg"/>`))
	if ae, ok := AsAPIError(err); !ok || ae.Status != 415 || ae.Code != "unsupported_media_type" {
		t.Fatalf("expected 415 unsupported_media_type for SVG, got %v", err)
	}

	// Delete removes person_photo.png and falls back to alice_smith.webp.
	removed, nextAv, err := svc.DeletePersonPhoto(context.Background(), alice.ID)
	if err != nil {
		t.Fatalf("DeletePersonPhoto: %v", err)
	}
	if !removed || nextAv == nil || nextAv.Path != "alice_smith.webp" || nextAv.Removable {
		t.Fatalf("expected fallback to alice_smith.webp after delete, removed=%v next=%+v", removed, nextAv)
	}

	// Online-only photo is skipped without opening/recalling.
	onlineSvc := NewService(Options{
		AllowedRoots: []string{root},
		IsOnlineOnlyPath: func(_ context.Context, p string) (bool, error) {
			return filepath.Base(p) == "alice_smith.webp", nil
		},
	})
	openedFallback, err := onlineSvc.OpenPersonPhoto(context.Background(), alice.ID, SnapshotOptions{})
	if err != nil {
		t.Fatalf("OpenPersonPhoto with online-only top candidate: %v", err)
	}
	_ = openedFallback.Close()
	if openedFallback.Detected.RelPath != "avatar.png" {
		t.Fatalf("expected online-only alice_smith.webp to be skipped in favor of avatar.png, got %q", openedFallback.Detected.RelPath)
	}

	// On Unix, symlinked person_photo.jpg target must be refused on upload.
	if runtime.GOOS != "windows" {
		outside := filepath.Join(realTempDir(t), "secret.jpg")
		_ = os.WriteFile(outside, testJPEGBytes, 0o644)
		if err := os.Symlink(outside, filepath.Join(aliceDir, "person_photo.jpg")); err != nil {
			t.Fatal(err)
		}
		_, err = svc.UploadPersonPhoto(context.Background(), alice.ID, testJPEGBytes)
		if ae, ok := AsAPIError(err); !ok || ae.Status != 403 || ae.Code != "path_not_allowed" {
			t.Fatalf("expected 403 path_not_allowed when person_photo.jpg is a symlink, got %v", err)
		}
	}
}

func TestPhotoMutationsEnforceStateDirIsolation(t *testing.T) {
	base := realTempDir(t)
	genomes := filepath.Join(base, "genomes")
	browseRoot := filepath.Join(base, "browse_root")
	aliceDir := filepath.Join(genomes, "Alice")
	if err := os.MkdirAll(aliceDir, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(aliceDir, "a.vcf"), []byte("##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	origPhoto := append(append([]byte(nil), testPNGBytes...), []byte("ORIGINAL-UNMODIFIED")...)
	photoPath := filepath.Join(aliceDir, "person_photo.png")
	if err := os.WriteFile(photoPath, origPhoto, 0o600); err != nil {
		t.Fatal(err)
	}
	aliceID := PathID(aliceDir)

	cases := []struct {
		name     string
		stateDir string
		browse   []string
	}{
		{
			name:     "state_dir_in_allowed_roots",
			stateDir: filepath.Join(genomes, "state"),
			browse:   nil,
		},
		{
			name:     "state_dir_in_browse_roots",
			stateDir: filepath.Join(browseRoot, "state"),
			browse:   []string{browseRoot},
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if err := os.MkdirAll(tc.stateDir, 0o700); err != nil {
				t.Fatal(err)
			}
			svc := NewService(Options{
				AllowedRoots: []string{genomes},
				BrowseRoots:  tc.browse,
				RegistryPath: filepath.Join(tc.stateDir, "library.json"),
			})

			if _, err := svc.UploadPersonPhoto(context.Background(), aliceID, testJPEGBytes); err == nil {
				t.Fatal("expected UploadPersonPhoto to fail with 403 library_read_only")
			} else if ae, ok := AsAPIError(err); !ok || ae.Status != 403 || ae.Code != "library_read_only" {
				t.Fatalf("UploadPersonPhoto expected 403 library_read_only, got %v", err)
			}

			if _, _, err := svc.DeletePersonPhoto(context.Background(), aliceID); err == nil {
				t.Fatal("expected DeletePersonPhoto to fail with 403 library_read_only")
			} else if ae, ok := AsAPIError(err); !ok || ae.Status != 403 || ae.Code != "library_read_only" {
				t.Fatalf("DeletePersonPhoto expected 403 library_read_only, got %v", err)
			}

			got, err := os.ReadFile(photoPath)
			if err != nil || !bytes.Equal(got, origPhoto) {
				t.Fatalf("rejected photo mutation modified existing bytes: err=%v len=%d", err, len(got))
			}
			if _, err := os.Stat(filepath.Join(aliceDir, "person_photo.jpg")); !os.IsNotExist(err) {
				t.Fatalf("rejected upload created person_photo.jpg: err=%v", err)
			}
		})
	}
}

func TestAvatarDetectionRespectsScanEntryBudget(t *testing.T) {
	root := realTempDir(t)
	aliceDir := filepath.Join(root, "Alice")
	if err := os.MkdirAll(aliceDir, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(aliceDir, GenomeConfigFileName), []byte("name = \"Alice\"\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(aliceDir, "avatar.png"), testPNGBytes, 0o644); err != nil {
		t.Fatal(err)
	}
	for i := 0; i < 25; i++ {
		if err := os.WriteFile(filepath.Join(aliceDir, fmt.Sprintf("pad_%03d.txt", i)), []byte("x"), 0o644); err != nil {
			t.Fatal(err)
		}
	}

	// Tight budget: scan truncates and MUST fail closed (no avatar) without unbounded ReadDir(-1).
	tightSvc := NewService(Options{
		AllowedRoots: []string{root},
		MaxEntries:   10,
	})
	snap, err := tightSvc.Snapshot(context.Background(), SnapshotOptions{IncludeUnlisted: true})
	if err != nil {
		t.Fatalf("Snapshot: %v", err)
	}
	if !snap.Truncated {
		t.Fatal("expected truncated snapshot under MaxEntries=10")
	}
	if len(snap.People) != 1 {
		t.Fatalf("expected 1 person from catalog, got %d", len(snap.People))
	}
	if snap.People[0].Avatar != nil {
		t.Fatalf("expected nil avatar when person directory scan hit MaxEntries, got %+v", snap.People[0].Avatar)
	}
	if got := DetectPersonPhotoWithLimit(context.Background(), aliceDir, "Alice", 10, nil); got != nil {
		t.Fatalf("DetectPersonPhotoWithLimit(10) must fail closed on truncation, got %+v", got)
	}

	// Sufficient budget detects avatar.png cleanly.
	wideSvc := NewService(Options{
		AllowedRoots: []string{root},
		MaxEntries:   100,
	})
	wideSnap, err := wideSvc.Snapshot(context.Background(), SnapshotOptions{IncludeUnlisted: true})
	if err != nil {
		t.Fatalf("wide Snapshot: %v", err)
	}
	if wideSnap.Truncated || len(wideSnap.People) != 1 || wideSnap.People[0].Avatar == nil || wideSnap.People[0].Avatar.Path != "avatar.png" {
		t.Fatalf("expected avatar.png under sufficient budget, got truncated=%v people=%+v", wideSnap.Truncated, wideSnap.People)
	}
}

func makeTestJPEG(t *testing.T, w, h int, orient int) []byte {
	t.Helper()
	img := image.NewRGBA(image.Rect(0, 0, w, h))
	wDen := max(1, w-1)
	hDen := max(1, h-1)
	whDen := max(1, w+h-2)
	for y := 0; y < h; y++ {
		row := img.Pix[y*img.Stride : y*img.Stride+w*4]
		g := uint8((y * 255) / hDen)
		for x := 0; x < w; x++ {
			off := x * 4
			row[off] = uint8((x * 255) / wDen)
			row[off+1] = g
			row[off+2] = uint8(((x + y) * 127) / whDen)
			row[off+3] = 255
		}
	}
	var buf bytes.Buffer
	if err := jpeg.Encode(&buf, img, &jpeg.Options{Quality: 95}); err != nil {
		t.Fatal(err)
	}
	raw := buf.Bytes()
	if orient <= 1 {
		return raw
	}
	// Splice a minimal EXIF APP1 segment with Orientation tag (0x0112) right after SOI.
	var tiff bytes.Buffer
	tiff.WriteString("Exif\x00\x00")
	tiff.WriteString("MM")
	_ = binary.Write(&tiff, binary.BigEndian, uint16(42))
	_ = binary.Write(&tiff, binary.BigEndian, uint32(8))
	_ = binary.Write(&tiff, binary.BigEndian, uint16(1))
	_ = binary.Write(&tiff, binary.BigEndian, uint16(0x0112))
	_ = binary.Write(&tiff, binary.BigEndian, uint16(3))
	_ = binary.Write(&tiff, binary.BigEndian, uint32(1))
	_ = binary.Write(&tiff, binary.BigEndian, uint16(orient))
	_ = binary.Write(&tiff, binary.BigEndian, uint16(0))
	_ = binary.Write(&tiff, binary.BigEndian, uint32(0))

	var out bytes.Buffer
	out.Write(raw[:2]) // SOI
	out.Write([]byte{0xff, 0xe1})
	_ = binary.Write(&out, binary.BigEndian, uint16(tiff.Len()+2))
	out.Write(tiff.Bytes())
	out.Write(raw[2:])
	return out.Bytes()
}

func makeTestAlphaPNG(t *testing.T, w, h int) []byte {
	t.Helper()
	img := image.NewNRGBA(image.Rect(0, 0, w, h))
	halfW := w / 2
	for y := 0; y < h; y++ {
		row := img.Pix[y*img.Stride : y*img.Stride+w*4]
		for x := 0; x < w; x++ {
			alpha := uint8(255)
			if x < halfW {
				alpha = 128
			}
			off := x * 4
			row[off] = 40
			row[off+1] = 160
			row[off+2] = 220
			row[off+3] = alpha
		}
	}
	var buf bytes.Buffer
	if err := png.Encode(&buf, img); err != nil {
		t.Fatal(err)
	}
	return buf.Bytes()
}

func TestGenerateAndCachePhotoThumbnails(t *testing.T) {
	t.Parallel()
	// 1. Opaque 600x400 JPEG -> 64x43 JPEG thumbnail.
	bigJPEG := makeTestJPEG(t, 600, 400, 1)
	thumb64 := GeneratePhotoThumbnail(bigJPEG, 64)
	if thumb64 == nil || thumb64.MediaType != "image/jpeg" {
		t.Fatalf("expected JPEG thumbnail, got %+v", thumb64)
	}
	cfg, err := jpeg.DecodeConfig(bytes.NewReader(thumb64.Data))
	if err != nil {
		t.Fatalf("DecodeConfig thumbnail: %v", err)
	}
	if cfg.Width != 64 || cfg.Height != 43 {
		t.Fatalf("expected 64x43 JPEG thumbnail, got %dx%d", cfg.Width, cfg.Height)
	}

	// 2. EXIF Orientation 6 (90° CW) on 400x200 landscape JPEG -> 32x64 portrait thumbnail.
	rotJPEG := makeTestJPEG(t, 400, 200, 6)
	rotThumb := GeneratePhotoThumbnail(rotJPEG, 64)
	if rotThumb == nil || rotThumb.MediaType != "image/jpeg" {
		t.Fatalf("expected rotated JPEG thumbnail, got %+v", rotThumb)
	}
	rcfg, err := jpeg.DecodeConfig(bytes.NewReader(rotThumb.Data))
	if err != nil {
		t.Fatalf("DecodeConfig rotated thumbnail: %v", err)
	}
	if rcfg.Width != 32 || rcfg.Height != 64 {
		t.Fatalf("expected 32x64 EXIF-transposed thumbnail, got %dx%d", rcfg.Width, rcfg.Height)
	}

	// 3. Transparent 400x200 PNG -> 64x32 PNG thumbnail preserving alpha.
	alphaPNG := makeTestAlphaPNG(t, 400, 200)
	pngThumb := GeneratePhotoThumbnail(alphaPNG, 64)
	if pngThumb == nil || pngThumb.MediaType != "image/png" {
		t.Fatalf("expected PNG thumbnail for alpha source, got %+v", pngThumb)
	}
	pcfg, err := png.DecodeConfig(bytes.NewReader(pngThumb.Data))
	if err != nil {
		t.Fatalf("DecodeConfig PNG thumbnail: %v", err)
	}
	if pcfg.Width != 64 || pcfg.Height != 32 {
		t.Fatalf("expected 64x32 PNG thumbnail, got %dx%d", pcfg.Width, pcfg.Height)
	}

	// 4. Decompression bomb header (10000 x 10000 = 100 MP > 40 MP) rejected without OOM.
	var bombPNG bytes.Buffer
	bombPNG.Write([]byte{0x89, 'P', 'N', 'G', '\r', '\n', 0x1a, '\n'})
	_ = binary.Write(&bombPNG, binary.BigEndian, uint32(13))
	bombPNG.WriteString("IHDR")
	_ = binary.Write(&bombPNG, binary.BigEndian, uint32(10000))
	_ = binary.Write(&bombPNG, binary.BigEndian, uint32(10000))
	bombPNG.Write([]byte{8, 2, 0, 0, 0, 0, 0, 0, 0})
	if bomb := GeneratePhotoThumbnail(bombPNG.Bytes(), 64); bomb != nil {
		t.Fatalf("expected nil thumbnail for >40MP PNG header, got %+v", bomb)
	}

	// 5. Confined disk cache write, read, stale-etag prune, and invalidation.
	stateDir := realTempDir(t)
	pid := "0123456789abcdef0123456789abcdef"
	oldETag := "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
	newETag := "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
	WriteCachedPhotoThumbnail(stateDir, pid, oldETag, 64, thumb64)
	gotOld := ReadCachedPhotoThumbnail(stateDir, pid, oldETag, 64)
	if gotOld == nil || !bytes.Equal(gotOld.Data, thumb64.Data) {
		t.Fatalf("expected cached thumbnail hit for oldETag, got %+v", gotOld)
	}
	WriteCachedPhotoThumbnail(stateDir, pid, newETag, 64, thumb64)
	if stale := ReadCachedPhotoThumbnail(stateDir, pid, oldETag, 64); stale != nil {
		t.Fatalf("expected stale oldETag thumbnail to be pruned, got %+v", stale)
	}
	if fresh := ReadCachedPhotoThumbnail(stateDir, pid, newETag, 64); fresh == nil {
		t.Fatal("expected fresh newETag thumbnail to remain cached")
	}
	InvalidatePersonPhotoThumbnails(stateDir, pid)
	if after := ReadCachedPhotoThumbnail(stateDir, pid, newETag, 64); after != nil {
		t.Fatalf("expected cache miss after invalidation, got %+v", after)
	}
}
