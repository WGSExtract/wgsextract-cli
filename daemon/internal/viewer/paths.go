package viewer

import (
	"context"
	"errors"
	"net/http"
	"os"
	"path/filepath"
	"regexp"
	"runtime"
	"strconv"
	"strings"
	"syscall"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/dataless"
)

const outsideLibrariesMessage = "Viewer path is outside the configured libraries."

var (
	winDriveAbsRe = regexp.MustCompile(`^[A-Za-z]:[\\/]`)
	mtimeFracRe   = regexp.MustCompile(`\.(\d{4,6})(?:Z|[+-]\d\d:\d\d)$`)
)

// MissingPathError distinguishes a missing viewer file (or unavailable root) from a permission refusal.
type MissingPathError struct {
	Status  int
	Message string
}

func (e *MissingPathError) Error() string { return e.Message }

// AsHTTPError converts a MissingPathError into an *auth.HTTPError for route responses.
func (e *MissingPathError) AsHTTPError() *auth.HTTPError {
	return &auth.HTTPError{Status: e.Status, Message: e.Message}
}

// IsMissingViewerPath reports whether err represents a missing file or non-directory path component.
func IsMissingViewerPath(err error) bool {
	if err == nil {
		return false
	}
	var mp *MissingPathError
	if errors.As(err, &mp) {
		return true
	}
	return errors.Is(err, os.ErrNotExist) || errors.Is(err, syscall.ENOENT) || errors.Is(err, syscall.ENOTDIR)
}

// PathAuthorizer resolves and authorizes a local viewer file path.
type PathAuthorizer func(file string) (string, error)

// IsLocalViewerPath validates an absolute local path without NUL bytes, ".." segments, or UNC prefixes,
// matching isLocalViewerPath in gui/app/web/src/server/viewer-scope.ts.
func IsLocalViewerPath(file string) bool {
	if file == "" || strings.ContainsRune(file, 0) {
		return false
	}
	if len(file) >= 2 && (file[0] == '/' || file[0] == '\\') && (file[1] == '/' || file[1] == '\\') {
		return false
	}
	for _, seg := range strings.FieldsFunc(file, func(r rune) bool { return r == '/' || r == '\\' }) {
		if seg == ".." {
			return false
		}
	}
	if runtime.GOOS == "windows" {
		return winDriveAbsRe.MatchString(file)
	}
	return filepath.IsAbs(file)
}

func pathInside(file, root string) bool {
	rel, err := filepath.Rel(root, file)
	if err != nil {
		return false
	}
	sep := string(filepath.Separator)
	return rel != "" && rel != "." && rel != ".." && !strings.HasPrefix(rel, ".."+sep) && !filepath.IsAbs(rel)
}

func pathHasDotDot(file string) bool {
	for _, seg := range strings.FieldsFunc(file, func(r rune) bool { return r == '/' || r == '\\' }) {
		if seg == ".." {
			return true
		}
	}
	return false
}

// LocalViewerPath validates any explicit user-chosen local file: absolute, no traversal, canonical regular file.
// Matches localViewerPath in gui/app/web/src/server/viewer-files.ts.
func LocalViewerPath(file string) (string, error) {
	if !filepath.IsAbs(file) || strings.ContainsRune(file, 0) || pathHasDotDot(file) {
		return "", &auth.HTTPError{Status: http.StatusForbidden, Message: outsideLibrariesMessage}
	}
	abs := filepath.Clean(file)
	var canonical string
	var info os.FileInfo
	err := dataless.WithoutRecall(func() error {
		c, rerr := filepath.EvalSymlinks(abs)
		if rerr != nil {
			if IsMissingViewerPath(rerr) {
				return &MissingPathError{Status: http.StatusNotFound, Message: "Viewer file not found."}
			}
			return rerr
		}
		st, serr := os.Stat(c)
		if serr != nil {
			if IsMissingViewerPath(serr) {
				return &MissingPathError{Status: http.StatusNotFound, Message: "Viewer file not found."}
			}
			return serr
		}
		canonical = c
		info = st
		return nil
	})
	if err != nil {
		return "", err
	}
	if !info.Mode().IsRegular() {
		return "", &auth.HTTPError{Status: http.StatusForbidden, Message: "Viewer paths must be regular files."}
	}
	return canonical, nil
}

// GuardedViewerPath verifies that BOTH the requested spelling AND canonical symlink target
// reside inside the SAME configured library root directory, and that the target is a regular file.
// Matches guardedViewerPath in gui/app/web/src/server/viewer-files.ts.
func GuardedViewerPath(file string, roots []string) (string, error) {
	if !filepath.IsAbs(file) || strings.ContainsRune(file, 0) || pathHasDotDot(file) {
		return "", &auth.HTTPError{Status: http.StatusForbidden, Message: outsideLibrariesMessage}
	}
	absolute := filepath.Clean(file)
	var canonical string
	var canonicalResolved bool
	hasUnavailableRoot := false

	for _, root := range roots {
		cleanRoot := filepath.Clean(root)
		if !pathInside(absolute, cleanRoot) {
			continue
		}
		var canonicalRoot string
		var rootIsDir bool
		err := dataless.WithoutRecall(func() error {
			cr, rerr := filepath.EvalSymlinks(cleanRoot)
			if rerr != nil {
				if IsMissingViewerPath(rerr) {
					return nil
				}
				return rerr
			}
			st, serr := os.Stat(cr)
			if serr != nil {
				if IsMissingViewerPath(serr) {
					return nil
				}
				return serr
			}
			if st.IsDir() {
				canonicalRoot = cr
				rootIsDir = true
			}
			return nil
		})
		if err != nil {
			return "", err
		}
		if !rootIsDir {
			hasUnavailableRoot = true
			continue
		}
		if !canonicalResolved {
			err := dataless.WithoutRecall(func() error {
				c, rerr := filepath.EvalSymlinks(absolute)
				if rerr != nil {
					if IsMissingViewerPath(rerr) {
						return &MissingPathError{Status: http.StatusNotFound, Message: "Viewer file not found."}
					}
					return rerr
				}
				canonical = c
				canonicalResolved = true
				return nil
			})
			if err != nil {
				return "", err
			}
		}
		if pathInside(canonical, canonicalRoot) {
			var info os.FileInfo
			err := dataless.WithoutRecall(func() error {
				st, serr := os.Stat(canonical)
				if serr != nil {
					if IsMissingViewerPath(serr) {
						return &MissingPathError{Status: http.StatusNotFound, Message: "Viewer file not found."}
					}
					return serr
				}
				info = st
				return nil
			})
			if err != nil {
				return "", err
			}
			if !info.Mode().IsRegular() {
				return "", &auth.HTTPError{Status: http.StatusForbidden, Message: "Viewer paths must be regular files."}
			}
			return canonical, nil
		}
	}
	if !canonicalResolved && hasUnavailableRoot {
		return "", &MissingPathError{Status: http.StatusForbidden, Message: outsideLibrariesMessage}
	}
	return "", &auth.HTTPError{Status: http.StatusForbidden, Message: outsideLibrariesMessage}
}

type dirIdentity struct {
	dev uint64
	ino uint64
}

func sameDirIdentity(a, b dirIdentity) bool {
	return a.dev == b.dev && a.ino == b.ino
}

type verifiedFile struct {
	file          *os.File
	meta          confined.FileMeta
	canonical     string
	canonicalRoot string
	rootID        dirIdentity
	hasRootID     bool
}

func (vf *verifiedFile) Close() error {
	if vf == nil || vf.file == nil {
		return nil
	}
	return vf.file.Close()
}

func canonicalPathNoRecall(p string) (string, error) {
	if p == "" || !filepath.IsAbs(p) || strings.ContainsRune(p, 0) || pathHasDotDot(p) {
		return "", &auth.HTTPError{Status: http.StatusForbidden, Message: outsideLibrariesMessage}
	}
	var canonical string
	err := dataless.WithoutRecall(func() error {
		c, rerr := filepath.EvalSymlinks(filepath.Clean(p))
		if rerr != nil {
			return rerr
		}
		canonical = c
		return nil
	})
	return canonical, err
}

func openChildRegularChecked(
	ctx context.Context,
	parentFD *os.File,
	base string,
	canonicalPath string,
	strictShare bool,
	approvedOnlineOnly bool,
	checkOnlineOnly OnlineOnlyFunc,
) (*os.File, confined.FileMeta, error) {
	if ctx == nil {
		ctx = context.Background()
	}
	if checkOnlineOnly == nil {
		checkOnlineOnly = dataless.IsOnlineOnlyPath
	}

	var preMeta confined.FileMeta
	var preErr error
	scopeErr := dataless.WithoutRecall(func() error {
		m, serr := confined.StatChildNoFollow(parentFD, base)
		if serr != nil {
			preErr = serr
			return nil
		}
		preMeta = m
		return nil
	})
	if scopeErr != nil {
		return nil, confined.FileMeta{}, scopeErr
	}
	if preErr != nil {
		return nil, confined.FileMeta{}, preErr
	}
	if preMeta.IsSymlink {
		return nil, confined.FileMeta{}, confined.ErrSymlink
	}
	if !preMeta.IsRegular {
		return nil, confined.FileMeta{}, confined.ErrNotRegular
	}
	if !approvedOnlineOnly {
		if preMeta.IsOnlineOnly {
			return nil, confined.FileMeta{}, confined.ErrOnlineOnly
		}
		if online, oerr := checkOnlineOnly(ctx, canonicalPath); oerr != nil || online {
			return nil, confined.FileMeta{}, confined.ErrOnlineOnly
		}
	}

	var opened *os.File
	var meta confined.FileMeta
	var openErr error
	openWork := func() error {
		f, ferr := confined.OpenChildFileNoFollow(parentFD, base, strictShare)
		if ferr != nil {
			openErr = ferr
			return nil
		}
		m, merr := confined.FileHandleMeta(f)
		if merr != nil {
			_ = f.Close()
			openErr = merr
			return nil
		}
		if !m.IsRegular {
			_ = f.Close()
			openErr = confined.ErrNotRegular
			return nil
		}
		if !approvedOnlineOnly && m.IsOnlineOnly {
			_ = f.Close()
			openErr = confined.ErrOnlineOnly
			return nil
		}
		opened = f
		meta = m
		return nil
	}
	if approvedOnlineOnly {
		scopeErr = dataless.WithMaterialization(openWork)
	} else {
		scopeErr = dataless.WithoutRecall(openWork)
	}
	if scopeErr != nil {
		if opened != nil {
			_ = opened.Close()
		}
		return nil, confined.FileMeta{}, scopeErr
	}
	if openErr != nil {
		if opened != nil {
			_ = opened.Close()
		}
		return nil, confined.FileMeta{}, openErr
	}
	return opened, meta, nil
}

// openGuardedViewerFile resolves any supported in-root alias once, verifies the target stays inside
// the same configured library root directory, and opens the regular file through verified directory
// and leaf handles without following replacement symlinks. When expectedRoot is non-nil, the
// opened root directory handle must match that pinned (dev, ino) identity.
func openGuardedViewerFile(
	ctx context.Context,
	file string,
	roots []string,
	strictShare bool,
	approvedOnlineOnly bool,
	checkOnlineOnly OnlineOnlyFunc,
	expectedRoot *dirIdentity,
) (*verifiedFile, error) {
	if !filepath.IsAbs(file) || strings.ContainsRune(file, 0) || pathHasDotDot(file) {
		return nil, &auth.HTTPError{Status: http.StatusForbidden, Message: outsideLibrariesMessage}
	}
	absolute := filepath.Clean(file)
	var canonical string
	var canonicalResolved bool
	hasUnavailableRoot := false

	for _, root := range roots {
		cleanRoot := filepath.Clean(root)
		if !pathInside(absolute, cleanRoot) {
			continue
		}

		var canonicalRoot string
		var rootFD *os.File
		var rootMeta confined.FileMeta
		var rootErr error
		scopeErr := dataless.WithoutRecall(func() error {
			cr, rerr := filepath.EvalSymlinks(cleanRoot)
			if rerr != nil {
				if IsMissingViewerPath(rerr) {
					return nil
				}
				rootErr = rerr
				return nil
			}
			d, derr := confined.OpenDirNoFollow(cr)
			if derr != nil {
				if IsMissingViewerPath(derr) || errors.Is(derr, confined.ErrSymlink) || errors.Is(derr, confined.ErrNotRegular) {
					return nil
				}
				rootErr = derr
				return nil
			}
			m, merr := confined.FileHandleMeta(d)
			if merr != nil || !m.IsDir {
				_ = d.Close()
				if merr != nil && !IsMissingViewerPath(merr) {
					rootErr = merr
				}
				return nil
			}
			canonicalRoot = filepath.Clean(cr)
			rootFD = d
			rootMeta = m
			return nil
		})
		if scopeErr != nil {
			if rootFD != nil {
				_ = rootFD.Close()
			}
			return nil, scopeErr
		}
		if rootErr != nil {
			if rootFD != nil {
				_ = rootFD.Close()
			}
			return nil, rootErr
		}
		if rootFD == nil {
			hasUnavailableRoot = true
			continue
		}

		if expectedRoot != nil {
			curRootID := dirIdentity{dev: rootMeta.Dev, ino: rootMeta.Ino}
			if !sameDirIdentity(curRootID, *expectedRoot) {
				_ = rootFD.Close()
				continue
			}
		}

		if !canonicalResolved {
			var evalErr error
			scopeErr := dataless.WithoutRecall(func() error {
				c, rerr := filepath.EvalSymlinks(absolute)
				if rerr != nil {
					evalErr = rerr
					return nil
				}
				canonical = filepath.Clean(c)
				canonicalResolved = true
				return nil
			})
			if scopeErr != nil {
				_ = rootFD.Close()
				return nil, scopeErr
			}
			if evalErr != nil {
				_ = rootFD.Close()
				if IsMissingViewerPath(evalErr) {
					return nil, &MissingPathError{Status: http.StatusNotFound, Message: "Viewer file not found."}
				}
				return nil, evalErr
			}
		}

		if !pathInside(canonical, canonicalRoot) {
			_ = rootFD.Close()
			continue
		}
		rel, rerr := filepath.Rel(canonicalRoot, canonical)
		if rerr != nil {
			_ = rootFD.Close()
			continue
		}
		relSlash := filepath.ToSlash(rel)
		if relSlash == "" || relSlash == "." || strings.HasPrefix(relSlash, "/") || strings.Contains(relSlash, "\\") {
			_ = rootFD.Close()
			continue
		}
		parts := strings.Split(relSlash, "/")

		// Walk every directory segment beneath canonicalRoot from the verified rootFD without following symlinks.
		cur := rootFD
		ownsCur := false
		var walkErr error
		scopeErr = dataless.WithoutRecall(func() error {
			for _, seg := range parts[:len(parts)-1] {
				next, oerr := confined.OpenChildDirNoFollow(cur, seg)
				if ownsCur {
					_ = cur.Close()
				}
				if oerr != nil {
					walkErr = oerr
					cur = nil
					ownsCur = false
					return nil
				}
				cur = next
				ownsCur = true
			}
			return nil
		})
		if scopeErr != nil {
			if ownsCur && cur != nil {
				_ = cur.Close()
			}
			_ = rootFD.Close()
			return nil, scopeErr
		}
		if walkErr != nil {
			if ownsCur && cur != nil {
				_ = cur.Close()
			}
			_ = rootFD.Close()
			if IsMissingViewerPath(walkErr) {
				return nil, &MissingPathError{Status: http.StatusNotFound, Message: "Viewer file not found."}
			}
			return nil, &auth.HTTPError{Status: http.StatusForbidden, Message: outsideLibrariesMessage}
		}

		base := parts[len(parts)-1]
		f, meta, oerr := openChildRegularChecked(ctx, cur, base, canonical, strictShare, approvedOnlineOnly, checkOnlineOnly)
		if ownsCur && cur != nil {
			_ = cur.Close()
		}
		_ = rootFD.Close()
		if oerr != nil {
			if errors.Is(oerr, confined.ErrOnlineOnly) || errors.Is(oerr, confined.ErrFileBusy) {
				return nil, oerr
			}
			if errors.Is(oerr, confined.ErrNotRegular) {
				return nil, &auth.HTTPError{Status: http.StatusForbidden, Message: "Viewer paths must be regular files."}
			}
			if IsMissingViewerPath(oerr) {
				return nil, &MissingPathError{Status: http.StatusNotFound, Message: "Viewer file not found."}
			}
			return nil, &auth.HTTPError{Status: http.StatusForbidden, Message: outsideLibrariesMessage}
		}

		return &verifiedFile{
			file:          f,
			meta:          meta,
			canonical:     canonical,
			canonicalRoot: canonicalRoot,
			rootID:        dirIdentity{dev: rootMeta.Dev, ino: rootMeta.Ino},
			hasRootID:     true,
		}, nil
	}

	if !canonicalResolved && hasUnavailableRoot {
		return nil, &MissingPathError{Status: http.StatusForbidden, Message: outsideLibrariesMessage}
	}
	return nil, &auth.HTTPError{Status: http.StatusForbidden, Message: outsideLibrariesMessage}
}

// openLocalViewerFile authorizes file through authorizer (defaulting to LocalViewerPath) and opens
// the canonical regular file via a verified no-follow parent directory handle without recalling
// unapproved cloud placeholders or blocking on FIFOs.
func openLocalViewerFile(
	ctx context.Context,
	file string,
	authorizer PathAuthorizer,
	strictShare bool,
	approvedOnlineOnly bool,
	checkOnlineOnly OnlineOnlyFunc,
) (*verifiedFile, error) {
	if authorizer == nil {
		authorizer = LocalViewerPath
	}
	canonical, err := authorizer(file)
	if err != nil {
		return nil, err
	}
	canonical = filepath.Clean(canonical)

	var parentFD *os.File
	var dirErr error
	scopeErr := dataless.WithoutRecall(func() error {
		d, derr := confined.OpenDirNoFollow(filepath.Dir(canonical))
		if derr != nil {
			dirErr = derr
			return nil
		}
		parentFD = d
		return nil
	})
	if scopeErr != nil {
		return nil, scopeErr
	}
	if dirErr != nil {
		if IsMissingViewerPath(dirErr) {
			return nil, &MissingPathError{Status: http.StatusNotFound, Message: "Viewer file not found."}
		}
		return nil, &auth.HTTPError{Status: http.StatusForbidden, Message: outsideLibrariesMessage}
	}
	defer parentFD.Close()

	f, meta, oerr := openChildRegularChecked(ctx, parentFD, filepath.Base(canonical), canonical, strictShare, approvedOnlineOnly, checkOnlineOnly)
	if oerr != nil {
		if errors.Is(oerr, confined.ErrOnlineOnly) || errors.Is(oerr, confined.ErrFileBusy) {
			return nil, oerr
		}
		if errors.Is(oerr, confined.ErrNotRegular) {
			return nil, &auth.HTTPError{Status: http.StatusForbidden, Message: "Viewer paths must be regular files."}
		}
		if IsMissingViewerPath(oerr) {
			return nil, &MissingPathError{Status: http.StatusNotFound, Message: "Viewer file not found."}
		}
		return nil, &auth.HTTPError{Status: http.StatusForbidden, Message: outsideLibrariesMessage}
	}

	return &verifiedFile{
		file:      f,
		meta:      meta,
		canonical: canonical,
	}, nil
}

func dirChain(dir string) []string {
	cur := filepath.Clean(dir)
	parents := []string{cur}
	for {
		parent := filepath.Dir(cur)
		if parent == cur {
			break
		}
		parents = append(parents, parent)
		cur = parent
	}
	return parents
}

func lstatIdentity(p string) (dirIdentity, bool, bool, bool, error) {
	var id dirIdentity
	var isDir, isRegular, isSymlink bool
	err := dataless.WithoutRecall(func() error {
		info, lerr := os.Lstat(p)
		if lerr != nil {
			if IsMissingViewerPath(lerr) {
				return nil
			}
			return lerr
		}
		mode := info.Mode()
		isDir = mode.IsDir()
		isRegular = mode.IsRegular()
		isSymlink = mode&os.ModeSymlink != 0
		if isDir {
			if f, oerr := confined.OpenDirNoFollow(p); oerr == nil {
				meta, merr := confined.FileHandleMeta(f)
				_ = f.Close()
				if merr == nil && meta.IsDir {
					id = dirIdentity{dev: meta.Dev, ino: meta.Ino}
				}
			}
		} else if isRegular {
			if f, meta, oerr := confined.OpenRegularInDirNoFollow(filepath.Dir(p), filepath.Base(p), false); oerr == nil {
				_ = f.Close()
				id = dirIdentity{dev: meta.Dev, ino: meta.Ino}
			}
		}
		return nil
	})
	return id, isDir, isRegular, isSymlink, err
}

// directoryIdentity walks every component of dir without following symlinks and returns
// the final directory's kernel (dev, ino) identity.
func directoryIdentity(dir string) (dirIdentity, bool, error) {
	var id dirIdentity
	var ok bool
	err := dataless.WithoutRecall(func() error {
		f, oerr := confined.OpenDirNoFollow(filepath.Clean(dir))
		if oerr != nil {
			if IsMissingViewerPath(oerr) || errors.Is(oerr, confined.ErrSymlink) || errors.Is(oerr, confined.ErrNotRegular) {
				return nil
			}
			return oerr
		}
		defer f.Close()
		meta, merr := confined.FileHandleMeta(f)
		if merr != nil {
			return merr
		}
		if meta.IsDir && meta.Ino != 0 {
			id = dirIdentity{dev: meta.Dev, ino: meta.Ino}
			ok = true
		}
		return nil
	})
	return id, ok, err
}

type pinnedScopeRoot struct {
	root     string
	identity dirIdentity
}

// Scope pins canonical discovery root identities without following replacement symlinks.
// Matches viewerScope in gui/app/web/src/server/viewer-scope.ts.
type Scope struct {
	pinned map[int][]pinnedScopeRoot
}

// NewScope pins all valid existing local directories in roots.
func NewScope(roots []string) (*Scope, error) {
	pinned := make(map[int][]pinnedScopeRoot)
	for _, raw := range roots {
		if !IsLocalViewerPath(raw) {
			continue
		}
		abs := filepath.Clean(raw)
		id, ok, err := directoryIdentity(abs)
		if err != nil {
			return nil, err
		}
		if !ok {
			continue
		}
		depth := len(dirChain(abs)) - 1
		pinned[depth] = append(pinned[depth], pinnedScopeRoot{root: abs, identity: id})
	}
	return &Scope{pinned: pinned}, nil
}

// Authorize verifies file resolves inside one of the pinned roots (and that the root has not
// been replaced by a symlink). When allowIndexSymlink is true, a final symlink pointing to a
// regular file in the same pinned root is permitted.
func (sc *Scope) Authorize(file string, allowIndexSymlink bool) (string, error) {
	if sc == nil || !IsLocalViewerPath(file) {
		return "", &auth.HTTPError{Status: http.StatusForbidden, Message: "trackDenied"}
	}
	var canonical string
	err := dataless.WithoutRecall(func() error {
		c, rerr := filepath.EvalSymlinks(file)
		if rerr != nil {
			return rerr
		}
		canonical = c
		return nil
	})
	if err != nil {
		return "", err
	}
	if !IsLocalViewerPath(canonical) {
		return "", &auth.HTTPError{Status: http.StatusForbidden, Message: "trackDenied"}
	}

	parentsRev := dirChain(filepath.Dir(canonical))
	parents := make([]string, len(parentsRev))
	for i := range parentsRev {
		parents[i] = parentsRev[len(parentsRev)-1-i]
	}

	for depth, level := range sc.pinned {
		if depth < 0 || depth >= len(parents) {
			continue
		}
		parent := parents[depth]
		candID, candIsDir, _, _, err := lstatIdentity(parent)
		if err != nil {
			return "", err
		}
		if !candIsDir {
			continue
		}
		for _, entry := range level {
			if !sameDirIdentity(candID, entry.identity) {
				continue
			}
			curID, curOK, err := directoryIdentity(entry.root)
			if err != nil {
				return "", err
			}
			if !curOK || !sameDirIdentity(curID, entry.identity) {
				continue
			}
			_, _, linkIsFile, linkIsSymlink, err := lstatIdentity(file)
			if err != nil {
				return "", err
			}
			if linkIsFile {
				return canonical, nil
			}
			if !allowIndexSymlink || !linkIsSymlink {
				continue
			}
			var linkDir string
			if derr := dataless.WithoutRecall(func() error {
				c, rerr := filepath.EvalSymlinks(filepath.Dir(file))
				if rerr != nil {
					return rerr
				}
				linkDir = c
				return nil
			}); derr != nil {
				return "", derr
			}
			if !IsLocalViewerPath(linkDir) {
				continue
			}
			linkParentsRev := dirChain(linkDir)
			if depth >= len(linkParentsRev) {
				continue
			}
			linkRoot := linkParentsRev[len(linkParentsRev)-1-depth]
			linkAncID, linkAncDir, _, _, err := lstatIdentity(linkRoot)
			if err != nil {
				return "", err
			}
			if !linkAncDir || !sameDirIdentity(linkAncID, entry.identity) {
				continue
			}
			_, _, canonIsFile, _, err := lstatIdentity(canonical)
			if err != nil {
				return "", err
			}
			if canonIsFile {
				return canonical, nil
			}
		}
	}
	return "", &auth.HTTPError{Status: http.StatusForbidden, Message: "trackDenied"}
}

// SameViewerOutput reports whether expected refers to the same canonical regular file as actual,
// matching sameViewerOutput in gui/app/web/src/server/viewer-scope.ts.
func SameViewerOutput(expected, actual string) (bool, error) {
	if !IsLocalViewerPath(expected) {
		return false, nil
	}
	recorded := filepath.Clean(expected)
	if recorded == actual {
		return true, nil
	}
	if !strings.EqualFold(recorded, actual) {
		return false, nil
	}
	savedID, _, savedIsFile, _, err := lstatIdentity(recorded)
	if err != nil {
		if IsMissingViewerPath(err) {
			return false, nil
		}
		return false, err
	}
	openedID, _, _, _, err := lstatIdentity(actual)
	if err != nil {
		if IsMissingViewerPath(err) {
			return false, nil
		}
		return false, err
	}
	return savedIsFile && savedID.ino != 0 && sameDirIdentity(savedID, openedID), nil
}

// RecordedTime parses an ISO-8601 receipt mtime string into nanoseconds with microsecond precision,
// matching recordedTime in gui/app/web/src/server/saved-file-mtime.ts.
func RecordedTime(mtime string) (int64, bool) {
	if strings.TrimSpace(mtime) == "" {
		return 0, false
	}
	t, err := time.Parse(time.RFC3339Nano, mtime)
	if err != nil {
		return 0, false
	}
	// Truncate to milliseconds first, then apply residual microseconds (digits 4..6) matching Node's recordedTime.
	ms := t.UnixMilli()
	var residualMicros int64
	if m := mtimeFracRe.FindStringSubmatch(mtime); m != nil {
		padded := m[1]
		for len(padded) < 6 {
			padded += "0"
		}
		if v, perr := strconv.ParseInt(padded[3:6], 10, 64); perr == nil {
			residualMicros = v
		}
	}
	return ms*1_000_000 + residualMicros*1_000, true
}

// MatchesRecordedMtime checks whether actual mtimeNs is within +/-1000ns of recorded,
// matching matchesRecordedMtime in gui/app/web/src/server/saved-file-mtime.ts.
func MatchesRecordedMtime(mtimeNs int64, recorded int64, hasRecorded bool) bool {
	if !hasRecorded {
		return true
	}
	drift := mtimeNs - recorded
	return drift >= -1_000 && drift <= 1_000
}
