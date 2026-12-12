package confined

import (
	"errors"
	"fmt"
	"io"
	"net/http"
	"os"
	"path"
	"strings"
)

// ErrOutsideRoot indicates a requested path escaped or could not be resolved inside the root.
var ErrOutsideRoot = errors.New("path outside confined root")

// Reader serves files strictly confined within a root directory using Go's stdlib os.Root
// (openat2 on Linux, openat+O_NOFOLLOW on macOS, NtCreateFile+OBJ_DONT_REPARSE on Windows).
type Reader struct {
	root *os.Root
}

// OpenRoot opens a handle-relative confined root directory.
func OpenRoot(dir string) (*Reader, error) {
	root, err := os.OpenRoot(dir)
	if err != nil {
		return nil, fmt.Errorf("open root %q: %w", dir, err)
	}
	return &Reader{root: root}, nil
}

// Close releases the underlying directory file descriptor/handle.
func (r *Reader) Close() error {
	if r == nil || r.root == nil {
		return nil
	}
	return r.root.Close()
}

func cleanRelPath(rel string) (string, error) {
	if strings.ContainsRune(rel, 0) {
		return "", ErrOutsideRoot
	}
	if strings.HasPrefix(rel, "/") || strings.HasPrefix(rel, "\\") {
		return "", ErrOutsideRoot
	}
	cleaned := path.Clean("/" + strings.ReplaceAll(rel, "\\", "/"))
	cleaned = strings.TrimPrefix(cleaned, "/")
	if cleaned == "" || cleaned == "." || strings.HasPrefix(cleaned, "..") {
		return "", ErrOutsideRoot
	}
	return cleaned, nil
}

// Open opens a regular file strictly inside the root. Symlinks pointing outside the root
// are rejected by the kernel via os.Root.
func (r *Reader) Open(relPath string) (*os.File, error) {
	cleaned, err := cleanRelPath(relPath)
	if err != nil {
		return nil, err
	}
	f, err := r.root.Open(cleaned)
	if err != nil {
		return nil, err
	}
	return f, nil
}

// ReadFile reads up to maxBytes from a confined file inside the root.
func (r *Reader) ReadFile(relPath string, maxBytes int64) ([]byte, error) {
	f, err := r.Open(relPath)
	if err != nil {
		return nil, err
	}
	defer f.Close()
	info, err := f.Stat()
	if err != nil {
		return nil, err
	}
	if info.IsDir() {
		return nil, fmt.Errorf("%q is a directory", relPath)
	}
	if maxBytes > 0 && info.Size() > maxBytes {
		return nil, fmt.Errorf("%q exceeds limit (%d > %d)", relPath, info.Size(), maxBytes)
	}
	if maxBytes > 0 {
		return io.ReadAll(io.LimitReader(f, maxBytes+1))
	}
	return io.ReadAll(f)
}

// ServeFile serves a confined file with full HTTP Range support via http.ServeContent.
func (r *Reader) ServeFile(w http.ResponseWriter, req *http.Request, relPath string) error {
	f, err := r.Open(relPath)
	if err != nil {
		return err
	}
	defer f.Close()
	info, err := f.Stat()
	if err != nil {
		return err
	}
	if info.IsDir() {
		return os.ErrNotExist
	}
	http.ServeContent(w, req, info.Name(), info.ModTime(), f)
	return nil
}
