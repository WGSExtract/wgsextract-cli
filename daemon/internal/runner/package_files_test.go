package runner

import (
	"crypto/sha256"
	"encoding/hex"
	"io"
	"io/fs"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"slices"
	"strings"
	"testing"
)

func putFile(t *testing.T, root, name, contents string) {
	t.Helper()
	file := filepath.Join(root, filepath.FromSlash(name))
	if err := os.MkdirAll(filepath.Dir(file), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(file, []byte(contents), 0o644); err != nil {
		t.Fatal(err)
	}
}

func hexDigest(contents string) string {
	sum := sha256.Sum256([]byte(contents))
	return hex.EncodeToString(sum[:])
}

// putPackageList lists files, by path with their contents, as a package with that label does.
func putPackageList(t *testing.T, root, label string, files map[string]string) {
	t.Helper()
	text := "# a comment\n"
	for _, name := range sortedKeys(files) {
		text += hexDigest(files[name]) + "  " + name + "\n"
	}
	putFile(t, root, PackageFilesDir+"/"+label+"-"+hexDigest(text)[:16]+".txt", text)
}

func linkFolder(t *testing.T, link, target string) {
	t.Helper()
	if runtime.GOOS == "windows" {
		if out, err := exec.Command("cmd", "/c", "mklink", "/J", link, target).CombinedOutput(); err != nil {
			t.Fatalf("mklink: %v: %s", err, out)
		}
		return
	}
	if err := os.Symlink(target, link); err != nil {
		t.Fatal(err)
	}
}

func filesUnder(t *testing.T, root string) []string {
	t.Helper()
	names := []string{}
	err := filepath.WalkDir(root, func(file string, entry fs.DirEntry, err error) error {
		if err != nil || file == root {
			return err
		}
		name, rerr := filepath.Rel(root, file)
		if entry.IsDir() {
			name += "/"
		}
		names = append(names, filepath.ToSlash(name))
		return rerr
	})
	if err != nil {
		t.Fatal(err)
	}
	slices.Sort(names)
	return names
}

func TestIssue2999RemovePackageFilesDeletesOnlyWhatPackagesPutThere(t *testing.T) {
	root := filepath.Join(t.TempDir(), "My Apps", "WGSExtract")
	earlier := map[string]string{
		"app/dist/next/assets/index-Aq2mPz0L.js": "old",
		"app/dist/next/part/earlier.js":          "old part",
		"app/dist/next/index.html":               "old page",
		"app/dist/next/assets/changed.js":        "as packaged",
	}
	current := map[string]string{"app/dist/next/index.html": "new page"}
	for name, contents := range earlier {
		putFile(t, root, name, contents)
	}
	putFile(t, root, "app/dist/next/index.html", "new page")
	putFile(t, root, "app/dist/next/assets/changed.js", "the user's change")
	putPackageList(t, root, "1.0.0", earlier)
	putPackageList(t, root, "1.1.0", current)
	// A workspace moved here, and files nobody listed.
	putFile(t, root, "app/dist/MyGenomes/mygenomes/sample.vcf", "genome")
	putFile(t, root, "app/dist/MyGenomes/index.html", "old page")
	putFile(t, root, "app/dist/next/assets/stray.js", "old")
	putFile(t, root, "app/web/notes.txt", "notes")
	putFile(t, root, PackageFilesDir+"/mine.txt", hexDigest("notes")+"  app/web/notes.txt\n")
	if err := os.MkdirAll(filepath.Join(root, "app", "dist", "empty"), 0o755); err != nil {
		t.Fatal(err)
	}

	if err := RemovePackageFiles(root, io.Discard); err != nil {
		t.Fatal(err)
	}

	want := []string{
		"app/", "app/dist/", "app/dist/MyGenomes/", "app/dist/MyGenomes/index.html",
		"app/dist/MyGenomes/mygenomes/", "app/dist/MyGenomes/mygenomes/sample.vcf", "app/dist/empty/",
		"app/dist/next/", "app/dist/next/assets/", "app/dist/next/assets/changed.js",
		"app/dist/next/assets/stray.js", "app/web/", "app/web/notes.txt",
		PackageFilesDir + "/", PackageFilesDir + "/mine.txt",
	}
	if got := filesUnder(t, root); !slices.Equal(got, want) {
		t.Fatalf("left:\n%s\nwant:\n%s", strings.Join(got, "\n"), strings.Join(want, "\n"))
	}
}

func TestIssue2999RemovePackageFilesRemovesEmptiedFolders(t *testing.T) {
	root := t.TempDir()
	files := map[string]string{"app/dist/next/assets/a.js": "a", "node/VERSION": "24"}
	for name, contents := range files {
		putFile(t, root, name, contents)
	}
	putPackageList(t, root, "1.0.0", files)

	if err := RemovePackageFiles(root, io.Discard); err != nil {
		t.Fatal(err)
	}
	if got := filesUnder(t, root); len(got) != 0 {
		t.Fatalf("left %v", got)
	}
}

func TestIssue2999RemovePackageFilesFollowsNoLink(t *testing.T) {
	root, elsewhere := t.TempDir(), t.TempDir()
	putFile(t, elsewhere, "index.html", "page")
	putFile(t, elsewhere, "lists/part.js", "part")
	files := map[string]string{"app/web/index.html": "page", "app/web/lists/part.js": "part", "app/kept.js": "kept"}
	putFile(t, root, "app/kept.js", "kept")
	linkFolder(t, filepath.Join(root, "app", "web"), elsewhere)
	putPackageList(t, root, "1.0.0", files)

	if err := RemovePackageFiles(root, io.Discard); err != nil {
		t.Fatal(err)
	}

	if got, want := filesUnder(t, elsewhere), []string{"index.html", "lists/", "lists/part.js"}; !slices.Equal(got, want) {
		t.Fatalf("behind the link: %v, want %v", got, want)
	}
	if _, err := os.Lstat(filepath.Join(root, "app", "kept.js")); !os.IsNotExist(err) {
		t.Fatalf("a listed file beside the link: %v", err)
	}
}

func TestIssue2999RemovePackageFilesIgnoresUnsafeLists(t *testing.T) {
	parent := t.TempDir()
	root := filepath.Join(parent, "install")
	putFile(t, parent, "outside.txt", "outside")
	putFile(t, root, "app/inside.txt", "inside")
	putPackageList(t, root, "1.0.0", map[string]string{
		"../outside.txt":                          "outside",
		"app/../../outside.txt":                   "outside",
		`..\outside.txt`:                          "outside",
		filepath.ToSlash(parent) + "/outside.txt": "outside",
		"app/inside.txt:stream":                   "inside",
		"app/./inside.txt":                        "inside",
		"app/inside.txt/part.js":                  "inside",
	})
	// Not the contents its name says: not a list a package wrote.
	putFile(t, root, PackageFilesDir+"/2.0.0-0123456789abcdef.txt", hexDigest("inside")+"  app/inside.txt\n")

	if err := RemovePackageFiles(root, io.Discard); err != nil {
		t.Fatal(err)
	}
	for _, file := range []string{filepath.Join(parent, "outside.txt"), filepath.Join(root, "app", "inside.txt")} {
		if _, err := os.Stat(file); err != nil {
			t.Error(err)
		}
	}
}
