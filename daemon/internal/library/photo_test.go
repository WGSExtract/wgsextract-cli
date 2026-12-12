package library

import (
	"bytes"
	"context"
	"os"
	"path/filepath"
	"runtime"
	"testing"
)

var (
	testPNGBytes  = []byte{0x89, 'P', 'N', 'G', '\r', '\n', 0x1a, '\n', 0, 0, 0, 13, 'I', 'H', 'D', 'R'}
	testJPEGBytes = []byte{0xff, 0xd8, 0xff, 0xe0, 0x00, 0x10, 'J', 'F', 'I', 'F', 0x00, 0x01}
	testWebPBytes = []byte{'R', 'I', 'F', 'F', 0x24, 0x00, 0x00, 0x00, 'W', 'E', 'B', 'P', 'V', 'P', '8', ' '}
	testGIFBytes  = []byte("GIF89a\x01\x00\x01\x00\x00\x00\x00;")
	testAVIFBytes = []byte{0, 0, 0, 20, 'f', 't', 'y', 'p', 'a', 'v', 'i', 'f', 0, 0, 0, 0, 'm', 'i', 'f', '1'}
	testHEICBytes = []byte{0, 0, 0, 20, 'f', 't', 'y', 'p', 'h', 'e', 'i', 'c', 0, 0, 0, 0, 'm', 'i', 'f', '1'}
)

func TestSniffImageTypeAndRejectsSVG(t *testing.T) {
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
	root := t.TempDir()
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
		outside := filepath.Join(t.TempDir(), "secret.jpg")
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
