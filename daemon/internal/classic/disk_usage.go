package classic

import (
	"fmt"
	"io"
	"math"
	"math/big"
	"os"
	"path/filepath"
	"runtime"
	"strings"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/dataless"
)

const (
	maxDiskWalkDepth   = 64
	maxDiskWalkEntries = 1_000_000
	diskWalkBatchSize  = 256
)

// DiskUsageOptions configures RecursiveDirectoryBytes.
type DiskUsageOptions struct {
	ExcludePaths []string
	SeenInodes   map[string]struct{}
	MaxDepth     int
	MaxEntries   int
}

func isUnsafeFSPath(p string) bool {
	if p == "" || strings.ContainsRune(p, 0) {
		return true
	}
	if runtime.GOOS == "windows" && len(p) >= 2 && (p[0] == '\\' || p[0] == '/') && (p[1] == '\\' || p[1] == '/') {
		return true
	}
	return false
}

// CanonicalPath resolves target via EvalSymlinks, falling back to filepath.Abs
// when the target does not exist, matching disk-usage.mjs.
func CanonicalPath(target string) string {
	if isUnsafeFSPath(target) {
		return ""
	}
	resolved, err := filepath.Abs(target)
	if err != nil {
		return target
	}
	var canonical string
	if err := dataless.WithoutRecall(func() error {
		c, evalErr := filepath.EvalSymlinks(resolved)
		if evalErr == nil {
			canonical = c
		}
		return nil
	}); err != nil {
		return ""
	}
	if canonical != "" {
		return canonical
	}
	return resolved
}

// PathKey returns a normalized comparison key for target (lowercased on Windows).
func PathKey(target string) string {
	resolved, err := filepath.Abs(target)
	if err != nil {
		resolved = target
	}
	if runtime.GOOS == "windows" {
		return strings.ToLower(resolved)
	}
	return resolved
}

// PathContains reports whether candidate is equal to or inside parent.
func PathContains(parent, candidate string) bool {
	if parent == "" || candidate == "" {
		return false
	}
	rel, err := filepath.Rel(PathKey(parent), PathKey(candidate))
	if err != nil {
		return false
	}
	if rel == "." || rel == "" {
		return true
	}
	sep := string(filepath.Separator)
	return rel != ".." && !strings.HasPrefix(rel, ".."+sep) && !filepath.IsAbs(rel)
}

func anyPathContains(parents []string, candidate string) bool {
	for _, skip := range parents {
		if PathContains(skip, candidate) {
			return true
		}
	}
	return false
}

func countMetaSize(meta confined.FileMeta, seenInodes map[string]struct{}) int64 {
	if !meta.IsRegular || meta.Size <= 0 {
		return 0
	}
	if meta.Nlink > 1 && meta.Ino != 0 {
		key := fmt.Sprintf("%d:%d", meta.Dev, meta.Ino)
		if _, exists := seenInodes[key]; exists {
			return 0
		}
		seenInodes[key] = struct{}{}
	}
	return meta.Size
}

// RecursiveDirectoryBytes sums regular-file bytes under rootPath, matching
// gui/examples/WGSExtract/transforms/disk-usage.mjs:
//   - follows a symlinked root directory itself (via CanonicalPath)
//   - uses handle-relative O_NOFOLLOW/OBJ_DONT_REPARSE traversal so descendant symlinks
//     (including directories replaced by symlinks mid-walk) can never be traversed
//   - reads directory entries in bounded batches before allocating
//   - excludes canonical ExcludePaths
//   - deduplicates hardlinks via (dev, ino) when nlink > 1 across Unix and Windows
//   - runs under dataless.WithoutRecall so cloud files are never recalled
//   - enforces bounded walk depth and visited entry count
func RecursiveDirectoryBytes(rootPath string, opts *DiskUsageOptions) int64 {
	if isUnsafeFSPath(rootPath) {
		return 0
	}
	var (
		excludeRaw []string
		seenInodes map[string]struct{}
		maxDepth   = maxDiskWalkDepth
		maxEntries = maxDiskWalkEntries
	)
	if opts != nil {
		excludeRaw = opts.ExcludePaths
		seenInodes = opts.SeenInodes
		if opts.MaxDepth > 0 {
			maxDepth = opts.MaxDepth
		}
		if opts.MaxEntries > 0 {
			maxEntries = opts.MaxEntries
		}
	}
	if seenInodes == nil {
		seenInodes = make(map[string]struct{})
	}

	resolvedRoot := CanonicalPath(rootPath)
	if resolvedRoot == "" {
		return 0
	}
	excluded := make([]string, 0, len(excludeRaw))
	for _, entry := range excludeRaw {
		if entry == "" || isUnsafeFSPath(entry) {
			continue
		}
		if canon := CanonicalPath(entry); canon != "" {
			excluded = append(excluded, canon)
		}
	}
	if anyPathContains(excluded, resolvedRoot) {
		return 0
	}

	var total int64
	if err := dataless.WithoutRecall(func() error {
		rootDir, err := confined.OpenDirNoFollow(resolvedRoot)
		if err != nil {
			// Handle single-file root (resolvedRoot is a regular file, not a directory).
			parentDir := filepath.Dir(resolvedRoot)
			base := filepath.Base(resolvedRoot)
			if parentDir != resolvedRoot && base != "" && base != "." && base != ".." {
				p, perr := confined.OpenDirNoFollow(parentDir)
				if perr == nil {
					defer p.Close()
					if meta, merr := confined.StatChildNoFollow(p, base); merr == nil && meta.IsRegular {
						total = countMetaSize(meta, seenInodes)
					}
				}
			}
			return nil
		}

		type walkFrame struct {
			dir     *os.File
			dirPath string
			depth   int
			pending []os.DirEntry
			idx     int
		}

		stack := []walkFrame{{dir: rootDir, dirPath: resolvedRoot, depth: 0}}
		defer func() {
			for i := range stack {
				if stack[i].dir != nil {
					_ = stack[i].dir.Close()
				}
			}
		}()

		visited := 0
		for len(stack) > 0 && visited < maxEntries {
			top := &stack[len(stack)-1]
			if top.idx >= len(top.pending) {
				remaining := maxEntries - visited
				if remaining <= 0 {
					break
				}
				batch := diskWalkBatchSize
				if remaining < batch {
					batch = remaining
				}
				entries, rerr := top.dir.ReadDir(batch)
				if len(entries) == 0 {
					_ = top.dir.Close()
					top.dir = nil
					stack = stack[:len(stack)-1]
					_ = rerr
					continue
				}
				top.pending = entries
				top.idx = 0
				if rerr != nil && rerr != io.EOF {
					// Process what we received, next iteration will terminate cleanly.
				}
			}

			entry := top.pending[top.idx]
			top.idx++
			visited++

			if entry.Type()&os.ModeSymlink != 0 {
				continue
			}
			name := entry.Name()
			childPath := filepath.Join(top.dirPath, name)
			if anyPathContains(excluded, childPath) {
				continue
			}

			meta, merr := confined.StatChildNoFollow(top.dir, name)
			if merr != nil || meta.IsSymlink {
				continue
			}
			if meta.IsDir {
				if top.depth < maxDepth {
					childDir, oerr := confined.OpenChildDirNoFollow(top.dir, name)
					if oerr != nil {
						continue
					}
					stack = append(stack, walkFrame{
						dir:     childDir,
						dirPath: childPath,
						depth:   top.depth + 1,
					})
				}
			} else if meta.IsRegular {
				total += countMetaSize(meta, seenInodes)
			}
		}
		return nil
	}); err != nil {
		return 0
	}
	return total
}

// FormatDiskBytes formats binary byte sizes (e.g. "0 B", "412.3 MB", "2.5 GB", "1.25 TB"),
// matching formatDiskBytes in gui/examples/WGSExtract/transforms/disk-usage.mjs.
func FormatDiskBytes(bytes float64, showZero bool) string {
	if math.IsNaN(bytes) || math.IsInf(bytes, 0) || bytes < 0 {
		return ""
	}
	if bytes == 0 {
		if showZero {
			return "0 B"
		}
		return ""
	}
	const (
		kb = 1024.0
		mb = 1024.0 * 1024.0
		gb = 1024.0 * 1024.0 * 1024.0
		tb = 1024.0 * 1024.0 * 1024.0 * 1024.0
	)
	switch {
	case bytes >= tb:
		return formatFixed(bytes/tb, 2) + " TB"
	case bytes >= gb:
		return formatFixed(bytes/gb, 1) + " GB"
	case bytes >= mb:
		return formatFixed(bytes/mb, 1) + " MB"
	case bytes >= kb:
		return formatFixed(bytes/kb, 1) + " KB"
	default:
		return fmt.Sprintf("%.0f B", math.Round(bytes))
	}
}

// formatFixed matches ECMA-262 Number.prototype.toFixed(digits) for non-negative finite float64 values:
// it evaluates the exact rational value of the IEEE-754 double and rounds half away from zero.
func formatFixed(v float64, digits int) string {
	if math.IsNaN(v) || math.IsInf(v, 0) {
		return fmt.Sprintf("%.*f", max(0, digits), v)
	}
	if digits < 0 {
		digits = 0
	}
	r := new(big.Rat).SetFloat64(v)
	if r == nil {
		return fmt.Sprintf("%.*f", digits, v)
	}
	neg := r.Sign() < 0
	if neg {
		r.Neg(r)
	}

	scale := new(big.Int).Exp(big.NewInt(10), big.NewInt(int64(digits)), nil)
	num := new(big.Int).Mul(r.Num(), scale)
	den := r.Denom()

	q, rem := new(big.Int).QuoRem(num, den, new(big.Int))
	// Exact half-away-from-zero: 2*rem >= den -> round up.
	twiceRem := new(big.Int).Lsh(rem, 1)
	if twiceRem.Cmp(den) >= 0 {
		q.Add(q, big.NewInt(1))
	}

	s := q.String()
	prefix := ""
	if neg && q.Sign() > 0 {
		prefix = "-"
	}
	if digits == 0 {
		return prefix + s
	}
	if len(s) <= digits {
		s = strings.Repeat("0", digits-len(s)+1) + s
	}
	split := len(s) - digits
	return prefix + s[:split] + "." + s[split:]
}
