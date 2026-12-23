package server

import (
	"context"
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
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/library"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/policy"
)

var (
	defaultArtifactPolicy = policy.Default().Limits.Artifacts

	// artifactSandboxCSP matches policy/defaults/limits.json for inline HTML/SVG previews.
	artifactSandboxCSP = policy.Default().Limits.CSP.ArtifactSandbox

	maxInlineArtifactBytes   = defaultArtifactPolicy.MaxInlineBytes
	maxArtifactFilenameChars = defaultArtifactPolicy.MaxFilenameChars
)

func copyStringMap(src map[string]string) map[string]string {
	out := make(map[string]string, len(src))
	for k, v := range src {
		out[k] = v
	}
	return out
}

func makeLowerExtSet(exts []string) map[string]struct{} {
	out := make(map[string]struct{}, len(exts))
	for _, ext := range exts {
		out[strings.ToLower(ext)] = struct{}{}
	}
	return out
}

var (
	errPathOutsideRoots = errors.New("path is outside allowed roots")
	errNotRegularFile   = errors.New("path is not a regular file")
	errFileChanged      = errors.New("file changed during read")
	errFileBusy         = errors.New("file is busy")
	errFileOnlineOnly   = errors.New("file is online-only")

	winDriveAbsRe           = regexp.MustCompile(`^[A-Za-z]:[\\/]`)
	inlineExtRe             = regexp.MustCompile(`(?i)\.[a-z0-9]+$`)
	systemOpenableExtraExts = makeLowerExtSet(defaultArtifactPolicy.SystemOpenableExtraExtensions)
	inlineContentTypes      = copyStringMap(defaultArtifactPolicy.InlineContentTypes)
)

// FileIdentity captures kernel stat metadata to detect concurrent file replacement or edits.
type FileIdentity struct {
	Dev uint64
	Ino uint64
	// See confined.FileMeta: the complete Windows file ID when Ino can't hold it.
	Ino128            string
	Ino128Unavailable bool
	Size              int64
	MtimeNs           int64
	CtimeNs           int64
	IsRegular         bool
}

// pinnedRoot records the canonical path and directory identity captured when a static root was granted.
type pinnedRoot struct {
	path    string
	id      confined.ObjectID
	hasStat bool
}

func pinAllowedRoots(roots []string) []pinnedRoot {
	if len(roots) == 0 {
		return nil
	}
	out := make([]pinnedRoot, 0, len(roots))
	for _, raw := range roots {
		if !isLocalAbsolutePath(raw) {
			continue
		}
		cleaned := filepath.Clean(raw)
		canon := cleaned
		var id confined.ObjectID
		var hasStat bool
		_ = dataless.WithoutRecall(func() error {
			if c, err := filepath.EvalSymlinks(cleaned); err == nil && isLocalAbsolutePath(c) {
				canon = filepath.Clean(c)
			}
			dir, err := confined.OpenDirNoFollow(canon)
			if err == nil {
				defer dir.Close()
				if meta, merr := confined.FileHandleMeta(dir); merr == nil && meta.IsDir {
					id = meta.ObjectID()
					hasStat = true
				}
			}
			return nil
		})
		out = append(out, pinnedRoot{
			path:    canon,
			id:      id,
			hasStat: hasStat,
		})
	}
	return out
}

func metaToIdentity(m confined.FileMeta) FileIdentity {
	return FileIdentity{
		Dev:               m.Dev,
		Ino:               m.Ino,
		Ino128:            m.Ino128,
		Ino128Unavailable: m.Ino128Unavailable,
		Size:              m.Size,
		MtimeNs:           m.MtimeNs,
		CtimeNs:           m.CtimeNs,
		IsRegular:         m.IsRegular,
	}
}

// meta gives the identity's file ID back in the form that compares and prints it.
func (id FileIdentity) meta() confined.FileMeta {
	return confined.FileMeta{Dev: id.Dev, Ino: id.Ino, Ino128: id.Ino128, Ino128Unavailable: id.Ino128Unavailable}
}

// pythonArtifactIdentity pins a saved file for Python, which compares the whole
// file ID. It returns nil when Windows could not supply a complete one.
func (id FileIdentity) pythonArtifactIdentity() *jobs.ArtifactIdentity {
	inode, ok := library.FileStamp{
		Ino: id.Ino, Ino128: id.Ino128, Ino128Unavailable: id.Ino128Unavailable,
	}.PythonInode()
	if !ok {
		return nil
	}
	return &jobs.ArtifactIdentity{Dev: id.Dev, Ino: inode, Size: id.Size, MtimeNs: id.MtimeNs}
}

func fileHandleIdentity(f *os.File) (FileIdentity, error) {
	meta, err := confined.FileHandleMeta(f)
	if err != nil {
		return FileIdentity{}, err
	}
	return metaToIdentity(meta), nil
}

func fileIdentityEqual(a, b FileIdentity) bool {
	return a.IsRegular == b.IsRegular &&
		a.Dev == b.Dev &&
		a.Ino == b.Ino &&
		a.Ino128 == b.Ino128 &&
		a.Ino128Unavailable == b.Ino128Unavailable &&
		a.Size == b.Size &&
		a.MtimeNs == b.MtimeNs &&
		a.CtimeNs == b.CtimeNs
}

func fileIdentityHexETag(id FileIdentity) string {
	raw := fmt.Sprintf("(%d, %s, %d, %d, %d)", id.Dev, id.meta().FileIDText(), id.Size, id.MtimeNs, id.CtimeNs)
	sum := sha256.Sum256([]byte(raw))
	return `"` + hex.EncodeToString(sum[:]) + `"`
}

func fileIdentityBase64ETag(id FileIdentity) string {
	raw := fmt.Sprintf("%d:%s:%d:%d:%d", id.Dev, id.meta().FileIDText(), id.Size, id.MtimeNs, id.CtimeNs)
	sum := sha256.Sum256([]byte(raw))
	return `"` + base64.RawURLEncoding.EncodeToString(sum[:]) + `"`
}

// singleRangeHeader enforces HTTP Range header field cardinality (rejecting multiple separate
// Range header fields instead of silently selecting the first).
func singleRangeHeader(h http.Header) (string, bool) {
	if h == nil {
		return "", true
	}
	vals := h.Values("Range")
	if len(vals) == 0 {
		return "", true
	}
	if len(vals) > 1 {
		return "", false
	}
	return vals[0], true
}

func singleIfRangeMatches(h http.Header, etag string) bool {
	if h == nil {
		return true
	}
	vals := h.Values("If-Range")
	if len(vals) == 0 {
		return true
	}
	if len(vals) > 1 {
		return false
	}
	return vals[0] == "" || vals[0] == etag
}

// isLocalAbsolutePath reports whether p is an absolute local filesystem path (not UNC/NUL).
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

func normalizedComparePath(p string) string {
	cleaned := filepath.Clean(p)
	if runtime.GOOS == "windows" {
		return strings.ToLower(cleaned)
	}
	return cleaned
}

func sameCanonicalPath(a, b string) bool {
	if a == "" || b == "" {
		return false
	}
	rel, err := filepath.Rel(normalizedComparePath(a), normalizedComparePath(b))
	return err == nil && (rel == "." || rel == "")
}

func pathInsideRoot(root, candidate string) bool {
	if root == "" || candidate == "" {
		return false
	}
	rel, err := filepath.Rel(normalizedComparePath(root), normalizedComparePath(candidate))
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
	rel, err := filepath.Rel(normalizedComparePath(root), normalizedComparePath(candidate))
	if err != nil {
		return false
	}
	sep := string(filepath.Separator)
	return rel == "." || rel == "" || (rel != ".." && !strings.HasPrefix(rel, ".."+sep) && !filepath.IsAbs(rel))
}

func matchCanonicalRoot(cleanedAbs string, allowedRoots []string, pinned []pinnedRoot) (string, string, *pinnedRoot, bool) {
	if len(pinned) > 0 {
		for i := range pinned {
			root := pinned[i].path
			if !isLocalAbsolutePath(root) {
				continue
			}
			if !pathInsideRoot(root, cleanedAbs) {
				continue
			}
			rel, err := filepath.Rel(root, cleanedAbs)
			if err != nil {
				continue
			}
			relSlash := filepath.ToSlash(rel)
			if relSlash == "" || relSlash == "." || strings.HasPrefix(relSlash, "/") || strings.Contains(relSlash, "\\") {
				continue
			}
			return root, relSlash, &pinned[i], true
		}
		return "", "", nil, false
	}

	for _, root := range allowedRoots {
		if !isLocalAbsolutePath(root) {
			continue
		}
		cleanedRoot := filepath.Clean(root)
		// Never re-resolve allowedRoots via EvalSymlinks: discovery supplies canonical roots,
		// and following a replaced root symlink would widen access outside the granted folder.
		if !pathInsideRoot(cleanedRoot, cleanedAbs) {
			continue
		}
		rel, err := filepath.Rel(cleanedRoot, cleanedAbs)
		if err != nil {
			continue
		}
		relSlash := filepath.ToSlash(rel)
		if relSlash == "" || relSlash == "." || strings.HasPrefix(relSlash, "/") || strings.Contains(relSlash, "\\") {
			continue
		}
		return cleanedRoot, relSlash, nil, true
	}
	return "", "", nil, false
}

func mapConfinedError(err error) error {
	switch {
	case err == nil:
		return nil
	case errors.Is(err, confined.ErrFileBusy):
		return errFileBusy
	case errors.Is(err, confined.ErrOnlineOnly):
		return errFileOnlineOnly
	case errors.Is(err, confined.ErrNotRegular):
		return errNotRegularFile
	case errors.Is(err, os.ErrNotExist):
		return os.ErrNotExist
	default:
		return errPathOutsideRoots
	}
}

func verifyPinnedRootDir(dir *os.File, pin *pinnedRoot) error {
	if pin == nil || !pin.hasStat {
		return nil
	}
	meta, err := confined.FileHandleMeta(dir)
	if err != nil || !meta.IsDir || meta.ObjectID() != pin.id {
		return confined.ErrOutsideRoot
	}
	return nil
}

// statConfinedRegularFile inspects absPath strictly confined inside one of allowedRoots
// without following replacement symlinks along the root or relative path, without opening
// file data, and without blocking on POSIX FIFOs.
func statConfinedRegularFile(absPath string, allowedRoots []string, pinned []pinnedRoot) (FileIdentity, string, bool, error) {
	if !isLocalAbsolutePath(absPath) {
		return FileIdentity{}, "", false, errPathOutsideRoots
	}
	cleanedAbs := filepath.Clean(absPath)
	cleanedRoot, relSlash, pin, ok := matchCanonicalRoot(cleanedAbs, allowedRoots, pinned)
	if !ok {
		return FileIdentity{}, "", false, errPathOutsideRoots
	}

	var (
		meta    confined.FileMeta
		statErr error
	)
	scopeErr := dataless.WithoutRecall(func() error {
		rootDir, err := confined.OpenDirNoFollow(cleanedRoot)
		if err != nil {
			statErr = err
			return nil
		}
		defer rootDir.Close()
		if err := verifyPinnedRootDir(rootDir, pin); err != nil {
			statErr = err
			return nil
		}
		parts := strings.Split(relSlash, "/")
		cur := rootDir
		ownsCur := false
		for _, seg := range parts[:len(parts)-1] {
			next, oerr := confined.OpenChildDirNoFollow(cur, seg)
			if ownsCur {
				_ = cur.Close()
			}
			if oerr != nil {
				statErr = oerr
				return nil
			}
			cur = next
			ownsCur = true
		}
		if ownsCur {
			defer cur.Close()
		}
		m, merr := confined.StatChildNoFollow(cur, parts[len(parts)-1])
		if merr != nil {
			statErr = merr
			return nil
		}
		if m.IsSymlink {
			statErr = confined.ErrSymlink
			return nil
		}
		if !m.IsRegular {
			statErr = confined.ErrNotRegular
			return nil
		}
		meta = m
		return nil
	})
	if scopeErr != nil {
		return FileIdentity{}, "", false, fmt.Errorf("dataless policy failed: %w", scopeErr)
	}
	if statErr != nil {
		return FileIdentity{}, "", false, mapConfinedError(statErr)
	}
	id := metaToIdentity(meta)
	if !id.IsRegular {
		return FileIdentity{}, "", false, errNotRegularFile
	}
	resolved := filepath.Join(cleanedRoot, filepath.FromSlash(relSlash))
	return id, resolved, meta.IsOnlineOnly, nil
}

// openConfinedRegularFile opens absPath strictly confined inside one of allowedRoots
// without following replacement symlinks on the root or any component, without blocking
// on POSIX FIFOs, and refusing online-only cloud files before opening data.
func openConfinedRegularFile(ctx context.Context, absPath string, allowedRoots []string, strictShare bool, pinned []pinnedRoot) (*os.File, FileIdentity, string, error) {
	if !isLocalAbsolutePath(absPath) {
		return nil, FileIdentity{}, "", errPathOutsideRoots
	}
	cleanedAbs := filepath.Clean(absPath)
	cleanedRoot, relSlash, pin, ok := matchCanonicalRoot(cleanedAbs, allowedRoots, pinned)
	if !ok {
		return nil, FileIdentity{}, "", errPathOutsideRoots
	}

	var (
		openedFile *os.File
		id         FileIdentity
		openErr    error
	)
	scopeErr := dataless.WithoutRecall(func() error {
		rootDir, err := confined.OpenDirNoFollow(cleanedRoot)
		if err != nil {
			openErr = err
			return nil
		}
		defer rootDir.Close()
		if err := verifyPinnedRootDir(rootDir, pin); err != nil {
			openErr = err
			return nil
		}
		parts := strings.Split(relSlash, "/")
		cur := rootDir
		ownsCur := false
		for _, seg := range parts[:len(parts)-1] {
			next, oerr := confined.OpenChildDirNoFollow(cur, seg)
			if ownsCur {
				_ = cur.Close()
			}
			if oerr != nil {
				openErr = oerr
				return nil
			}
			cur = next
			ownsCur = true
		}
		if ownsCur {
			defer cur.Close()
		}

		// Metadata-only pre-check before opening file data so online-only cloud files are never recalled.
		base := parts[len(parts)-1]
		preMeta, perr := confined.StatChildNoFollow(cur, base)
		if perr != nil {
			openErr = perr
			return nil
		}
		if preMeta.IsSymlink {
			openErr = confined.ErrSymlink
			return nil
		}
		if !preMeta.IsRegular {
			openErr = confined.ErrNotRegular
			return nil
		}
		if preMeta.IsOnlineOnly {
			openErr = errFileOnlineOnly
			return nil
		}
		if ctx != nil && ctx.Err() != nil {
			openErr = ctx.Err()
			return nil
		}

		f, ferr := confined.OpenChildFileNoFollow(cur, base, strictShare)
		if ferr != nil {
			openErr = ferr
			return nil
		}
		meta, merr := confined.FileHandleMeta(f)
		if merr != nil {
			_ = f.Close()
			openErr = merr
			return nil
		}
		if !meta.IsRegular {
			_ = f.Close()
			openErr = confined.ErrNotRegular
			return nil
		}
		if meta.IsOnlineOnly {
			_ = f.Close()
			openErr = errFileOnlineOnly
			return nil
		}
		openedFile = f
		id = metaToIdentity(meta)
		return nil
	})
	if scopeErr != nil {
		if openedFile != nil {
			_ = openedFile.Close()
		}
		return nil, FileIdentity{}, "", fmt.Errorf("dataless policy failed: %w", scopeErr)
	}
	if openErr != nil {
		if openedFile != nil {
			_ = openedFile.Close()
		}
		if errors.Is(openErr, errFileOnlineOnly) {
			return nil, FileIdentity{}, "", errFileOnlineOnly
		}
		if errors.Is(openErr, context.Canceled) || errors.Is(openErr, context.DeadlineExceeded) {
			return nil, FileIdentity{}, "", openErr
		}
		return nil, FileIdentity{}, "", mapConfinedError(openErr)
	}
	if openedFile == nil || !id.IsRegular {
		if openedFile != nil {
			_ = openedFile.Close()
		}
		return nil, FileIdentity{}, "", errNotRegularFile
	}

	resolved := filepath.Join(cleanedRoot, filepath.FromSlash(relSlash))
	return openedFile, id, resolved, nil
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
	if inlineArtifactType(name, 0) != "" {
		return true
	}
	ext := strings.ToLower(inlineExtRe.FindString(name))
	if ext == "" {
		return false
	}
	_, ok := systemOpenableExtraExts[ext]
	return ok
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
	if len(runes) > maxArtifactFilenameChars {
		runes = runes[len(runes)-maxArtifactFilenameChars:]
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
// honoring context cancellation (e.g., remote session revocation/expiry/logout/suppression)
// before every read and write, and verifying kernel file identity between chunks.
func streamCheckedRange(
	ctx context.Context,
	w http.ResponseWriter,
	f *os.File,
	expected FileIdentity,
	start, end int64,
	isSuppressed func() bool,
) error {
	if ctx == nil {
		ctx = context.Background()
	}
	remaining := end - start + 1
	if remaining <= 0 {
		return nil
	}
	if err := ctx.Err(); err != nil {
		return err
	}
	if isSuppressed != nil && isSuppressed() {
		return context.Canceled
	}
	if _, err := f.Seek(start, io.SeekStart); err != nil {
		return err
	}

	// Cancel any blocked socket write immediately when ctx is canceled (e.g. session revoked).
	rc := http.NewResponseController(w)
	stopCancel := context.AfterFunc(ctx, func() {
		_ = rc.SetWriteDeadline(time.Now())
	})
	defer stopCancel()

	buf := make([]byte, viewerChunkBytes)
	for remaining > 0 {
		if err := ctx.Err(); err != nil {
			return err
		}
		if isSuppressed != nil && isSuppressed() {
			return context.Canceled
		}

		toRead := int64(len(buf))
		if remaining < toRead {
			toRead = remaining
		}
		var (
			n       int
			readErr error
			changed bool
		)
		scopeErr := dataless.WithoutRecall(func() error {
			n, readErr = f.Read(buf[:toRead])
			if n > 0 {
				if curID, serr := fileHandleIdentity(f); serr != nil || !fileIdentityEqual(curID, expected) {
					changed = true
				}
			}
			return nil
		})
		if scopeErr != nil {
			return fmt.Errorf("dataless policy failed: %w", scopeErr)
		}
		if changed {
			return errFileChanged
		}
		if err := ctx.Err(); err != nil {
			return err
		}
		if isSuppressed != nil && isSuppressed() {
			return context.Canceled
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
