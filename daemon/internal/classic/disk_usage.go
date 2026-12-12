package classic

import (
	"fmt"
	"math"
	"os"
	"path/filepath"
	"runtime"
	"strings"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/dataless"
)

const (
	maxDiskWalkDepth   = 64
	maxDiskWalkEntries = 1_000_000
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
	_ = dataless.WithoutRecall(func() error {
		c, evalErr := filepath.EvalSymlinks(resolved)
		if evalErr == nil {
			canonical = c
		}
		return nil
	})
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

// RecursiveDirectoryBytes sums regular-file bytes under rootPath, matching
// gui/examples/WGSExtract/transforms/disk-usage.mjs:
//   - follows a symlinked root directory itself (via CanonicalPath/os.Stat)
//   - skips all descendant symlinks to avoid cycles and escapes
//   - excludes canonical ExcludePaths
//   - deduplicates hardlinks via (dev, ino) when nlink > 1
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
	_ = dataless.WithoutRecall(func() error {
		rootStat, err := os.Stat(resolvedRoot)
		if err != nil {
			return nil
		}
		if rootStat.Mode().IsRegular() {
			total = countInodeSize(rootStat, seenInodes)
			return nil
		}
		if !rootStat.IsDir() {
			return nil
		}

		type walkItem struct {
			dir   string
			depth int
		}
		stack := []walkItem{{dir: resolvedRoot, depth: 0}}
		visited := 0
		for len(stack) > 0 && visited < maxEntries {
			item := stack[len(stack)-1]
			stack = stack[:len(stack)-1]
			entries, err := os.ReadDir(item.dir)
			if err != nil {
				continue
			}
			for _, entry := range entries {
				if visited >= maxEntries {
					break
				}
				visited++
				if entry.Type()&os.ModeSymlink != 0 {
					continue
				}
				child := filepath.Join(item.dir, entry.Name())
				if anyPathContains(excluded, child) {
					continue
				}
				if entry.IsDir() {
					if item.depth < maxDepth {
						stack = append(stack, walkItem{dir: child, depth: item.depth + 1})
					}
				} else if entry.Type().IsRegular() {
					info, err := os.Lstat(child)
					if err != nil || !info.Mode().IsRegular() {
						continue
					}
					total += countInodeSize(info, seenInodes)
				}
			}
		}
		return nil
	})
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

// formatFixed matches JS Number.prototype.toFixed(digits) half-up rounding for non-negative values.
func formatFixed(v float64, digits int) string {
	if digits <= 0 {
		return fmt.Sprintf("%.0f", math.Floor(v+0.5))
	}
	scale := math.Pow10(digits)
	rounded := math.Floor(v*scale+0.5) / scale
	return fmt.Sprintf("%.*f", digits, rounded)
}
