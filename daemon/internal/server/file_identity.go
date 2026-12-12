package server

import (
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"path"
	"path/filepath"
	"regexp"
	"runtime"
	"strings"
	"time"
	"unicode"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/dataless"
)

const (
	// artifactSandboxCSP matches gui/app/web/src/server/artifact-stream.ts for inline HTML/SVG previews.
	artifactSandboxCSP = "sandbox; default-src 'none'; script-src 'none'; style-src 'unsafe-inline'; img-src data:; font-src data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"

	maxInlineArtifactBytes = 16 << 20 // 16 MiB
)

var (
	errPathOutsideRoots = errors.New("path is outside allowed roots")
	errNotRegularFile   = errors.New("path is not a regular file")
	errFileChanged      = errors.New("file changed during read")

	winDriveAbsRe      = regexp.MustCompile(`^[A-Za-z]:[\\/]`)
	inlineExtRe        = regexp.MustCompile(`(?i)\.[a-z0-9]+$`)
	systemOpenableRe   = regexp.MustCompile(`(?i)\.(?:bam|cram|vcf|bed|gz|zip|parquet)$`)
	inlineContentTypes = map[string]string{
		".html": "text/html; charset=utf-8",
		".htm":  "text/html; charset=utf-8",
		".svg":  "image/svg+xml",
		".png":  "image/png",
		".jpg":  "image/jpeg",
		".jpeg": "image/jpeg",
		".gif":  "image/gif",
		".webp": "image/webp",
		".pdf":  "application/pdf",
		".txt":  "text/plain; charset=utf-8",
		".log":  "text/plain; charset=utf-8",
		".json": "text/plain; charset=utf-8",
		".tsv":  "text/plain; charset=utf-8",
		".csv":  "text/plain; charset=utf-8",
		".vcf":  "text/plain; charset=utf-8",
		".bed":  "text/plain; charset=utf-8",
		".md":   "text/plain; charset=utf-8",
	}
)

// FileIdentity captures kernel stat metadata to detect concurrent file replacement or edits.
type FileIdentity struct {
	Dev       uint64
	Ino       uint64
	Size      int64
	MtimeNs   int64
	CtimeNs   int64
	IsRegular bool
}

func fileIdentityEqual(a, b FileIdentity) bool {
	return a.IsRegular == b.IsRegular &&
		a.Dev == b.Dev &&
		a.Ino == b.Ino &&
		a.Size == b.Size &&
		a.MtimeNs == b.MtimeNs &&
		a.CtimeNs == b.CtimeNs
}

func fileIdentityHexETag(id FileIdentity) string {
	raw := fmt.Sprintf("(%d, %d, %d, %d, %d)", id.Dev, id.Ino, id.Size, id.MtimeNs, id.CtimeNs)
	sum := sha256.Sum256([]byte(raw))
	return `"` + hex.EncodeToString(sum[:]) + `"`
}

func fileIdentityBase64ETag(id FileIdentity) string {
	raw := fmt.Sprintf("%d:%d:%d:%d:%d", id.Dev, id.Ino, id.Size, id.MtimeNs, id.CtimeNs)
	sum := sha256.Sum256([]byte(raw))
	return `"` + base64.RawURLEncoding.EncodeToString(sum[:]) + `"`
}

// isLocalAbsolutePath matches localAbsolute in next-job-results.ts and viewer-scope.ts.
func isLocalAbsolutePath(p string) bool {
	if p == "" || strings.ContainsRune(p, 0) {
		return false
	}
	if len(p) >= 2 && (p[0] == '/' || p[0] == '\\') && (p[1] == '/' || p[1] == '\\') {
		return false
	}
	for _, seg := range strings.FieldsFunc(p, func(r rune) bool { return r == '/' || r == '\\' }) {
		if seg == ".." {
			return false
		}
	}
	if runtime.GOOS == "windows" {
		return winDriveAbsRe.MatchString(p)
	}
	return filepath.IsAbs(p)
}

func pathInsideRoot(root, candidate string) bool {
	if root == "" || candidate == "" {
		return false
	}
	rel, err := filepath.Rel(root, candidate)
	if err != nil {
		return false
	}
	sep := string(filepath.Separator)
	return rel != "" && rel != "." && rel != ".." && !strings.HasPrefix(rel, ".."+sep) && !filepath.IsAbs(rel)
}

func pathSameOrInsideRoot(root, candidate string) bool {
	if root == "" || candidate == "" {
		return false
	}
	rel, err := filepath.Rel(root, candidate)
	if err != nil {
		return false
	}
	sep := string(filepath.Separator)
	return rel == "." || rel == "" || (rel != ".." && !strings.HasPrefix(rel, ".."+sep) && !filepath.IsAbs(rel))
}

// openConfinedRegularFile opens absPath strictly confined inside one of allowedRoots
// using confined.OpenRoot (os.OpenRoot) + dataless.WithoutRecall so symlinks/escapes are
// blocked by the kernel and cloud dataless files are never accidentally recalled.
func openConfinedRegularFile(absPath string, allowedRoots []string) (*os.File, FileIdentity, string, error) {
	if !isLocalAbsolutePath(absPath) {
		return nil, FileIdentity{}, "", errPathOutsideRoots
	}
	cleanedAbs := filepath.Clean(absPath)
	for _, root := range allowedRoots {
		if !isLocalAbsolutePath(root) {
			continue
		}
		cleanedRoot := filepath.Clean(root)
		// Allow matching against either the spelling root or its canonical target.
		var canonicalRoot string
		_ = dataless.WithoutRecall(func() error {
			if c, err := filepath.EvalSymlinks(cleanedRoot); err == nil {
				canonicalRoot = c
			}
			return nil
		})
		if canonicalRoot == "" {
			continue
		}

		var rel string
		switch {
		case pathInsideRoot(cleanedRoot, cleanedAbs):
			var err error
			rel, err = filepath.Rel(cleanedRoot, cleanedAbs)
			if err != nil {
				continue
			}
		case pathInsideRoot(canonicalRoot, cleanedAbs):
			var err error
			rel, err = filepath.Rel(canonicalRoot, cleanedAbs)
			if err != nil {
				continue
			}
		default:
			continue
		}

		// Convert to clean slash-separated relative path for confined.Reader.
		relSlash := filepath.ToSlash(rel)
		if relSlash == "" || relSlash == "." || strings.HasPrefix(relSlash, "/") || strings.Contains(relSlash, "\\") {
			continue
		}

		var (
			openedFile *os.File
			id         FileIdentity
			openErr    error
		)
		_ = dataless.WithoutRecall(func() error {
			reader, err := confined.OpenRoot(canonicalRoot)
			if err != nil {
				openErr = err
				return nil
			}
			defer reader.Close()
			f, err := reader.Open(relSlash)
			if err != nil {
				openErr = err
				return nil
			}
			info, err := f.Stat()
			if err != nil {
				_ = f.Close()
				openErr = err
				return nil
			}
			fi := statIdentity(info)
			if !fi.IsRegular {
				_ = f.Close()
				openErr = errNotRegularFile
				return nil
			}
			openedFile = f
			id = fi
			return nil
		})

		if openErr != nil {
			if errors.Is(openErr, errNotRegularFile) {
				return nil, FileIdentity{}, "", errNotRegularFile
			}
			if errors.Is(openErr, os.ErrNotExist) {
				return nil, FileIdentity{}, "", os.ErrNotExist
			}
			// Symlink escape / outside root rejected by os.Root.
			return nil, FileIdentity{}, "", errPathOutsideRoots
		}

		resolved := filepath.Join(canonicalRoot, filepath.FromSlash(relSlash))
		return openedFile, id, resolved, nil
	}
	return nil, FileIdentity{}, "", errPathOutsideRoots
}

func recordedTimeNs(mtime string) (int64, bool) {
	trimmed := strings.TrimSpace(mtime)
	if trimmed == "" {
		return 0, false
	}
	parsed, err := time.Parse(time.RFC3339Nano, trimmed)
	if err != nil {
		return 0, false
	}
	return parsed.UnixNano(), true
}

func matchesRecordedMtime(mtimeNs, recorded int64, hasRecorded bool) bool {
	if !hasRecorded {
		return true
	}
	drift := mtimeNs - recorded
	return drift >= -1_000 && drift <= 1_000
}

func inlineArtifactType(name string, size int64) string {
	if size < 0 || size > maxInlineArtifactBytes {
		return ""
	}
	ext := strings.ToLower(inlineExtRe.FindString(name))
	if ext == "" {
		return ""
	}
	return inlineContentTypes[ext]
}

func systemOpenableArtifact(name string) bool {
	return inlineArtifactType(name, 0) != "" || systemOpenableRe.MatchString(name)
}

func artifactFilename(name string) string {
	var b strings.Builder
	b.Grow(len(name))
	for _, r := range name {
		if unicode.IsControl(r) || strings.ContainsRune(`\/:*?"<>|`, r) {
			b.WriteByte('_')
		} else {
			b.WriteRune(r)
		}
	}
	runes := []rune(b.String())
	if len(runes) > 150 {
		runes = runes[len(runes)-150:]
	}
	return string(runes)
}

func artifactDisposition(action, name string) string {
	safe := artifactFilename(name)
	var ascii strings.Builder
	ascii.Grow(len(safe))
	for _, r := range safe {
		if r >= 0x20 && r <= 0x7e {
			ascii.WriteRune(r)
		} else {
			ascii.WriteByte('_')
		}
	}
	escaped := url.PathEscape(safe)
	escaped = strings.NewReplacer(
		"'", "%27",
		"(", "%28",
		")", "%29",
		"*", "%2A",
	).Replace(escaped)
	return fmt.Sprintf(`%s; filename="%s"; filename*=UTF-8''%s`, action, ascii.String(), escaped)
}

// streamCheckedRange streams [start, end] from f in 64 KiB chunks under dataless.WithoutRecall,
// verifying file identity between chunks so concurrent edits/truncations abort cleanly.
func streamCheckedRange(w http.ResponseWriter, f *os.File, expected FileIdentity, start, end int64) error {
	remaining := end - start + 1
	if remaining <= 0 {
		return nil
	}
	if _, err := f.Seek(start, io.SeekStart); err != nil {
		return err
	}
	buf := make([]byte, viewerChunkBytes)
	for remaining > 0 {
		toRead := int64(len(buf))
		if remaining < toRead {
			toRead = remaining
		}
		var (
			n       int
			readErr error
			changed bool
		)
		_ = dataless.WithoutRecall(func() error {
			n, readErr = f.Read(buf[:toRead])
			if n > 0 {
				if info, serr := f.Stat(); serr != nil || !fileIdentityEqual(statIdentity(info), expected) {
					changed = true
				}
			}
			return nil
		})
		if changed {
			return errFileChanged
		}
		if n > 0 {
			if _, werr := w.Write(buf[:n]); werr != nil {
				return werr
			}
			remaining -= int64(n)
		}
		if readErr != nil {
			if errors.Is(readErr, io.EOF) && remaining == 0 {
				return nil
			}
			return readErr
		}
		if n == 0 {
			return io.ErrUnexpectedEOF
		}
	}
	return nil
}

// baseFileName extracts the final path component across both Unix and Windows separators.
func baseFileName(p string) string {
	p = strings.ReplaceAll(p, "\\", "/")
	return path.Base(p)
}
