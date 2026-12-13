package server

import (
	"context"
	"path/filepath"
	"sort"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/dataless"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/library"
)

const maxCoverageDigestsPerFile = 16

// libraryCoverageLookup returns a bounded, verified coverage lookup callback
// that matches visible local BAM/CRAM library files against succeeded whole-file
// coverage jobs in ws.nativeJobs, preserving pre-cutover Python parity.
func (s *Server) libraryCoverageLookup(ws workspaceSnapshot) library.CoverageLookupFunc {
	if ws.nativeJobs == nil {
		return nil
	}
	return func(
		ctx context.Context,
		targets []library.CoverageFileTarget,
		fingerprint func(path string, stamp library.FileStamp) string,
	) map[string]*library.CoverageSummary {
		if len(targets) == 0 || ctx.Err() != nil {
			return nil
		}
		receipts := ws.nativeJobs.WholeFileCoverageReceipts()
		if len(receipts) == 0 {
			return nil
		}

		targetsByPath := make(map[string]library.CoverageFileTarget, len(targets))
		for _, t := range targets {
			targetsByPath[normalizedComparePath(t.Path)] = t
		}

		// Match receipts to visible targets by canonical path + size + mtime.
		matchedByFile := make(map[string][]jobs.CoverageReceipt)
		for i := range receipts {
			if ctx.Err() != nil {
				return nil
			}
			r := receipts[i]
			if !isLocalAbsolutePath(r.InputPath) || !isLocalAbsolutePath(r.RequestedInput) {
				continue
			}
			if r.CanonicalPath != "" && !isLocalAbsolutePath(r.CanonicalPath) {
				continue
			}

			expected := filepath.Clean(r.InputPath)
			if r.CanonicalPath != "" {
				expected = filepath.Clean(r.CanonicalPath)
			}

			target, ok := targetsByPath[normalizedComparePath(expected)]
			if !ok && r.CanonicalPath == "" {
				if resolved, rok := resolveLocalCanonicalPathNoRecall(expected); rok {
					target, ok = targetsByPath[normalizedComparePath(resolved)]
				}
			}
			if !ok {
				continue
			}

			if r.SizeBytes != target.Stamp.Size || !matchesRecordedMtime(target.Stamp.MtimeNs, r.MtimeNs, true) {
				continue
			}
			if !pathMatchesCanonicalTarget(r.InputPath, target.Path) ||
				!pathMatchesCanonicalTarget(r.RequestedInput, target.Path) {
				continue
			}

			matchedByFile[target.FileID] = append(matchedByFile[target.FileID], r)
		}
		if len(matchedByFile) == 0 {
			return nil
		}

		targetsByID := make(map[string]library.CoverageFileTarget, len(matchedByFile))
		for _, t := range targets {
			if _, has := matchedByFile[t.FileID]; has {
				targetsByID[t.FileID] = t
			}
		}

		out := make(map[string]*library.CoverageSummary, len(matchedByFile))
		for fileID, cands := range matchedByFile {
			if ctx.Err() != nil {
				return out
			}
			sort.Slice(cands, func(i, j int) bool {
				return coverageReceiptNewer(cands[i], cands[j])
			})

			// Keep at most maxCoverageDigestsPerFile distinct digests per file (matching LIMIT 16).
			bestByDigest := make(map[string]jobs.CoverageReceipt, min(len(cands), maxCoverageDigestsPerFile))
			for _, cand := range cands {
				if _, exists := bestByDigest[cand.Fingerprint]; exists {
					continue
				}
				if len(bestByDigest) >= maxCoverageDigestsPerFile {
					break
				}
				bestByDigest[cand.Fingerprint] = cand
			}

			target := targetsByID[fileID]
			fp := fingerprint(target.Path, target.Stamp)
			if fp == "" {
				continue
			}
			best, ok := bestByDigest[fp]
			if !ok {
				continue
			}
			out[fileID] = convertJobCoverageSummary(best.Summary)
		}
		return out
	}
}

func resolveLocalCanonicalPathNoRecall(absPath string) (string, bool) {
	cleaned := filepath.Clean(absPath)
	var (
		resolved string
		evalErr  error
	)
	scopeErr := dataless.WithoutRecall(func() error {
		resolved, evalErr = filepath.EvalSymlinks(cleaned)
		return nil
	})
	if scopeErr != nil || evalErr != nil || resolved == "" {
		return "", false
	}
	return filepath.Clean(resolved), true
}

func pathMatchesCanonicalTarget(candidate, targetCanonical string) bool {
	cleaned := filepath.Clean(candidate)
	if sameCanonicalPath(cleaned, targetCanonical) {
		return true
	}
	resolved, ok := resolveLocalCanonicalPathNoRecall(cleaned)
	return ok && sameCanonicalPath(resolved, targetCanonical)
}

func coverageReceiptNewer(a, b jobs.CoverageReceipt) bool {
	if a.Finished != b.Finished {
		return a.Finished > b.Finished
	}
	if a.Summary.Sampled != b.Summary.Sampled {
		return !a.Summary.Sampled
	}
	if a.Pending != b.Pending {
		return a.Pending
	}
	if a.RecordMtime != b.RecordMtime {
		return a.RecordMtime > b.RecordMtime
	}
	return a.JobID > b.JobID
}

func convertJobCoverageSummary(src jobs.CoverageSummary) *library.CoverageSummary {
	chroms := make([]library.CoverageChromosome, len(src.Chromosomes))
	for i, row := range src.Chromosomes {
		item := library.CoverageChromosome{Name: row.Name}
		if row.Depth != nil {
			v := *row.Depth
			item.Depth = &v
		}
		if row.BreadthPct != nil {
			v := *row.BreadthPct
			item.BreadthPct = &v
		}
		chroms[i] = item
	}
	out := &library.CoverageSummary{
		JobID:         src.JobID,
		Scope:         src.Scope,
		Region:        src.Region,
		Sampled:       src.Sampled,
		DepthMethod:   src.DepthMethod,
		BreadthMethod: src.BreadthMethod,
		Chromosomes:   chroms,
	}
	if src.NGapsExcluded != nil {
		v := *src.NGapsExcluded
		out.NGapsExcluded = &v
	}
	if src.MeanDepth != nil {
		v := *src.MeanDepth
		out.MeanDepth = &v
	}
	if src.MappedPct != nil {
		v := *src.MappedPct
		out.MappedPct = &v
	}
	if src.ReadLength != nil {
		v := *src.ReadLength
		out.ReadLength = &v
	}
	if src.Paired != nil {
		v := *src.Paired
		out.Paired = &v
	}
	return out
}
