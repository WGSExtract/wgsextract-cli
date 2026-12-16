package server

import (
	"context"
	"os"
	"path/filepath"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
)

func TestMatchesWGSEFP1WithExactSubsecondIndexMtime(t *testing.T) {
	t.Parallel()
	base := evalTestDir(t)
	allowedDir := filepath.Join(base, "genomes")
	if err := os.MkdirAll(allowedDir, 0o755); err != nil {
		t.Fatal(err)
	}

	baseSec := time.Date(2026, 4, 15, 12, 0, 0, 0, time.UTC)

	vcfData := []byte("##fileformat=VCFv4.2\n#CHROM\tPOS\nchrY\t100\n")
	vcfPath := filepath.Join(allowedDir, "sample.vcf.gz")
	if err := os.WriteFile(vcfPath, vcfData, 0o644); err != nil {
		t.Fatal(err)
	}
	vcfMtime := baseSec.Add(-5 * time.Second)
	if err := os.Chtimes(vcfPath, vcfMtime, vcfMtime); err != nil {
		t.Fatal(err)
	}
	vcfStat, err := os.Stat(vcfPath)
	if err != nil {
		t.Fatal(err)
	}
	vcfSize := vcfStat.Size()
	vcfMtimeStr := vcfStat.ModTime().UTC().Format(time.RFC3339Nano)

	idxPath := vcfPath + ".tbi"
	if err := os.WriteFile(idxPath, []byte("TBI\x01"), 0o644); err != nil {
		t.Fatal(err)
	}

	existsTrue := true
	record := jobFileRecord{
		Path:          vcfPath,
		CanonicalPath: &vcfPath,
		Index:         idxPath,
		Fingerprint:   testWGSEFP1(t, vcfData),
		Exists:        &existsTrue,
		SizeBytes:     &vcfSize,
		Mtime:         &vcfMtimeStr,
	}

	cases := []struct {
		name      string
		idxMtime  time.Time
		finished  time.Time
		wantMatch bool
	}{
		{
			name:      "whole_second_finished_accepts_same_second_index_mtime",
			idxMtime:  baseSec.Add(350 * time.Millisecond),
			finished:  baseSec,
			wantMatch: true,
		},
		{
			name:      "whole_second_finished_accepts_end_of_same_second_index_mtime",
			idxMtime:  baseSec.Add(999 * time.Millisecond),
			finished:  baseSec,
			wantMatch: true,
		},
		{
			name:      "whole_second_finished_rejects_exact_next_second_index_mtime",
			idxMtime:  baseSec.Add(time.Second),
			finished:  baseSec,
			wantMatch: false,
		},
		{
			name:      "whole_second_finished_rejects_strictly_later_second_index_mtime",
			idxMtime:  baseSec.Add(1100 * time.Millisecond),
			finished:  baseSec,
			wantMatch: false,
		},
		{
			name:      "subsecond_finished_accepts_earlier_index_mtime",
			idxMtime:  baseSec.Add(350 * time.Millisecond),
			finished:  baseSec.Add(500 * time.Millisecond),
			wantMatch: true,
		},
		{
			name:      "subsecond_finished_rejects_later_index_mtime_in_same_second",
			idxMtime:  baseSec.Add(350 * time.Millisecond),
			finished:  baseSec.Add(200 * time.Millisecond),
			wantMatch: false,
		},
	}

	roots := []string{allowedDir}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if err := os.Chtimes(idxPath, tc.idxMtime, tc.idxMtime); err != nil {
				t.Fatal(err)
			}
			got := matchesWGSEFP1WithExact(context.Background(), record, roots, nil, tc.finished, false)
			if got != tc.wantMatch {
				t.Fatalf("matchesWGSEFP1WithExact(idxMtime=%s, finished=%s) = %v, want %v",
					tc.idxMtime.Format(time.RFC3339Nano),
					tc.finished.Format(time.RFC3339Nano),
					got, tc.wantMatch)
			}
		})
	}
}

func TestIsCurrentJobResultSubsecondConfigMtime(t *testing.T) {
	t.Parallel()
	base := evalTestDir(t)
	allowedDir := filepath.Join(base, "genomes")
	if err := os.MkdirAll(allowedDir, 0o755); err != nil {
		t.Fatal(err)
	}

	// Choose a whole second ahead of current wall-clock time so os.Chtimes sets
	// MtimeNs strictly above kernel CtimeNs, making max(MtimeNs, CtimeNs) == MtimeNs
	// deterministic without any wall-clock second-boundary race.
	baseSec := time.Now().UTC().Truncate(time.Second).Add(10 * time.Second)

	cfgPath := filepath.Join(base, "config.toml")
	if err := os.WriteFile(cfgPath, []byte("version = 1\n"), 0o600); err != nil {
		t.Fatal(err)
	}

	inputData := []byte("##fileformat=VCFv4.2\n#CHROM\tPOS\n")
	inputPath := filepath.Join(allowedDir, "input.vcf")
	if err := os.WriteFile(inputPath, inputData, 0o644); err != nil {
		t.Fatal(err)
	}
	fileMtime := baseSec.Add(-15 * time.Second)
	if err := os.Chtimes(inputPath, fileMtime, fileMtime); err != nil {
		t.Fatal(err)
	}
	inputStat, err := os.Stat(inputPath)
	if err != nil {
		t.Fatal(err)
	}
	inputSize := inputStat.Size()
	inputMtimeStr := inputStat.ModTime().UTC().Format(time.RFC3339Nano)

	outData := []byte(`{"haplogroup":"R1b"}`)
	outPath := filepath.Join(allowedDir, "result.json")
	if err := os.WriteFile(outPath, outData, 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.Chtimes(outPath, fileMtime, fileMtime); err != nil {
		t.Fatal(err)
	}
	outStat, err := os.Stat(outPath)
	if err != nil {
		t.Fatal(err)
	}
	outSize := outStat.Size()
	outMtimeStr := outStat.ModTime().UTC().Format(time.RFC3339Nano)

	srv := &Server{configFilePath: cfgPath}
	roots := []string{allowedDir}

	existsTrue := true
	makeJob := func(started, finished string) *jobSnapshot {
		return &jobSnapshot{
			ID:       "job-subsec",
			Op:       "lineage/y",
			Status:   "succeeded",
			Started:  started,
			Finished: finished,
			Params:   map[string]any{"input": inputPath},
			Result: &jobResultSnapshot{
				Inputs: []jobFileRecord{{
					Path:          inputPath,
					CanonicalPath: &inputPath,
					Fingerprint:   testWGSEFP1(t, inputData),
					Exists:        &existsTrue,
					SizeBytes:     &inputSize,
					Mtime:         &inputMtimeStr,
				}},
				Outputs: []jobFileRecord{{
					Path:          outPath,
					CanonicalPath: &outPath,
					Fingerprint:   testWGSEFP1(t, outData),
					Exists:        &existsTrue,
					SizeBytes:     &outSize,
					Mtime:         &outMtimeStr,
				}},
			},
		}
	}

	cases := []struct {
		name        string
		cfgMtime    time.Time
		started     string
		finished    string
		wantCurrent bool
	}{
		{
			name:        "whole_second_started_accepts_same_second_config_mtime",
			cfgMtime:    baseSec.Add(350 * time.Millisecond),
			started:     jobs.JobTimestamp(baseSec),
			finished:    jobs.JobTimestamp(baseSec),
			wantCurrent: true,
		},
		{
			name:        "whole_second_started_accepts_end_of_same_second_config_mtime",
			cfgMtime:    baseSec.Add(999 * time.Millisecond),
			started:     jobs.JobTimestamp(baseSec),
			finished:    jobs.JobTimestamp(baseSec),
			wantCurrent: true,
		},
		{
			name:        "whole_second_started_rejects_exact_next_second_config_mtime",
			cfgMtime:    baseSec.Add(time.Second),
			started:     jobs.JobTimestamp(baseSec),
			finished:    jobs.JobTimestamp(baseSec.Add(2 * time.Second)),
			wantCurrent: false,
		},
		{
			name:        "whole_second_started_rejects_strictly_later_second_config_mtime",
			cfgMtime:    baseSec.Add(1100 * time.Millisecond),
			started:     jobs.JobTimestamp(baseSec),
			finished:    jobs.JobTimestamp(baseSec.Add(2 * time.Second)),
			wantCurrent: false,
		},
		{
			name:        "subsecond_started_accepts_earlier_config_mtime",
			cfgMtime:    baseSec.Add(350 * time.Millisecond),
			started:     baseSec.Add(500 * time.Millisecond).Format(time.RFC3339Nano),
			finished:    baseSec.Add(600 * time.Millisecond).Format(time.RFC3339Nano),
			wantCurrent: true,
		},
		{
			name:        "subsecond_started_rejects_later_config_mtime_in_same_second",
			cfgMtime:    baseSec.Add(350 * time.Millisecond),
			started:     baseSec.Add(200 * time.Millisecond).Format(time.RFC3339Nano),
			finished:    baseSec.Add(600 * time.Millisecond).Format(time.RFC3339Nano),
			wantCurrent: false,
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if err := os.Chtimes(cfgPath, tc.cfgMtime, tc.cfgMtime); err != nil {
				t.Fatal(err)
			}
			got := srv.isCurrentJobResult(context.Background(), makeJob(tc.started, tc.finished), roots)
			if got != tc.wantCurrent {
				t.Fatalf("isCurrentJobResult(cfgMtime=%s, started=%s) = %v, want %v",
					tc.cfgMtime.Format(time.RFC3339Nano),
					tc.started,
					got, tc.wantCurrent)
			}
		})
	}
}
