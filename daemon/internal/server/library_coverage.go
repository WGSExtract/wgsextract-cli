package server

import (
	"context"
	"encoding/json"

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
			inode, hasInode := t.Stamp.PythonInode()
			queryTargets = append(queryTargets, jobs.CoverageQueryTarget{
				Key:              t.FileID,
				Path:             t.Path,
				Aliases:          t.Aliases,
				SizeBytes:        t.Stamp.Size,
				MtimeNs:          t.Stamp.MtimeNs,
				CtimeNs:          t.Stamp.PythonTuple()[4],
				Device:           t.Stamp.Dev,
				Inode:            inode,
				HasStampIdentity: hasInode,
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
	if src.SexEvidence != nil {
		out.SexEvidence = convertJobSexEvidence(*src.SexEvidence)
	}
	return out
}

func convertJobSexEvidence(src jobs.SexEvidence) *library.LibrarySex {
	return &library.LibrarySex{
		Value:      src.Value,
		Method:     src.Method,
		Confidence: src.Confidence,
		Declared:   src.Declared,
	}
}

// librarySexLookup returns a bounded, verified observed-sex lookup callback
// that matches visible local library files against succeeded library/facts/detect-sex
// and detailed microarray/identify jobs in ws.nativeJobs without writing to input folders.
func (s *Server) librarySexLookup(ws workspaceSnapshot) library.SexLookupFunc {
	if ws.nativeJobs == nil {
		return nil
	}
	return func(
		ctx context.Context,
		targets []library.CoverageFileTarget,
		fingerprint func(path string, stamp library.FileStamp) string,
	) map[string]*library.LibrarySex {
		if len(targets) == 0 || ctx.Err() != nil {
			return nil
		}

		queryTargets := make([]jobs.CoverageQueryTarget, 0, len(targets))
		targetsByID := make(map[string]library.CoverageFileTarget, len(targets))
		for _, t := range targets {
			targetsByID[t.FileID] = t
			inode, hasInode := t.Stamp.PythonInode()
			queryTargets = append(queryTargets, jobs.CoverageQueryTarget{
				Key:              t.FileID,
				Path:             t.Path,
				Aliases:          t.Aliases,
				SizeBytes:        t.Stamp.Size,
				MtimeNs:          t.Stamp.MtimeNs,
				CtimeNs:          t.Stamp.PythonTuple()[4],
				Device:           t.Stamp.Dev,
				Inode:            inode,
				HasStampIdentity: hasInode,
			})
		}

		mtimeMatch := func(fileMtimeNs, receiptMtimeNs int64) bool {
			return matchesRecordedMtime(fileMtimeNs, receiptMtimeNs, true)
		}
		candidatesByFile := ws.nativeJobs.MatchSexCandidates(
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
				if cand.InputSignature != nil && cand.Fingerprint == fp && cand.InputSignature.Fingerprint == fp {
					winningJobByFile[fileID] = cand.JobID
					winningJobIDs = append(winningJobIDs, cand.JobID)
					break
				}
			}
		}
		if len(winningJobIDs) == 0 || ctx.Err() != nil {
			return nil
		}

		evidencesByJob := ws.nativeJobs.SexEvidences(winningJobIDs)
		if len(evidencesByJob) == 0 || ctx.Err() != nil {
			return nil
		}

		out := make(map[string]*library.LibrarySex, len(winningJobByFile))
		for fileID, jobID := range winningJobByFile {
			ev, ok := evidencesByJob[jobID]
			if !ok {
				continue
			}
			out[fileID] = convertJobSexEvidence(ev)
		}
		return out
	}
}

func (s *Server) libraryLineageLookup(ws workspaceSnapshot) library.LineageLookupFunc {
	if ws.nativeJobs == nil {
		return nil
	}
	return func(ctx context.Context) []library.LineageResult {
		if ctx.Err() != nil {
			return nil
		}
		details := ws.nativeJobs.Details("succeeded", false)
		if len(details) == 0 {
			return nil
		}
		var out []library.LineageResult
		for _, item := range details {
			if ctx.Err() != nil {
				return out
			}
			snap, err := ws.nativeJobs.Get(item.ID)
			if err != nil || snap == nil {
				continue
			}
			job := snap.Record()
			if job == nil || job.Result == nil {
				continue
			}
			rawOutputs, _ := job.Result["outputs"].([]any)
			if len(rawOutputs) == 0 {
				continue
			}
			var defaultSources []string
			var sortInput, sortInputFingerprint string
			inputPathSet := make(map[string]struct{})
			rawInputs, hasInputs := job.Result["inputs"].([]any)
			if hasInputs && len(rawInputs) > 0 {
				for _, inItem := range rawInputs {
					m, ok := inItem.(map[string]any)
					if !ok {
						continue
					}
					p, _ := m["path"].(string)
					if p == "" {
						continue
					}
					if job.Op == "vcf/sort" && len(rawInputs) == 1 {
						sortInput = p
						sortInputFingerprint, _ = m["fingerprint"].(string)
					}
					defaultSources = append(defaultSources, p)
					inputPathSet[library.PathKey(p)] = struct{}{}
				}
			} else if inp, ok := job.Params["input"].(string); ok && inp != "" {
				defaultSources = append(defaultSources, inp)
				inputPathSet[library.PathKey(inp)] = struct{}{}
			}
			finished := ""
			if job.Finished != nil {
				finished = *job.Finished
			}
			for _, outItem := range rawOutputs {
				m, ok := outItem.(map[string]any)
				if !ok {
					continue
				}
				artPath, _ := m["path"].(string)
				if artPath == "" {
					continue
				}
				if _, inPlace := inputPathSet[library.PathKey(artPath)]; inPlace {
					continue
				}
				var sourcePaths []string
				completeSources := false
				if art, ok := m["artifact"].(map[string]any); ok {
					if retained, ok := art["retained"].(bool); ok && !retained {
						continue
					}
					if rawEdges, ok := art["sources"].([]any); ok && len(rawEdges) > 0 {
						retainedCount := 0
						for _, e := range rawEdges {
							em, ok := e.(map[string]any)
							if !ok {
								continue
							}
							if r, ok := em["retained"].(bool); ok && !r {
								continue
							}
							retainedCount++
							if ep, _ := em["path"].(string); ep != "" {
								sourcePaths = append(sourcePaths, ep)
							}
						}
						completeSources = retainedCount > 0 && len(sourcePaths) == retainedCount
					} else {
						sourcePaths = defaultSources
						completeSources = len(defaultSources) > 0
					}
				} else {
					sourcePaths = defaultSources
					completeSources = hasInputs && len(defaultSources) == len(rawInputs)
				}
				var artSize *int64
				for _, szKey := range []string{"size_bytes", "size"} {
					if rawSz, hasSz := m[szKey]; hasSz && rawSz != nil {
						switch v := rawSz.(type) {
						case float64:
							iv := int64(v)
							artSize = &iv
						case int64:
							iv := v
							artSize = &iv
						case int:
							iv := int64(v)
							artSize = &iv
						case json.Number:
							if iv, err := v.Int64(); err == nil {
								artSize = &iv
							} else if fv, err := v.Float64(); err == nil {
								iv := int64(fv)
								artSize = &iv
							}
						}
						break
					}
				}
				res := library.LineageResult{
					JobID:           job.ID,
					Op:              job.Op,
					Finished:        finished,
					FinishedNs:      job.FinishedNs,
					FinishedSeq:     job.FinishedSeq,
					OutputPath:      artPath,
					OutputSize:      artSize,
					SourcePaths:     sourcePaths,
					CompleteSources: completeSources,
				}
				if sortInputFingerprint != "" && len(sourcePaths) == 1 && library.PathKey(sourcePaths[0]) == library.PathKey(sortInput) {
					res.SortInputFingerprint = sortInputFingerprint
					res.SortOutputFingerprint, _ = m["fingerprint"].(string)
				}
				out = append(out, res)
			}
		}
		return out
	}
}
