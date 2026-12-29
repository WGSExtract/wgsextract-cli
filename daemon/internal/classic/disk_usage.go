package classic

import (
	"context"
	"errors"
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
	// HardlinkSizes receives the unique hardlinks included in this walk's total.
	HardlinkSizes           map[string]int64
	RequireCompleteIdentity bool
	MaxDepth                int
	MaxEntries              int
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
	if id, ok := meta.CompleteID(); meta.Nlink > 1 && ok && (id.Ino != 0 || id.Ino128 != "") {
		key := fmt.Sprintf("%d:%s", id.Dev, meta.FileIDText())
		if _, exists := seenInodes[key]; exists {
			return 0
		}
		seenInodes[key] = struct{}{}
	}
	return meta.Size
}

func countBridgeMetaSize(meta confined.FileMeta, seen map[string]struct{}, requireComplete bool) (int64, error) {
	if requireComplete && meta.IsRegular && meta.Nlink > 1 {
		if _, ok := meta.CompleteID(); !ok {
			return 0, confined.ErrUnknownIdentity
		}
	}
	return countMetaSize(meta, seen), nil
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
	walk := diskUsageWalk{ctx: context.Background()}
	return walk.directoryBytes(rootPath, opts, false)
}

// MeasureDirectoryBytes returns complete native totals and the full identities of
// hardlinks counted, for the offline Node bridge. Missing roots count as zero;
// partial walks and unavailable hardlink identities are errors, not cacheable totals.
func MeasureDirectoryBytes(root string, excludes []string) (int64, map[string]int64, error) {
	links := make(map[string]int64)
	walk := diskUsageWalk{ctx: context.Background()}
	bytes := walk.directoryBytes(root, &DiskUsageOptions{
		ExcludePaths: excludes, HardlinkSizes: links, RequireCompleteIdentity: true,
	}, true)
	return bytes, links, walk.err
}

// Keep summing after filesystem errors, as Classic does, but let callers that
// cache measurements distinguish partial totals from complete ones.
type diskUsageWalk struct {
	ctx context.Context
	err error
}

func (w *diskUsageWalk) failed(err error) {
	if w.err == nil {
		w.err = err
	}
}

func (w *diskUsageWalk) directoryBytes(rootPath string, opts *DiskUsageOptions, optional bool) int64 {
	if w.ctx.Err() != nil {
		w.failed(w.ctx.Err())
		return 0
	}
	if isUnsafeFSPath(rootPath) {
		w.failed(os.ErrInvalid)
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

	countSize := func(meta confined.FileMeta) int64 {
		size, err := countBridgeMetaSize(meta, seenInodes, opts != nil && opts.RequireCompleteIdentity)
		if err != nil {
			w.failed(err)
			return 0
		}
		if size > 0 && opts != nil && opts.HardlinkSizes != nil {
			if id, ok := meta.CompleteID(); meta.Nlink > 1 && ok && (id.Ino != 0 || id.Ino128 != "") {
				opts.HardlinkSizes[fmt.Sprintf("%d:%s", id.Dev, meta.FileIDText())] = size
			}
		}
		return size
	}

	resolvedRoot := CanonicalPath(rootPath)
	if resolvedRoot == "" {
		w.failed(os.ErrInvalid)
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
						total = countSize(meta)
						return nil
					}
				}
			}
			// A tools list names optional Pixi environments even when not installed.
			if !optional || !errors.Is(err, os.ErrNotExist) {
				w.failed(err)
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
		for len(stack) > 0 {
			if err := w.ctx.Err(); err != nil {
				w.failed(err)
				break
			}
			top := &stack[len(stack)-1]
			if top.idx >= len(top.pending) {
				remaining := maxEntries - visited + 1
				batch := diskWalkBatchSize
				if remaining < batch {
					batch = remaining
				}
				entries, rerr := top.dir.ReadDir(batch)
				if rerr != nil && rerr != io.EOF {
					w.failed(rerr)
				}
				if len(entries) == 0 {
					_ = top.dir.Close()
					top.dir = nil
					stack = stack[:len(stack)-1]
					continue
				}
				top.pending = entries
				top.idx = 0
			}

			if visited == maxEntries {
				w.failed(errors.New("disk walk entry limit reached"))
				break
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
			if merr != nil {
				w.failed(merr)
				continue
			}
			if meta.IsSymlink {
				continue
			}
			if meta.IsDir {
				if top.depth < maxDepth {
					childDir, oerr := confined.OpenChildDirNoFollow(top.dir, name)
					if oerr != nil {
						w.failed(oerr)
						continue
					}
					stack = append(stack, walkFrame{
						dir:     childDir,
						dirPath: childPath,
						depth:   top.depth + 1,
					})
				} else {
					w.failed(errors.New("disk walk depth limit reached"))
				}
			} else if meta.IsRegular {
				total += countSize(meta)
			}
		}
		return nil
	}); err != nil {
		w.failed(err)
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
