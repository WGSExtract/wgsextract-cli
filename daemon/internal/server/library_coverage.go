package server

import (
	"context"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/library"
)

const maxCoverageDigestsPerFile = 16

// libraryCoverageLookup returns a bounded, verified coverage lookup callback
// that matches visible local BAM/CRAM library files against succeeded whole-file
// coverage jobs in ws.nativeJobs without touching the filesystem for unmatched
// historical receipt paths and without cloning unrelated summaries.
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

		queryTargets := make([]jobs.CoverageQueryTarget, 0, len(targets))
		targetsByID := make(map[string]library.CoverageFileTarget, len(targets))
		for _, t := range targets {
			targetsByID[t.FileID] = t
			queryTargets = append(queryTargets, jobs.CoverageQueryTarget{
				Key:       t.FileID,
				Path:      t.Path,
				Aliases:   t.Aliases,
				SizeBytes: t.Stamp.Size,
				MtimeNs:   t.Stamp.MtimeNs,
			})
		}

		mtimeMatch := func(fileMtimeNs, receiptMtimeNs int64) bool {
			return matchesRecordedMtime(fileMtimeNs, receiptMtimeNs, true)
		}
		candidatesByFile := ws.nativeJobs.MatchWholeFileCoverageCandidates(
			queryTargets,
			mtimeMatch,
			maxCoverageDigestsPerFile,
		)
		if len(candidatesByFile) == 0 || ctx.Err() != nil {
			return nil
		}

		winningJobByFile := make(map[string]string, len(candidatesByFile))
		winningJobIDs := make([]string, 0, len(candidatesByFile))
		for fileID, cands := range candidatesByFile {
			if ctx.Err() != nil {
				return nil
			}
			target := targetsByID[fileID]
			fp := fingerprint(target.Path, target.Stamp)
			if fp == "" || ctx.Err() != nil {
				continue
			}
			for _, cand := range cands {
				if cand.Fingerprint == fp {
					winningJobByFile[fileID] = cand.JobID
					winningJobIDs = append(winningJobIDs, cand.JobID)
					break
				}
			}
		}
		if len(winningJobIDs) == 0 || ctx.Err() != nil {
			return nil
		}

		summariesByJob := ws.nativeJobs.WholeFileCoverageSummaries(winningJobIDs)
		if len(summariesByJob) == 0 || ctx.Err() != nil {
			return nil
		}

		out := make(map[string]*library.CoverageSummary, len(winningJobByFile))
		for fileID, jobID := range winningJobByFile {
			summary, ok := summariesByJob[jobID]
			if !ok {
				continue
			}
			out[fileID] = convertJobCoverageSummary(summary)
		}
		return out
	}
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
