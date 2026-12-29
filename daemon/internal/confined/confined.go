package confined

import (
	"errors"
	"fmt"
	"io"
	"io/fs"
	"net/http"
	"os"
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

// cleanRelPath strictly validates a relative path inside the confined root.
// Any NUL byte, backslash, leading/trailing slash, empty segment, "." or ".." segment
// is rejected outright before touching the filesystem.
func cleanRelPath(rel string) (string, error) {
	if rel == "" || strings.ContainsRune(rel, 0) || strings.ContainsRune(rel, '\\') {
		return "", ErrOutsideRoot
	}
	if strings.HasPrefix(rel, "/") || strings.HasSuffix(rel, "/") {
		return "", ErrOutsideRoot
	}
	// Reject Windows drive-letter prefixes such as "C:foo" on all platforms.
	if len(rel) >= 2 && rel[1] == ':' && ((rel[0] >= 'a' && rel[0] <= 'z') || (rel[0] >= 'A' && rel[0] <= 'Z')) {
		return "", ErrOutsideRoot
	}
	for _, seg := range strings.Split(rel, "/") {
		if seg == "" || seg == "." || seg == ".." {
			return "", ErrOutsideRoot
		}
	}
	if !fs.ValidPath(rel) {
		return "", ErrOutsideRoot
	}
	return rel, nil
}

// Open opens a regular file strictly inside the root. Symlinks pointing outside the root
// are rejected by the kernel via os.Root.
func (r *Reader) Open(relPath string) (*os.File, error) {
	cleaned, err := cleanRelPath(relPath)
	if err != nil {
		return nil, err
	}
	f, err := r.root.OpenFile(cleaned, os.O_RDONLY|nonBlockingReadFlag, 0)
	if err != nil {
		return nil, err
	}
	info, err := f.Stat()
	if err != nil {
		f.Close()
		return nil, err
	}
	if !info.Mode().IsRegular() {
		f.Close()
		return nil, ErrNotRegular
	}
	return f, nil
}

// Lstat returns confined metadata for relPath without opening file data or following a
// final symlink (so named pipes/FIFOs never block and cloud files are not recalled).
func (r *Reader) Lstat(relPath string) (os.FileInfo, error) {
	cleaned, err := cleanRelPath(relPath)
	if err != nil {
		return nil, err
	}
	return r.root.Lstat(cleaned)
}

// Stat returns confined metadata for relPath without opening file data.
func (r *Reader) Stat(relPath string) (os.FileInfo, error) {
	cleaned, err := cleanRelPath(relPath)
	if err != nil {
		return nil, err
	}
	return r.root.Stat(cleaned)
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
		data, err := io.ReadAll(io.LimitReader(f, maxBytes+1))
		if err != nil {
			return nil, err
		}
		if int64(len(data)) > maxBytes {
			return nil, fmt.Errorf("%q exceeds limit (>%d bytes)", relPath, maxBytes)
		}
		return data, nil
	}
	return io.ReadAll(f)
}

// ServeFile serves a confined file with full HTTP Range support via http.ServeContent.
func (r *Reader) ServeFile(w http.ResponseWriter, req *http.Request, relPath string) error {
	return r.ServeFileWithHeaders(w, req, relPath, "", "")
}

// ServeFileWithHeaders serves a confined file with optional Content-Type and Cache-Control headers.
func (r *Reader) ServeFileWithHeaders(w http.ResponseWriter, req *http.Request, relPath, contentType, cacheControl string) error {
	f, err := r.Open(relPath)
	if err != nil {
		if errors.Is(err, ErrNotRegular) {
			return os.ErrNotExist
		}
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
	if contentType != "" {
		w.Header().Set("Content-Type", contentType)
	}
	if cacheControl != "" {
		w.Header().Set("Cache-Control", cacheControl)
	}
	http.ServeContent(w, req, info.Name(), info.ModTime(), f)
	return nil
}
