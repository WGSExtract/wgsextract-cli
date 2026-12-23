package library

import (
	"context"
	"encoding/json"
	"os"
	"path/filepath"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
)

func markVCFCovered(source *LibraryFile, copyID string) {
	source.CompressedCopyID = copyID
	source.Readiness.IndexBlocker = ""
	source.Readiness.QuickCompress = false
	source.Readiness.QuickSort = false
	source.Readiness.Repairs = nil
}

// Only the winning lineage record may establish coverage. In particular, a
// missing fingerprint on that record must not revive an older successful sort.
func verifiedSortedVCFCopy(
	ctx context.Context,
	res LineageResult,
	src, out *LibraryFile,
	stamps map[string]FileStamp,
	roots []string,
	onlineOnly func(context.Context, string) (bool, error),
) bool {
	if !res.CompleteSources || len(res.SourcePaths) != 1 || res.SortInputFingerprint == "" || res.SortOutputFingerprint == "" {
		return false
	}
	if src.CompressedCopyID != "" || src.OnlineOnly || src.withholdRemote ||
		src.Readiness == nil || !src.Readiness.PlainVCF || src.Readiness.VariantProblem != "" {
		return false
	}
	if out.Status != StatusReady || out.OnlineOnly || out.withholdRemote || (out.Kind != KindVCF && out.Kind != KindGVCF) ||
		out.Readiness == nil || out.Readiness.Index != "present" || out.Readiness.VariantProblem != "" ||
		PathKey(out.Location) != PathKey(vcfSortDestination(src.Location)) {
		return false
	}
	parent, err := sortedVCFParent(src.Location, roots)
	if err != nil {
		return false
	}
	defer parent.Close()
	matches := func(file *LibraryFile, expected string) bool {
		stamp := stamps[file.ID]
		// Above this limit wgse-fp1 samples only three regions.
		if ctx.Err() != nil || stamp.Size <= 0 || stamp.Size > fullFingerprintMax {
			return false
		}
		fp, err := ComputeFingerprint(parent, filepath.Base(file.Location))
		return err == nil && fp == expected
	}
	if !matches(src, res.SortInputFingerprint) || !matches(out, res.SortOutputFingerprint) {
		return false
	}
	index, _ := freshVCFIndex(parent, out.Location, stamps[out.ID])
	if index == "" {
		return false
	}
	if onlineOnly != nil {
		if offline, err := onlineOnly(ctx, index); err != nil || offline {
			return false
		}
	}
	return ctx.Err() == nil && regularVCFStamp(parent, src.Location) == stamps[src.ID] &&
		regularVCFStamp(parent, out.Location) == stamps[out.ID]
}

// Matches server/preflight_readiness.py:SORTED_COPY_TOO_LARGE.
const sortedVCFCopyTooLargeMessage = "This file or its sorted copy is larger than 3 MiB. The sorted copy can't be checked for changes, so it isn't counted as covering this file."

func sortedVCFCopySizeBlocker(source string, roots []string) string {
	parent, err := sortedVCFParent(source, roots)
	if err != nil {
		return ""
	}
	defer parent.Close()
	srcStamp := regularVCFStamp(parent, source)
	copyStamp := regularVCFStamp(parent, vcfSortDestination(source))
	if srcStamp.Size > 0 && copyStamp.Size > 0 &&
		(srcStamp.Size > fullFingerprintMax || copyStamp.Size > fullFingerprintMax) {
		return sortedVCFCopyTooLargeMessage
	}
	return ""
}

func sortedVCFParent(source string, roots []string) (*os.File, error) {
	root, parts, ok := findAllowedRootForPath(roots, source)
	if !ok {
		return nil, confined.ErrOutsideRoot
	}
	return openDirPartsNoFollow(root, parts[:len(parts)-1])
}

func regularVCFStamp(parent *os.File, path string) FileStamp {
	meta, err := confined.StatChildNoFollow(parent, filepath.Base(path))
	if err != nil || meta.IsSymlink || !meta.IsRegular || meta.IsOnlineOnly {
		return FileStamp{}
	}
	return stampFromMeta(meta)
}

func freshVCFIndex(parent *os.File, dest string, copyStamp FileStamp) (string, FileStamp) {
	for _, path := range vcfCopyCompanions(dest) {
		stamp := regularVCFStamp(parent, path)
		if stamp != (FileStamp{}) && stamp.MtimeNs >= copyStamp.MtimeNs {
			return path, stamp
		}
	}
	return "", FileStamp{}
}

// SortedVCFStamps binds one native coverage decision to the files the Python
// estimate will see. Never send an inventory or ask Python to interpret jobs.
func (s *Service) SortedVCFStamps(ctx context.Context, source string, allowed []string, opts SnapshotOptions) map[string][5]json.Number {
	if !hasVCFSortSuffix(source) || !filepath.IsAbs(source) || source != filepath.Clean(source) || IsNetworkPath(source) {
		return nil
	}
	if allowed != nil {
		if _, _, ok := findAllowedRootForPath(normalizeConfiguredRoots(allowed), source); !ok {
			return nil
		}
	}
	parent, err := sortedVCFParent(source, normalizeConfiguredRoots(s.AllowedRoots()))
	if err != nil {
		return nil
	}
	defer parent.Close()
	dest := vcfSortDestination(source)
	copyStamp := regularVCFStamp(parent, dest)
	if copyStamp.Size <= 0 || copyStamp.Size > fullFingerprintMax {
		return nil
	}
	srcStamp := regularVCFStamp(parent, source)
	index, idxStamp := freshVCFIndex(parent, dest, copyStamp)
	if index == "" || srcStamp.Size <= 0 || srcStamp.Size > fullFingerprintMax {
		return nil
	}
	full, err := s.Snapshot(ctx, opts)
	if err != nil {
		return nil
	}
	sourceKey, destKey := PathKey(source), PathKey(dest)
	covered := func(files []LibraryFile) bool {
		var copyID, coveredBy string
		for i := range files {
			f := &files[i]
			switch PathKey(f.Location) {
			case sourceKey:
				if f.Generation == FileGeneration(f.ID, srcStamp) {
					coveredBy = f.CompressedCopyID
				}
			case destKey:
				if f.Generation == FileGeneration(f.ID, copyStamp) {
					copyID = f.ID
				}
			}
		}
		return copyID != "" && coveredBy == copyID
	}
	result := make(map[string][5]json.Number, 3)
	for path, stamp := range map[string]FileStamp{source: srcStamp, dest: copyStamp, index: idxStamp} {
		tuple, ok := stamp.PythonIdentityTuple()
		if !ok {
			return nil
		}
		result[path] = tuple
	}
	for _, person := range full.People {
		if covered(person.Files) {
			return result
		}
	}
	if covered(full.Unassigned) {
		return result
	}
	return nil
}
