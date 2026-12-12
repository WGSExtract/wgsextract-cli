package confined

import (
	"errors"
	"os"
	"path/filepath"
	"strings"
)

var (
	// ErrNotRegular indicates a file is not a regular file (e.g., directory, FIFO, socket, device, symlink).
	ErrNotRegular = errors.New("path is not a regular file")
	// ErrFileBusy indicates a file cannot be opened safely because another writer holds an incompatible share lock.
	ErrFileBusy = errors.New("file is busy")
	// ErrSymlink indicates a symlink or reparse point was encountered where traversal is forbidden.
	ErrSymlink = errors.New("symlink or reparse point refused")
	// ErrOnlineOnly indicates a cloud placeholder is not locally available and must not be recalled.
	ErrOnlineOnly = errors.New("file is online-only")
)

// FileMeta captures kernel metadata from an open file handle or no-follow metadata lookup.
type FileMeta struct {
	Dev          uint64
	Ino          uint64
	Nlink        uint64
	Size         int64
	MtimeNs      int64
	CtimeNs      int64
	IsRegular    bool
	IsDir        bool
	IsSymlink    bool
	IsOnlineOnly bool
}

func validateSingleName(name string) error {
	if name == "" || name == "." || name == ".." ||
		strings.ContainsAny(name, "/\\\x00") {
		return ErrOutsideRoot
	}
	return nil
}

// OpenDirNoFollow opens absDir by walking every path component from the filesystem/volume
// root without following symlinks or reparse points. Replacing any component (including absDir
// itself) with a symlink/junction fails immediately.
func OpenDirNoFollow(absDir string) (*os.File, error) {
	return openDirNoFollow(absDir)
}

// OpenChildDirNoFollow opens a single immediate subdirectory name relative to parent
// without following symlinks or reparse points.
func OpenChildDirNoFollow(parent *os.File, name string) (*os.File, error) {
	if parent == nil {
		return nil, ErrOutsideRoot
	}
	if err := validateSingleName(name); err != nil {
		return nil, err
	}
	return openChildDirNoFollow(parent, name)
}

// OpenChildFileNoFollow opens a single immediate child file name relative to parent
// without following symlinks/reparse points and without blocking on POSIX FIFOs.
// When strictShare is true on Windows, FILE_SHARE_WRITE and FILE_SHARE_DELETE are omitted
// so active writers fail with ErrFileBusy instead of deferring timestamps.
func OpenChildFileNoFollow(parent *os.File, name string, strictShare bool) (*os.File, error) {
	if parent == nil {
		return nil, ErrOutsideRoot
	}
	if err := validateSingleName(name); err != nil {
		return nil, err
	}
	return openChildFileNoFollow(parent, name, strictShare)
}

// StatChildNoFollow inspects metadata for a single immediate child relative to parent
// without following symlinks/reparse points, without opening file data, and without blocking on FIFOs.
func StatChildNoFollow(parent *os.File, name string) (FileMeta, error) {
	if parent == nil {
		return FileMeta{}, ErrOutsideRoot
	}
	if err := validateSingleName(name); err != nil {
		return FileMeta{}, err
	}
	return statChildNoFollow(parent, name)
}

// FileHandleMeta returns kernel identity and metadata from an already-open *os.File handle.
func FileHandleMeta(f *os.File) (FileMeta, error) {
	if f == nil {
		return FileMeta{}, ErrNotRegular
	}
	return fileHandleMeta(f)
}

// walkRelParent opens the parent directory of relSlash relative to rootDir without following
// any symlinks or reparse points, returning the parent directory handle and final base name.
// Caller must close the returned *os.File when it differs from rootDir.
func walkRelParent(rootDir *os.File, relSlash string) (parent *os.File, ownsParent bool, base string, err error) {
	cleaned, err := cleanRelPath(relSlash)
	if err != nil {
		return nil, false, "", err
	}
	parts := strings.Split(cleaned, "/")
	cur := rootDir
	owns := false
	for _, seg := range parts[:len(parts)-1] {
		next, oerr := OpenChildDirNoFollow(cur, seg)
		if owns {
			_ = cur.Close()
		}
		if oerr != nil {
			return nil, false, "", oerr
		}
		cur = next
		owns = true
	}
	return cur, owns, parts[len(parts)-1], nil
}

// OpenRegularInDirNoFollow opens relSlash relative to absRoot without following ANY symlinks
// or reparse points anywhere along absRoot or relSlash, without blocking on FIFOs, and
// verifying the opened handle is a regular file.
func OpenRegularInDirNoFollow(absRoot, relSlash string, strictShare bool) (*os.File, FileMeta, error) {
	rootDir, err := OpenDirNoFollow(filepath.Clean(absRoot))
	if err != nil {
		return nil, FileMeta{}, err
	}
	defer rootDir.Close()

	parent, ownsParent, base, err := walkRelParent(rootDir, relSlash)
	if err != nil {
		return nil, FileMeta{}, err
	}
	if ownsParent {
		defer parent.Close()
	}

	f, err := OpenChildFileNoFollow(parent, base, strictShare)
	if err != nil {
		return nil, FileMeta{}, err
	}
	meta, err := FileHandleMeta(f)
	if err != nil {
		_ = f.Close()
		return nil, FileMeta{}, err
	}
	if !meta.IsRegular {
		_ = f.Close()
		return nil, FileMeta{}, ErrNotRegular
	}
	if meta.IsOnlineOnly {
		_ = f.Close()
		return nil, FileMeta{}, ErrOnlineOnly
	}
	return f, meta, nil
}

// StatInDirNoFollow inspects relSlash relative to absRoot without following ANY symlinks
// or reparse points along absRoot or relSlash, without opening file data, and without blocking on FIFOs.
func StatInDirNoFollow(absRoot, relSlash string) (FileMeta, error) {
	rootDir, err := OpenDirNoFollow(filepath.Clean(absRoot))
	if err != nil {
		return FileMeta{}, err
	}
	defer rootDir.Close()

	parent, ownsParent, base, err := walkRelParent(rootDir, relSlash)
	if err != nil {
		return FileMeta{}, err
	}
	if ownsParent {
		defer parent.Close()
	}
	return StatChildNoFollow(parent, base)
}
