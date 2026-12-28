package server

import (
	"io/fs"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"testing"
)

// TestDaemonCommentsDoNotReferenceNonexistentSources enforces SRV-10: non-test Go
// files in daemon/ must not contain stale parity comments pointing at removed
// Python or TypeScript/Node source files.
func TestDaemonCommentsDoNotReferenceNonexistentSources(t *testing.T) {
	// go test runs from the package directory. Compiler-recorded paths
	// can be trimmed, so resolve the repository from the working directory.
	repoRoot := filepath.Join("..", "..", "..")
	daemonRoot := filepath.Join(repoRoot, "daemon")

	// Index existing .py, .ts, .mjs basenames under src/, scripts/, tests/, and gui/.
	existingBasenames := map[string]bool{}
	for _, dir := range []string{"src", "scripts", "tests", "gui"} {
		base := filepath.Join(repoRoot, dir)
		_ = filepath.WalkDir(base, func(path string, d fs.DirEntry, err error) error {
			if err != nil {
				return nil
			}
			if d.IsDir() {
				name := d.Name()
				if name == "node_modules" || name == ".git" || name == "dist" || name == "__pycache__" {
					return filepath.SkipDir
				}
				return nil
			}
			ext := filepath.Ext(d.Name())
			if ext == ".py" || ext == ".ts" || ext == ".mjs" {
				existingBasenames[d.Name()] = true
			}
			return nil
		})
	}

	refRe := regexp.MustCompile(`((?:src/wgsextract_cli/[\w/.-]+|gui/[\w/.-]+|[\w.-]+)\.(?:py|ts|mjs))(?:\b|$)`)
	ignore := map[string]bool{
		"www.py": true, // URL fragment in https://www.python.org/
	}

	var stale []string
	err := filepath.WalkDir(daemonRoot, func(path string, d fs.DirEntry, err error) error {
		if err != nil {
			return err
		}
		if d.IsDir() || !strings.HasSuffix(d.Name(), ".go") || strings.HasSuffix(d.Name(), "_test.go") {
			return nil
		}
		raw, rerr := os.ReadFile(path)
		if rerr != nil {
			return rerr
		}
		relPath, _ := filepath.Rel(repoRoot, path)
		for idx, line := range strings.Split(string(raw), "\n") {
			pos := strings.Index(line, "//")
			if pos < 0 {
				continue
			}
			comment := line[pos:]
			for _, m := range refRe.FindAllStringSubmatch(comment, -1) {
				ref := m[1]
				if ignore[ref] {
					continue
				}
				if strings.Contains(ref, "/") {
					cand := filepath.Join(repoRoot, filepath.FromSlash(ref))
					if _, serr := os.Stat(cand); serr == nil {
						continue
					}
					if !strings.HasPrefix(ref, "src/") && !strings.HasPrefix(ref, "gui/") {
						if _, serr := os.Stat(filepath.Join(repoRoot, "src", "wgsextract_cli", filepath.FromSlash(ref))); serr == nil {
							continue
						}
					}
					stale = append(stale, filepath.ToSlash(relPath)+":"+itoa(idx+1)+" -> "+ref)
					continue
				}
				if !existingBasenames[ref] {
					stale = append(stale, filepath.ToSlash(relPath)+":"+itoa(idx+1)+" -> "+ref)
				}
			}
		}
		return nil
	})
	if err != nil {
		t.Fatalf("walk daemon/: %v", err)
	}
	if len(stale) > 0 {
		t.Fatalf("found %d stale comment reference(s) to nonexistent sources:\n%s", len(stale), strings.Join(stale, "\n"))
	}
}

func itoa(n int) string {
	if n == 0 {
		return "0"
	}
	var buf [20]byte
	i := len(buf)
	for n > 0 {
		i--
		buf[i] = byte('0' + n%10)
		n /= 10
	}
	return string(buf[i:])
}
