package runner

import (
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"os"
	"path"
	"path/filepath"
	"regexp"
	"slices"
	"strings"
	"syscall"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
)

// PackageFilesDir is the folder of an installed desktop app with the lists of files that its Windows
// packages put there: one list from each version installed over the last, and one for the releases
// before the packages had lists. Their names end in part of their own SHA-256.
const PackageFilesDir = "package-files"

const maxPackageListBytes = 8 << 20

var (
	packageListName = regexp.MustCompile(`^[^/\\:]+-([0-9a-f]{16})\.txt$`)
	packageListLine = regexp.MustCompile(`^([0-9a-f]{64})  (\S.*)$`)
)

// RemovePackageFiles deletes from an install folder the files listed in its package-files folder whose
// contents are still the listed ones, then the folders this leaves empty. A user may keep anything in
// the install folder, their workspace included, so every other file stays, as does everything behind a
// link: only an exact name with the exact contents a package gave it is known to be the app's.
func RemovePackageFiles(installDir string, log io.Writer) error {
	root, err := confined.CanonicalRoot(installDir)
	if err != nil {
		return err
	}
	lists, listed, err := readPackageLists(root)
	if err != nil {
		return err
	}
	var problems []error
	folders := map[string]bool{}
	removed := 0
	for _, name := range sortedKeys(listed) {
		deleted, rerr := removePackageFile(root, name, listed[name])
		if rerr != nil {
			problems = append(problems, fmt.Errorf("%s: %w", name, rerr))
		}
		if deleted {
			removed++
			addParentFolders(folders, name)
		}
	}
	// The lists stay while a listed file could not be deleted, so a later uninstall can.
	if len(problems) == 0 {
		for _, name := range sortedKeys(lists) {
			if _, rerr := removePackageFile(root, name, []string{lists[name]}); rerr != nil {
				problems = append(problems, fmt.Errorf("%s: %w", name, rerr))
			}
			addParentFolders(folders, name)
		}
	}
	names := sortedKeys(folders)
	// A folder sorts before what is in it.
	slices.Reverse(names)
	for _, name := range names {
		removeEmptyFolder(root, name)
	}
	fmt.Fprintf(log, "Removed %d files of this app's packages.\n", removed)
	return errors.Join(problems...)
}

// readPackageLists returns the lists, by path with their SHA-256, and the files listed, by path with
// the SHA-256 of each version of them. A file in the folder that isn't a complete list is ignored.
func readPackageLists(root string) (map[string]string, map[string][]string, error) {
	lists := map[string]string{}
	listed := map[string][]string{}
	folder, err := confined.OpenDirNoFollow(filepath.Join(root, PackageFilesDir))
	if isAbsentOrLinked(err) {
		return lists, listed, nil
	}
	if err != nil {
		return nil, nil, err
	}
	defer folder.Close()
	entries, err := os.ReadDir(filepath.Join(root, PackageFilesDir))
	if err != nil {
		return nil, nil, err
	}
	for _, entry := range entries {
		match := packageListName.FindStringSubmatch(entry.Name())
		if match == nil {
			continue
		}
		data, rerr := readPackageList(folder, entry.Name())
		if isAbsentOrLinked(rerr) {
			continue
		}
		if rerr != nil {
			return nil, nil, rerr
		}
		sum := sha256.Sum256(data)
		digest := hex.EncodeToString(sum[:])
		if !strings.HasPrefix(digest, match[1]) {
			continue
		}
		lists[PackageFilesDir+"/"+entry.Name()] = digest
		for _, line := range strings.Split(string(data), "\n") {
			fields := packageListLine.FindStringSubmatch(line)
			if fields != nil && isPackagePath(fields[2]) {
				listed[fields[2]] = append(listed[fields[2]], fields[1])
			}
		}
	}
	return lists, listed, nil
}

func readPackageList(folder *os.File, name string) ([]byte, error) {
	file, err := confined.OpenChildFileNoFollow(folder, name, true)
	if err != nil {
		return nil, err
	}
	defer file.Close()
	data, err := io.ReadAll(io.LimitReader(file, maxPackageListBytes+1))
	if err == nil && len(data) > maxPackageListBytes {
		err = confined.ErrTooLarge
	}
	return data, err
}

// isPackagePath reports whether name is a plain relative path with forward slashes.
func isPackagePath(name string) bool {
	return name != "." && path.Clean(name) == name && !strings.ContainsAny(name, "\\:*?\"<>|\x00\r") &&
		filepath.IsLocal(filepath.FromSlash(name))
}

// removePackageFile deletes the file when its contents have one of the digests. A file that is
// missing, changed, not a regular file, or reached through a link is no error: it isn't the package's.
func removePackageFile(root, name string, digests []string) (bool, error) {
	folder, err := confined.OpenDirNoFollow(filepath.Join(root, filepath.FromSlash(path.Dir(name))))
	if err != nil {
		return false, unlessNotOurs(err)
	}
	defer folder.Close()
	digest, err := fileDigest(folder, path.Base(name))
	if err != nil {
		return false, unlessNotOurs(err)
	}
	if !slices.Contains(digests, digest) {
		return false, nil
	}
	if err := confined.UnlinkChildNoFollow(folder, path.Base(name)); err != nil {
		return false, unlessNotOurs(err)
	}
	return true, nil
}

func fileDigest(folder *os.File, name string) (string, error) {
	// Checked before it is opened, so that no online-only file is downloaded.
	meta, err := confined.StatChildNoFollow(folder, name)
	if err != nil {
		return "", err
	}
	if !meta.IsRegular {
		return "", confined.ErrNotRegular
	}
	if meta.IsOnlineOnly {
		return "", confined.ErrOnlineOnly
	}
	file, err := confined.OpenChildFileNoFollow(folder, name, true)
	if err != nil {
		return "", err
	}
	defer file.Close()
	hash := sha256.New()
	if _, err := io.Copy(hash, file); err != nil {
		return "", err
	}
	return hex.EncodeToString(hash.Sum(nil)), nil
}

func removeEmptyFolder(root, name string) {
	parent, err := confined.OpenDirNoFollow(filepath.Join(root, filepath.FromSlash(path.Dir(name))))
	if err != nil {
		return
	}
	defer parent.Close()
	// The system refuses to remove a folder that isn't empty.
	_ = confined.RemoveDirChildNoFollow(parent, path.Base(name))
}

func addParentFolders(folders map[string]bool, name string) {
	for folder := path.Dir(name); folder != "."; folder = path.Dir(folder) {
		folders[folder] = true
	}
}

func isAbsentOrLinked(err error) bool {
	return err != nil && unlessNotOurs(err) == nil
}

func unlessNotOurs(err error) error {
	for _, expected := range []error{
		fs.ErrNotExist, syscall.ENOTDIR, confined.ErrSymlink, confined.ErrNotRegular, confined.ErrOnlineOnly, confined.ErrOutsideRoot,
	} {
		if errors.Is(err, expected) {
			return nil
		}
	}
	return err
}

func sortedKeys[V any](values map[string]V) []string {
	keys := make([]string, 0, len(values))
	for key := range values {
		keys = append(keys, key)
	}
	slices.Sort(keys)
	return keys
}
