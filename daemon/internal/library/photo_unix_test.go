//go:build !windows

package library

import (
	"bytes"
	"context"
	"fmt"
	"os"
	"path/filepath"
	"syscall"
	"testing"
	"time"
)

func TestPersonPhotoSiblingTrailingSpaceIsolation(t *testing.T) {
	base, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	root := filepath.Join(base, "genomes")
	stateDir := filepath.Join(base, "state")
	aliceNoSpace := filepath.Join(root, "Alice")
	aliceWithSpace := filepath.Join(root, "Alice ")
	for _, d := range []string{stateDir, aliceNoSpace, aliceWithSpace} {
		if err := os.MkdirAll(d, 0o755); err != nil {
			t.Fatal(err)
		}
	}

	vcf := []byte("##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n")
	if err := os.WriteFile(filepath.Join(aliceNoSpace, "a.vcf"), vcf, 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(aliceWithSpace, "b.vcf"), vcf, 0o644); err != nil {
		t.Fatal(err)
	}

	// Make "Alice" unreadable to remote sessions via corrupt genome-config.toml and give it a private photo.
	if err := os.WriteFile(filepath.Join(aliceNoSpace, GenomeConfigFileName), []byte("invalid = [toml"), 0o644); err != nil {
		t.Fatal(err)
	}
	aliceSecretPhoto := append(append([]byte(nil), testPNGBytes...), []byte("ALICE-SECRET")...)
	if err := os.WriteFile(filepath.Join(aliceNoSpace, "person_photo.png"), aliceSecretPhoto, 0o600); err != nil {
		t.Fatal(err)
	}

	svc := NewService(Options{
		AllowedRoots: []string{root},
		RegistryPath: filepath.Join(stateDir, "library.json"),
	})

	idNoSpace := PathID(aliceNoSpace)
	idWithSpace := PathID(aliceWithSpace)
	if idNoSpace == idWithSpace {
		t.Fatalf("expected distinct PathIDs for %q and %q", aliceNoSpace, aliceWithSpace)
	}

	// Remote read for "Alice " MUST NOT fall through to "Alice"'s photo (must return 404).
	_, err = svc.OpenPersonPhoto(context.Background(), idWithSpace, SnapshotOptions{RedactRemote: true})
	if ae, ok := AsAPIError(err); !ok || ae.Status != 404 {
		t.Fatalf("remote OpenPersonPhoto(Alice ) expected 404, got %v", err)
	}

	// Remote read for "Alice" (unreadable catalog) MUST return 404.
	_, err = svc.OpenPersonPhoto(context.Background(), idNoSpace, SnapshotOptions{RedactRemote: true})
	if ae, ok := AsAPIError(err); !ok || ae.Status != 404 {
		t.Fatalf("remote OpenPersonPhoto(Alice) expected 404, got %v", err)
	}

	// Upload for "Alice " writes into "Alice /person_photo.jpg" and leaves "Alice/person_photo.png" intact.
	spacePhoto := append(append([]byte(nil), testJPEGBytes...), []byte("SPACE-OK")...)
	saved, err := svc.UploadPersonPhoto(context.Background(), idWithSpace, spacePhoto)
	if err != nil {
		t.Fatalf("UploadPersonPhoto(Alice ): %v", err)
	}
	if saved.Path != "person_photo.jpg" {
		t.Fatalf("unexpected saved path: %+v", saved)
	}
	gotSpace, err := os.ReadFile(filepath.Join(aliceWithSpace, "person_photo.jpg"))
	if err != nil || !bytes.Equal(gotSpace, spacePhoto) {
		t.Fatalf("Alice /person_photo.jpg mismatch: err=%v got=%x", err, gotSpace)
	}
	if _, err := os.Stat(filepath.Join(aliceNoSpace, "person_photo.jpg")); !os.IsNotExist(err) {
		t.Fatalf("upload for 'Alice ' leaked into 'Alice' directory: stat err=%v", err)
	}
	gotAlice, err := os.ReadFile(filepath.Join(aliceNoSpace, "person_photo.png"))
	if err != nil || !bytes.Equal(gotAlice, aliceSecretPhoto) {
		t.Fatalf("Alice/person_photo.png was unexpectedly modified: err=%v", err)
	}

	// Remote read for "Alice " now reads "Alice "'s photo, not "Alice"'s photo.
	opened, err := svc.OpenPersonPhoto(context.Background(), idWithSpace, SnapshotOptions{RedactRemote: true})
	if err != nil {
		t.Fatalf("remote OpenPersonPhoto(Alice ) after upload: %v", err)
	}
	_ = opened.Close()
	if opened.Detected.Folder != aliceWithSpace || opened.Detected.MediaType != "image/jpeg" {
		t.Fatalf("remote OpenPersonPhoto(Alice ) resolved wrong folder/type: %+v", opened.Detected)
	}

	// Delete for "Alice " deletes only "Alice /person_photo.jpg" and leaves "Alice/person_photo.png" untouched.
	removed, _, err := svc.DeletePersonPhoto(context.Background(), idWithSpace)
	if err != nil || !removed {
		t.Fatalf("DeletePersonPhoto(Alice ): removed=%v err=%v", removed, err)
	}
	if _, err := os.Stat(filepath.Join(aliceWithSpace, "person_photo.jpg")); !os.IsNotExist(err) {
		t.Fatalf("expected Alice /person_photo.jpg deleted, err=%v", err)
	}
	gotAliceAfter, err := os.ReadFile(filepath.Join(aliceNoSpace, "person_photo.png"))
	if err != nil || !bytes.Equal(gotAliceAfter, aliceSecretPhoto) {
		t.Fatalf("DeletePersonPhoto(Alice ) altered sibling Alice/person_photo.png: err=%v", err)
	}
}

func TestUploadPersonPhotoPreservesModeAndRespectsUmask(t *testing.T) {
	base, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	root := filepath.Join(base, "genomes")
	stateDir := filepath.Join(base, "state")
	aliceDir := filepath.Join(root, "Alice")
	for _, d := range []string{stateDir, aliceDir} {
		if err := os.MkdirAll(d, 0o755); err != nil {
			t.Fatal(err)
		}
	}
	if err := os.WriteFile(filepath.Join(aliceDir, "a.vcf"), []byte("##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"), 0o644); err != nil {
		t.Fatal(err)
	}

	svc := NewService(Options{
		AllowedRoots: []string{root},
		RegistryPath: filepath.Join(stateDir, "library.json"),
	})
	aliceID := PathID(aliceDir)

	prevMask := syscall.Umask(0o022)
	defer syscall.Umask(prevMask)

	// 1. Existing 0600 person_photo.png replaced under permissive umask 0022 stays 0600.
	pngPath := filepath.Join(aliceDir, "person_photo.png")
	if err := os.WriteFile(pngPath, testPNGBytes, 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.Chmod(pngPath, 0o600); err != nil {
		t.Fatal(err)
	}
	updatedPNG := append(append([]byte(nil), testPNGBytes...), []byte("REPLACED")...)
	if _, err := svc.UploadPersonPhoto(context.Background(), aliceID, updatedPNG); err != nil {
		t.Fatalf("UploadPersonPhoto replace 0600: %v", err)
	}
	info, err := os.Lstat(pngPath)
	if err != nil {
		t.Fatal(err)
	}
	if got := info.Mode().Perm(); got != 0o600 {
		t.Fatalf("expected replaced person_photo.png mode 0600, got %04o", got)
	}

	// 2. New person_photo.jpg created under restrictive umask 0077 gets 0600 (respects umask, not 0644).
	syscall.Umask(0o077)
	if _, err := svc.UploadPersonPhoto(context.Background(), aliceID, testJPEGBytes); err != nil {
		t.Fatalf("UploadPersonPhoto new under umask 0077: %v", err)
	}
	jpgInfo, err := os.Lstat(filepath.Join(aliceDir, "person_photo.jpg"))
	if err != nil {
		t.Fatal(err)
	}
	if got := jpgInfo.Mode().Perm(); got != 0o600 {
		t.Fatalf("expected new person_photo.jpg mode 0600 under umask 0077, got %04o", got)
	}
}

func TestUploadPersonPhotoCaseVariantCleanupAndShadowVerification(t *testing.T) {
	base, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	// Detect whether this filesystem is case-sensitive.
	probeLower := filepath.Join(base, "case_probe")
	probeUpper := filepath.Join(base, "CASE_PROBE")
	if err := os.WriteFile(probeLower, []byte("x"), 0o600); err != nil {
		t.Fatal(err)
	}
	if _, err := os.Lstat(probeUpper); err == nil {
		t.Skip("filesystem is case-insensitive")
	}

	root := filepath.Join(base, "genomes")
	stateDir := filepath.Join(base, "state")
	aliceDir := filepath.Join(root, "Alice")
	for _, d := range []string{stateDir, aliceDir} {
		if err := os.MkdirAll(d, 0o755); err != nil {
			t.Fatal(err)
		}
	}
	if err := os.WriteFile(filepath.Join(aliceDir, "a.vcf"), []byte("##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"), 0o644); err != nil {
		t.Fatal(err)
	}

	oldBytes := append(append([]byte(nil), testJPEGBytes...), []byte("OLD-UPPER")...)
	newBytes := append(append([]byte(nil), testJPEGBytes...), []byte("NEW-LOWER")...)
	upperPath := filepath.Join(aliceDir, "PERSON_PHOTO.JPG")
	if err := os.WriteFile(upperPath, oldBytes, 0o644); err != nil {
		t.Fatal(err)
	}
	// Give PERSON_PHOTO.JPG a future mtime so it would outrank person_photo.jpg if left behind.
	future := time.Now().Add(10 * time.Minute)
	_ = os.Chtimes(upperPath, future, future)

	svc := NewService(Options{
		AllowedRoots: []string{root},
		RegistryPath: filepath.Join(stateDir, "library.json"),
	})
	aliceID := PathID(aliceDir)

	if _, err := svc.UploadPersonPhoto(context.Background(), aliceID, newBytes); err != nil {
		t.Fatalf("UploadPersonPhoto over PERSON_PHOTO.JPG: %v", err)
	}
	if _, err := os.Lstat(upperPath); !os.IsNotExist(err) {
		t.Fatalf("expected uppercase PERSON_PHOTO.JPG to be unlinked, stat err=%v", err)
	}
	opened, err := svc.OpenPersonPhoto(context.Background(), aliceID, SnapshotOptions{})
	if err != nil {
		t.Fatalf("OpenPersonPhoto after case-variant upload: %v", err)
	}
	gotBytes, rerr := os.ReadFile(filepath.Join(aliceDir, opened.Detected.RelPath))
	_ = opened.Close()
	if rerr != nil || opened.Detected.RelPath != "person_photo.jpg" || !bytes.Equal(gotBytes, newBytes) {
		t.Fatalf("expected active photo to be new person_photo.jpg, got rel=%q err=%v", opened.Detected.RelPath, rerr)
	}

	// Verify incomplete cleanup fails closed when the saved photo cannot be confirmed active
	// (directory exceeds MaxEntries so bounded cleanup listing truncates).
	bobDir := filepath.Join(root, "Bob")
	if err := os.MkdirAll(bobDir, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(bobDir, GenomeConfigFileName), []byte("name = \"Bob\"\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(bobDir, "PERSON_PHOTO.JPG"), oldBytes, 0o644); err != nil {
		t.Fatal(err)
	}
	for i := 0; i < 12; i++ {
		if err := os.WriteFile(filepath.Join(bobDir, fmt.Sprintf("extra_%02d.txt", i)), []byte("x"), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	tightSvc := NewService(Options{
		AllowedRoots: []string{root},
		RegistryPath: filepath.Join(stateDir, "library.json"),
		MaxEntries:   8,
	})
	// Snapshot sees Bob via genome-config.toml even though Bob's listing hits MaxEntries.
	_, err = tightSvc.UploadPersonPhoto(context.Background(), PathID(bobDir), newBytes)
	if ae, ok := AsAPIError(err); !ok || ae.Status != 409 || ae.Code != "photo_saved_not_selected" {
		t.Fatalf("expected 409 photo_saved_not_selected when cleanup is incomplete and uploaded photo is not confirmed active, got %v", err)
	}
}
