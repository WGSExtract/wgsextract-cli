//go:build windows

package library

import (
	"errors"
	"os"
	"path/filepath"
	"syscall"
	"testing"
)

func TestPersonPhotoSameTypeReplaceAndDeleteWindows(t *testing.T) {
	for _, damaged := range []bool{false, true} {
		name := "new uploads"
		if damaged {
			name = "shipped read-only photo"
		}
		t.Run(name, func(t *testing.T) {
			root, state := realTempDir(t), realTempDir(t)
			person := filepath.Join(root, "Alice")
			if err := os.Mkdir(person, 0o700); err != nil {
				t.Fatal(err)
			}
			if err := os.WriteFile(filepath.Join(person, GenomeConfigFileName), []byte("name = 'Alice'\n"), 0o600); err != nil {
				t.Fatal(err)
			}
			untouched := filepath.Join(person, "avatar.png")
			if err := os.WriteFile(untouched, testPNGBytes, 0o400); err != nil {
				t.Fatal(err)
			}
			svc := NewService(Options{AllowedRoots: []string{root}, RegistryPath: filepath.Join(state, "library.json")})
			snap, err := svc.Snapshot(t.Context(), SnapshotOptions{})
			if err != nil || len(snap.People) != 1 {
				t.Fatalf("snapshot: %+v (%v)", snap, err)
			}
			id := snap.People[0].ID
			path := filepath.Join(person, "person_photo.png")
			for i := 0; i < 2; i++ {
				if damaged && i == 1 {
					if err := os.Chmod(path, 0o400); err != nil {
						t.Fatal(err)
					}
				}
				photo, err := svc.UploadPersonPhoto(t.Context(), id, testPNGBytes)
				if err != nil || photo == nil || photo.Path != "person_photo.png" {
					t.Fatalf("upload %d: %+v (%v)", i, photo, err)
				}
			}
			if damaged {
				if err := os.Chmod(path, 0o400); err != nil {
					t.Fatal(err)
				}
			}
			removed, _, err := svc.DeletePersonPhoto(t.Context(), id)
			if err != nil || !removed {
				t.Fatalf("delete: %v (%v)", removed, err)
			}
			if _, err := os.Stat(path); !errors.Is(err, os.ErrNotExist) {
				t.Fatalf("photo remains: %v", err)
			}
			info, err := os.Stat(untouched)
			if err != nil || info.Mode().Perm()&0o200 != 0 {
				t.Fatalf("unrelated photo changed: %v (%v)", info, err)
			}
		})
	}
}

func TestPersonPhotoReadOnlyExclusionsWindows(t *testing.T) {
	for _, kind := range []string{"hardlink", "placeholder"} {
		for _, operation := range []string{"replace", "delete"} {
			t.Run(kind+"/"+operation, func(t *testing.T) {
				root, state := realTempDir(t), realTempDir(t)
				person := filepath.Join(root, "Alice")
				if err := os.Mkdir(person, 0o700); err != nil {
					t.Fatal(err)
				}
				if err := os.WriteFile(filepath.Join(person, GenomeConfigFileName), []byte("name = 'Alice'\n"), 0o600); err != nil {
					t.Fatal(err)
				}
				svc := NewService(Options{AllowedRoots: []string{root}, RegistryPath: filepath.Join(state, "library.json")})
				snap, err := svc.Snapshot(t.Context(), SnapshotOptions{})
				if err != nil || len(snap.People) != 1 {
					t.Fatalf("snapshot: %+v (%v)", snap, err)
				}
				path := filepath.Join(person, "person_photo.png")
				if err := os.WriteFile(path, testPNGBytes, 0o400); err != nil {
					t.Fatal(err)
				}
				p, _ := syscall.UTF16PtrFromString(path)
				if kind == "hardlink" {
					if err := os.Link(path, filepath.Join(t.TempDir(), "other-photo.png")); err != nil {
						t.Fatal(err)
					}
				} else {
					const fileAttributeOffline = 0x1000
					if err := syscall.SetFileAttributes(p, syscall.FILE_ATTRIBUTE_READONLY|fileAttributeOffline); err != nil {
						t.Fatal(err)
					}
				}
				before, err := syscall.GetFileAttributes(p)
				if err != nil {
					t.Fatal(err)
				}
				if operation == "replace" {
					_, err = svc.UploadPersonPhoto(t.Context(), snap.People[0].ID, testPNGBytes)
				} else {
					var removed bool
					removed, _, err = svc.DeletePersonPhoto(t.Context(), snap.People[0].ID)
					if removed {
						t.Fatal("excluded photo was removed")
					}
				}
				if err == nil {
					t.Fatal("photo edit accepted a read-only hardlink or placeholder")
				}
				after, err := syscall.GetFileAttributes(p)
				if err != nil || after != before {
					t.Fatalf("excluded photo attributes changed: %x -> %x (%v)", before, after, err)
				}
			})
		}
	}
}
