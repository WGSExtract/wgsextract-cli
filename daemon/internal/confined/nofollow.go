package confined

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"strconv"
	"strings"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/dataless"
)

var (
	ErrUnknownIdentity = errors.New("file identity is unavailable")
	// ErrNotRegular indicates a file is not a regular file (e.g., directory, FIFO, socket, device, symlink).
	ErrNotRegular = errors.New("path is not a regular file")
	// ErrFileBusy indicates a file cannot be opened safely because another writer holds an incompatible share lock.
	ErrFileBusy = errors.New("file is busy")
	// ErrSymlink indicates a symlink or reparse point was encountered where traversal is forbidden.
	ErrSymlink = errors.New("symlink or reparse point refused")
	// ErrOnlineOnly indicates a file is an unhydrated cloud placeholder.
	ErrOnlineOnly = errors.New("file is online-only (cloud placeholder)")
	// ErrTooLarge indicates a file exceeds the configured read byte limit.
	ErrTooLarge = errors.New("file exceeds maximum size")
)

// FileMeta captures kernel metadata from an open file handle or no-follow metadata lookup.
type FileMeta struct {
	Dev uint64
	Ino uint64
	// Ino128 stores the exact decimal Windows file ID when Ino cannot represent it.
	// Only volumes without FileIdInfo support may use Ino after a query error.
	Ino128             string
	Ino128Unavailable  bool
	Nlink              uint64
	Size               int64
	MtimeNs            int64
	CtimeNs            int64
	BirthTimeNs        int64
	Mode               os.FileMode
	IsRegular          bool
	IsDir              bool
	IsSymlink          bool
	IsOnlineOnly       bool
	IsCloudPlaceholder bool
	IsJunction         bool
}

// ObjectID tells files and folders apart. Windows doesn't promise that Ino is
// unique on ReFS, so the complete ID takes part whenever Ino can't hold it.
type ObjectID struct {
	Dev    uint64
	Ino    uint64
	Ino128 string
}

// ObjectID returns an empty key when the identity is unknown. A complete
// Windows ID replaces the legacy index; the two are independent identifiers.
func (m FileMeta) ObjectID() ObjectID {
	if m.Ino128Unavailable {
		return ObjectID{}
	}
	if m.Ino128 != "" {
		return ObjectID{Dev: m.Dev, Ino128: m.Ino128}
	}
	return ObjectID{Dev: m.Dev, Ino: m.Ino}
}

func (id ObjectID) Valid() bool {
	return id != (ObjectID{})
}

// CompleteID returns ObjectID if it proves that two names mean one object.
func (m FileMeta) CompleteID() (ObjectID, bool) {
	id := m.ObjectID()
	return id, id.Valid()
}

func (m FileMeta) SameObject(other FileMeta) bool {
	id := m.ObjectID()
	return id.Valid() && id == other.ObjectID()
}

// VerifySameDirectory compares two open directory handles, including drive
// roots for which Windows does not supply file IDs.
func VerifySameDirectory(a, b *os.File) error {
	left, err := FileHandleMeta(a)
	if err != nil {
		return err
	}
	right, err := FileHandleMeta(b)
	if err != nil {
		return err
	}
	return verifyDirectoryIdentity(a, left, b, right)
}

func verifyDirectoryIdentity(a *os.File, left FileMeta, b *os.File, right FileMeta) error {
	if !left.IsDir || !right.IsDir {
		return ErrNotRegular
	}
	x, xOK := left.CompleteID()
	y, yOK := right.CompleteID()
	if xOK && yOK {
		if x != y {
			return ErrSymlink
		}
		return nil
	}
	if !xOK && !yOK && sameVolumeRoot(a, b) {
		return nil
	}
	return ErrUnknownIdentity
}

// MayBeSameObject reports whether two results could describe one object. Use it
// where a match refuses an action: an unreadable ID counts as a match if the
// legacy index agrees. SameObject requires proof.
func (m FileMeta) MayBeSameObject(other FileMeta) bool {
	id, known := m.CompleteID()
	otherID, otherKnown := other.CompleteID()
	if known && otherKnown {
		return id == otherID
	}
	// Without FileIdInfo, Dev holds only the low half of the volume serial.
	return uint32(m.Dev) == uint32(other.Dev) && m.Ino == other.Ino
}

// FileIDText preserves existing decimal tokens when the file ID fits in Ino.
func (m FileMeta) FileIDText() string {
	if m.Ino128 != "" {
		return m.Ino128
	}
	return strconv.FormatUint(m.Ino, 10)
}

// StatPath snapshots an object's metadata without opening its data.
// When follow is false, only the final component is opened without following
// links. Callers that need to confine every component must use other helpers.
func StatPath(path string, follow bool) (FileMeta, error) {
	if path == "" {
		return FileMeta{}, &os.PathError{Op: "stat", Path: path, Err: os.ErrNotExist}
	}
	meta, err := pathMeta(path, follow)
	if err != nil {
		return FileMeta{}, &os.PathError{Op: "stat", Path: path, Err: err}
	}
	return meta, nil
}

func PathIdentity(path string, follow bool) (ObjectID, error) {
	meta, err := StatPath(path, follow)
	if err != nil {
		return ObjectID{}, err
	}
	if id, ok := meta.CompleteID(); ok {
		return id, nil
	}
	return ObjectID{}, &os.PathError{Op: "identify", Path: path, Err: ErrUnknownIdentity}
}

func SamePathObject(a, b string) bool {
	left, err := PathIdentity(a, true)
	if err != nil {
		return false
	}
	right, err := PathIdentity(b, true)
	return err == nil && left == right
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

// SupportsDirFDLinks reports whether this OS supports no-follow dir_fd link resolution.
func SupportsDirFDLinks() bool {
	return supportsDirFDLinks()
}

// ReadlinkChild reads the symbolic link target of a single immediate child relative to
// an already-open directory handle without following links or reopening by path.
func ReadlinkChild(parent *os.File, name string) (string, error) {
	if parent == nil {
		return "", ErrOutsideRoot
	}
	if err := validateSingleName(name); err != nil {
		return "", err
	}
	return readlinkChild(parent, name)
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

// CanonicalRoot resolves rootDir to an absolute symlink-free directory path.
func CanonicalRoot(rootDir string) (string, error) {
	if strings.TrimSpace(rootDir) == "" {
		return "", ErrOutsideRoot
	}
	abs, err := filepath.Abs(rootDir)
	if err != nil {
		return "", err
	}
	realRoot, err := filepath.EvalSymlinks(abs)
	if err != nil {
		return "", err
	}
	info, err := os.Stat(realRoot)
	if err != nil {
		return "", err
	}
	if !info.IsDir() {
		return "", ErrOutsideRoot
	}
	return filepath.Clean(realRoot), nil
}

// StatEntryInRootNoFollow canonicalizes rootDir once (allowing OS-level symlinks such as /var -> /private/var),
// then inspects relSlash strictly inside canonicalRoot without following ANY symlinks or reparse points.
func StatEntryInRootNoFollow(rootDir, relSlash string) (FileMeta, string, error) {
	canonicalRoot, err := CanonicalRoot(rootDir)
	if err != nil {
		return FileMeta{}, "", err
	}
	meta, err := StatInDirNoFollow(canonicalRoot, relSlash)
	return meta, canonicalRoot, err
}

// ReadRegularInRootNoFollow reads relSlash strictly inside rootDir without following ANY symlinks
// or reparse points beneath rootDir, verifying dataless/online-only metadata BEFORE opening content,
// without blocking on FIFOs, and capping the read at maxBytes.
func ReadRegularInRootNoFollow(
	ctx context.Context,
	rootDir, relSlash string,
	maxBytes int64,
	isOnlineOnly func(context.Context, string) (bool, error),
) ([]byte, error) {
	if ctx == nil {
		ctx = context.Background()
	}
	if isOnlineOnly == nil {
		isOnlineOnly = dataless.IsOnlineOnlyPath
	}
	canonicalRoot, err := CanonicalRoot(rootDir)
	if err != nil {
		return nil, err
	}
	cleaned, err := cleanRelPath(relSlash)
	if err != nil {
		return nil, err
	}
	rootFD, err := OpenDirNoFollow(canonicalRoot)
	if err != nil {
		return nil, err
	}
	defer rootFD.Close()

	parent, ownsParent, base, err := walkRelParent(rootFD, cleaned)
	if err != nil {
		return nil, err
	}
	if ownsParent {
		defer parent.Close()
	}

	preMeta, err := StatChildNoFollow(parent, base)
	if err != nil {
		return nil, err
	}
	if preMeta.IsSymlink {
		return nil, ErrSymlink
	}
	if !preMeta.IsRegular {
		return nil, ErrNotRegular
	}
	if preMeta.IsOnlineOnly {
		return nil, ErrOnlineOnly
	}
	fullPath := filepath.Join(canonicalRoot, filepath.FromSlash(cleaned))
	if online, oerr := isOnlineOnly(ctx, fullPath); oerr != nil || online {
		return nil, ErrOnlineOnly
	}

	var data []byte
	err = dataless.WithoutMaterialization(func() error {
		f, oerr := OpenChildFileNoFollow(parent, base, false)
		if oerr != nil {
			return oerr
		}
		defer f.Close()
		meta, merr := FileHandleMeta(f)
		if merr != nil {
			return merr
		}
		if !meta.IsRegular {
			return ErrNotRegular
		}
		if meta.IsOnlineOnly {
			return ErrOnlineOnly
		}
		if maxBytes > 0 && meta.Size > maxBytes {
			return fmt.Errorf("%w: %s (%d > %d)", ErrTooLarge, cleaned, meta.Size, maxBytes)
		}
		if maxBytes > 0 {
			b, rerr := io.ReadAll(io.LimitReader(f, maxBytes+1))
			if rerr != nil {
				return rerr
			}
			if int64(len(b)) > maxBytes {
				return fmt.Errorf("%w: %s (>%d bytes)", ErrTooLarge, cleaned, maxBytes)
			}
			data = b
			return nil
		}
		b, rerr := io.ReadAll(f)
		if rerr != nil {
			return rerr
		}
		data = b
		return nil
	})
	if err != nil {
		return nil, err
	}
	return data, nil
}

func randomTempChildName() (string, error) {
	var b [8]byte
	if _, err := rand.Read(b[:]); err != nil {
		return "", err
	}
	return ".wgse-tmp-" + hex.EncodeToString(b[:]), nil
}

// CreateChildFileExclusiveNoFollow atomically creates a new private regular file inside parent
// with O_CREAT|O_EXCL|O_NOFOLLOW semantics, failing with os.ErrExist if any entry (including a
// symlink) already exists at name. The initial creation permissions are set directly at open time.
func CreateChildFileExclusiveNoFollow(parent *os.File, name string, perm os.FileMode) (*os.File, error) {
	if parent == nil {
		return nil, ErrOutsideRoot
	}
	if err := validateSingleName(name); err != nil {
		return nil, err
	}
	if perm == 0 {
		perm = 0o600
	}
	return createChildFileExclusiveNoFollow(parent, name, perm)
}

// WriteFileAtomicInDir writes data to a unique temporary file inside parent with mode perm
// (defaulting to 0600), fsyncs the temp file, verifies target name is absent or a local
// regular non-symlink file, and atomically renames it into place inside parent.
func WriteFileAtomicInDir(parent *os.File, name string, data []byte, perm os.FileMode) error {
	if parent == nil {
		return ErrOutsideRoot
	}
	if err := validateSingleName(name); err != nil {
		return err
	}
	if perm == 0 {
		perm = 0o600
	}
	if meta, err := StatChildNoFollow(parent, name); err == nil {
		if meta.IsSymlink {
			return ErrSymlink
		}
		if !meta.IsRegular {
			return ErrNotRegular
		}
		if meta.IsOnlineOnly {
			return ErrOnlineOnly
		}
	} else if !errors.Is(err, os.ErrNotExist) {
		return err
	}
	mode := perm & 0o777
	return writeFileAtomicInDir(parent, name, data, mode, &mode)
}

// WriteFileAtomicInDirPreserveMode atomically writes data to name inside parent while
// preserving the existing regular file's POSIX permission bits (including on the temporary
// file) or, when creating a new file, opening with 0666 without chmod so the process umask
// governs both the temporary and final file permissions.
func WriteFileAtomicInDirPreserveMode(parent *os.File, name string, data []byte) error {
	if parent == nil {
		return ErrOutsideRoot
	}
	if err := validateSingleName(name); err != nil {
		return err
	}
	createPerm := os.FileMode(0o666)
	var chmodPerm *os.FileMode
	if meta, err := StatChildNoFollow(parent, name); err == nil {
		if meta.IsSymlink {
			return ErrSymlink
		}
		if !meta.IsRegular {
			return ErrNotRegular
		}
		if meta.IsOnlineOnly {
			return ErrOnlineOnly
		}
		existing := meta.Mode & 0o777
		createPerm = existing
		chmodPerm = &existing
	} else if !errors.Is(err, os.ErrNotExist) {
		return err
	}
	return writeFileAtomicInDir(parent, name, data, createPerm, chmodPerm)
}

// UnlinkChildNoFollow directly unlinks a single immediate non-directory child inside parent
// without following symlinks.
func UnlinkChildNoFollow(parent *os.File, name string) error {
	return UnlinkChildIfNoFollow(parent, name, nil)
}

// UnlinkChildIfNoFollow is UnlinkChildNoFollow for a child that confirm accepts. On
// Windows confirm sees the very file that is deleted, even if another takes its name
// meanwhile. POSIX can only unlink by name, so there confirm runs just before.
func UnlinkChildIfNoFollow(parent *os.File, name string, confirm func(FileMeta) error) error {
	if parent == nil {
		return ErrOutsideRoot
	}
	if err := validateSingleName(name); err != nil {
		return err
	}
	return unlinkChildNoFollow(parent, name, confirm)
}

// MkdirChildNoFollow creates a single immediate subdirectory inside parent without following symlinks.
func MkdirChildNoFollow(parent *os.File, name string, perm os.FileMode) error {
	if parent == nil {
		return ErrOutsideRoot
	}
	if err := validateSingleName(name); err != nil {
		return err
	}
	if perm == 0 {
		perm = 0o700
	}
	return mkdirChildNoFollow(parent, name, perm)
}

// RemoveDirChildNoFollow removes an empty immediate subdirectory inside parent without following symlinks.
func RemoveDirChildNoFollow(parent *os.File, name string) error {
	return removeDirectory(parent, name, nil)
}

// RemoveSameDirChildNoFollow removes only the reviewed empty directory. On
// Windows the comparison and deletion use one handle, as for file deletion.
func RemoveSameDirChildNoFollow(parent *os.File, name string, expected FileMeta) error {
	return removeDirectory(parent, name, &expected)
}

func removeDirectory(parent *os.File, name string, expected *FileMeta) error {
	if parent == nil {
		return ErrOutsideRoot
	}
	if err := validateSingleName(name); err != nil {
		return err
	}
	return removeDirChildNoFollow(parent, name, expected)
}
