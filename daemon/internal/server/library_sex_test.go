package server

import (
	"context"
	"encoding/json"
	"net/http"
	"os"
	"path/filepath"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/library"
)

func TestLibrarySexEnrichmentHTTPFromCoverageDetectSexAndChip(t *testing.T) {
	t.Parallel()

	tmp := t.TempDir()
	allowedDir := filepath.Join(tmp, "allowed")
	byronDir := filepath.Join(allowedDir, "byron")
	toniDir := filepath.Join(allowedDir, "toni-li")
	chipDir := filepath.Join(allowedDir, "chip-person")
	jobsDir := filepath.Join(tmp, "jobs")
	for _, dir := range []string{byronDir, toniDir, chipDir, jobsDir} {
		if err := os.MkdirAll(dir, 0o755); err != nil {
			t.Fatal(err)
		}
	}
	if realAllowed, err := filepath.EvalSymlinks(allowedDir); err == nil {
		allowedDir = realAllowed
		byronDir = filepath.Join(allowedDir, "byron")
		toniDir = filepath.Join(allowedDir, "toni-li")
		chipDir = filepath.Join(allowedDir, "chip-person")
	}

	// Plain allowed-path folders (NO genome-config.toml, NO wgsextract.sample.toml)
	cramPath := filepath.Join(byronDir, "byron.cram")
	cramBytes := []byte("CRAM\x03\x00test-byron-sex-hydration-2730")
	if err := os.WriteFile(cramPath, cramBytes, 0o644); err != nil {
		t.Fatal(err)
	}
	cramInfo, err := os.Stat(cramPath)
	if err != nil {
		t.Fatal(err)
	}
	cramFP := wgseFP1ForBytes(cramBytes)
	cramMtime := cramInfo.ModTime().UTC().Format(time.RFC3339Nano)

	toniPath := filepath.Join(toniDir, "toni_23andme.txt")
	toniBytes := []byte("# 23andMe\n# rsid\tchromosome\tposition\tgenotype\nrs1\t1\t100\tAA\n")
	if err := os.WriteFile(toniPath, toniBytes, 0o644); err != nil {
		t.Fatal(err)
	}
	toniInfo, err := os.Stat(toniPath)
	if err != nil {
		t.Fatal(err)
	}
	toniFP := wgseFP1ForBytes(toniBytes)
	toniMtime := toniInfo.ModTime().UTC().Format(time.RFC3339Nano)

	chipPath := filepath.Join(chipDir, "chip_23andme.txt")
	chipBytes := []byte("# 23andMe\n# rsid\tchromosome\tposition\tgenotype\nrs2\t1\t200\tGG\n")
	if err := os.WriteFile(chipPath, chipBytes, 0o644); err != nil {
		t.Fatal(err)
	}
	chipInfo, err := os.Stat(chipPath)
	if err != nil {
		t.Fatal(err)
	}
	chipFP := wgseFP1ForBytes(chipBytes)
	chipMtime := chipInfo.ModTime().UTC().Format(time.RFC3339Nano)

	writeRawJob := func(id string, doc map[string]any) {
		t.Helper()
		b, err := json.Marshal(doc)
		if err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(jobsDir, id+".json"), b, 0o600); err != nil {
			t.Fatal(err)
		}
	}

	// 1. Byron: saved whole-file coverage receipt carrying sex evidence
	covJobID := "aaaaaaaa-1111-4222-8333-111111111111"
	writeRawJob(covJobID, map[string]any{
		"schema":   jobs.RecordSchema,
		"id":       covJobID,
		"op":       "info/calculate-coverage",
		"kind":     "job",
		"params":   map[string]any{"input": cramPath},
		"status":   "succeeded",
		"created":  "2026-04-11T10:00:00+00:00",
		"finished": "2026-04-11T10:05:00+00:00",
		"result": map[string]any{
			"status": "ok",
			"inputs": []any{map[string]any{
				"role":        "input",
				"kind":        "cram",
				"path":        cramPath,
				"exists":      true,
				"size_bytes":  cramInfo.Size(),
				"mtime":       cramMtime,
				"fingerprint": cramFP,
			}},
			"metrics": map[string]any{
				"ard_mapped":     33.4,
				"sex":            "Male",
				"sex_method":     "chrX/chrY depth",
				"sex_confidence": "high",
			},
			"details": map[string]any{
				"sex_call":              []string{"Male", "chrX/chrY depth", "high"},
				"sex_inference_version": 8,
			},
		},
	})

	// 2. Toni-Li: saved sample/detect-sex job receipt
	detectJobID := "bbbbbbbb-1111-4222-8333-222222222222"
	writeRawJob(detectJobID, map[string]any{
		"schema":   jobs.RecordSchema,
		"id":       detectJobID,
		"op":       "sample/detect-sex",
		"kind":     "job",
		"params":   map[string]any{"input": toniPath, "raw": true},
		"status":   "succeeded",
		"created":  "2026-04-11T10:00:00+00:00",
		"finished": "2026-04-11T10:00:02+00:00",
		"result": map[string]any{
			"status": "ok",
			"inputs": []any{map[string]any{
				"role":        "input",
				"kind":        "txt",
				"path":        toniPath,
				"exists":      true,
				"size_bytes":  toniInfo.Size(),
				"mtime":       toniMtime,
				"fingerprint": toniFP,
			}},
			"metrics": map[string]any{
				"sex":            "Female",
				"sex_method":     "microarray sex-chromosome markers",
				"sex_confidence": "medium",
				"declared":       false,
			},
			"details": map[string]any{
				"sex_inference_version": 8,
				"observed": map[string]any{
					"value":      "Female",
					"method":     "microarray sex-chromosome markers",
					"confidence": "medium",
					"declared":   false,
				},
			},
		},
	})

	// 3. Chip-person: saved info/chip --detailed job receipt WITH Y-probe corroboration
	chipJobID := "cccccccc-1111-4222-8333-333333333333"
	writeRawJob(chipJobID, map[string]any{
		"schema":   jobs.RecordSchema,
		"id":       chipJobID,
		"op":       "info/chip",
		"kind":     "job",
		"params":   map[string]any{"input": chipPath, "detailed": true},
		"status":   "succeeded",
		"created":  "2026-04-11T10:00:00+00:00",
		"finished": "2026-04-11T10:00:03+00:00",
		"result": map[string]any{
			"status": "ok",
			"inputs": []any{map[string]any{
				"role":        "input",
				"kind":        "txt",
				"path":        chipPath,
				"exists":      true,
				"size_bytes":  chipInfo.Size(),
				"mtime":       chipMtime,
				"fingerprint": chipFP,
			}},
			"metrics": map[string]any{"inferred_sex": "Male (XY)"},
			"details": map[string]any{
				"inferred_sex": "Male (XY)",
				"sequences": []any{map[string]any{
					"name":       "Y",
					"num_probes": 25,
					"nocalls":    0,
					"called":     25,
				}},
			},
		},
	})

	mgr, err := jobs.NewManager(jobs.ManagerOptions{
		JobsDir: jobsDir,
		Allowed: []string{allowedDir},
	})
	if err != nil {
		t.Fatal(err)
	}
	defer mgr.Close(context.Background())

	libSvc := library.NewService(library.Options{
		AllowedRoots: []string{allowedDir},
	})
	_, client, desktopBase, remoteBase, remoteCookie := setupP4S4ServerWithRemote(t, Config{
		NativeLibrary:    libSvc,
		NativeJobManager: mgr,
		PreflightAllowed: []string{allowedDir},
	})
	desktopHdr := map[string]string{auth.APITokenHeader: testDesktopToken}
	remoteHdr := map[string]string{"Cookie": remoteCookie.Name + "=" + remoteCookie.Value}

	checkLibrary := func(base string, hdr map[string]string) {
		t.Helper()
		resp, raw := doJSONString(t, client, http.MethodGet, base+"/api/next/library", nil, hdr)
		if resp.StatusCode != http.StatusOK {
			t.Fatalf("GET %s/api/next/library = %d %s", base, resp.StatusCode, raw)
		}
		var doc struct {
			People []struct {
				Name        string              `json:"name"`
				SexEvidence *library.LibrarySex `json:"sex_evidence"`
				Files       []struct {
					Name        string              `json:"name"`
					Sex         string              `json:"sex"`
					SexEvidence *library.LibrarySex `json:"sex_evidence"`
					ObservedSex *library.LibrarySex `json:"observed_sex"`
				} `json:"files"`
			} `json:"people"`
		}
		if err := json.Unmarshal([]byte(raw), &doc); err != nil {
			t.Fatalf("unmarshal: %v", err)
		}

		wantByFile := map[string]string{
			"byron.cram":       "Male",
			"toni_23andme.txt": "Female",
			"chip_23andme.txt": "Male",
		}
		found := make(map[string]bool)
		for _, p := range doc.People {
			for _, f := range p.Files {
				want, ok := wantByFile[f.Name]
				if !ok {
					continue
				}
				found[f.Name] = true
				if f.Sex != want {
					t.Fatalf("%s: expected file.sex=%q, got %q", f.Name, want, f.Sex)
				}
				if f.ObservedSex == nil || f.ObservedSex.Value != want {
					t.Fatalf("%s: expected observed_sex=%q, got %+v", f.Name, want, f.ObservedSex)
				}
				if p.SexEvidence == nil || p.SexEvidence.Value != want {
					t.Fatalf("%s: expected person sex_evidence=%q, got %+v", p.Name, want, p.SexEvidence)
				}
			}
		}
		if len(found) != len(wantByFile) {
			t.Fatalf("expected all 3 enriched files, found %+v in %s", found, raw)
		}
	}

	checkLibrary(desktopBase, desktopHdr)
	checkLibrary(remoteBase, remoteHdr)

	// Verify ZERO writes occurred to any plain input folder.
	for _, dir := range []string{byronDir, toniDir, chipDir} {
		entries, err := os.ReadDir(dir)
		if err != nil {
			t.Fatal(err)
		}
		if len(entries) != 1 {
			t.Fatalf("expected zero extra files written to %s, got %d entries", dir, len(entries))
		}
	}
}

func TestLibrarySexEnrichmentRejectsSamePathReplacementOutsideSampledBlocks(t *testing.T) {
	t.Parallel()

	tmp := t.TempDir()
	allowedDir := filepath.Join(tmp, "allowed")
	personDir := filepath.Join(allowedDir, "byron")
	jobsDir := filepath.Join(tmp, "jobs")
	for _, dir := range []string{personDir, jobsDir} {
		if err := os.MkdirAll(dir, 0o755); err != nil {
			t.Fatal(err)
		}
	}
	if realAllowed, err := filepath.EvalSymlinks(allowedDir); err == nil {
		allowedDir = realAllowed
		personDir = filepath.Join(allowedDir, "byron")
	}

	// Build a 4 MiB file (> 3 MiB wgse-fp1 fullFingerprintMax) so wgse-fp1 only
	// hashes the first 1 MiB, middle 1 MiB, and last 1 MiB. Bytes at offset
	// 1.1 MiB lie outside all 3 sampled blocks!
	const fileSize = 4 << 20
	origBytes := make([]byte, fileSize)
	copy(origBytes, []byte("CRAM\x03\x00orig-byron-large-file"))
	targetPath := filepath.Join(personDir, "large.cram")
	if err := os.WriteFile(targetPath, origBytes, 0o644); err != nil {
		t.Fatal(err)
	}
	dirFD, err := os.Open(personDir)
	if err != nil {
		t.Fatal(err)
	}
	defer dirFD.Close()
	origFP, err := library.ComputeFingerprint(dirFD, "large.cram")
	if err != nil {
		t.Fatal(err)
	}

	// Capture exact kernel stamp of the original file via confined.StatInDirNoFollow.
	origInfo, err := os.Stat(targetPath)
	if err != nil {
		t.Fatal(err)
	}
	origStamp, err := confined.StatInDirNoFollow(personDir, "large.cram")
	if err != nil {
		t.Fatal(err)
	}
	origMtime := origInfo.ModTime().UTC().Format(time.RFC3339Nano)

	jobID := "dddddddd-1111-4222-8333-444444444444"
	jobDoc := map[string]any{
		"schema":   jobs.RecordSchema,
		"id":       jobID,
		"op":       "sample/detect-sex",
		"kind":     "job",
		"params":   map[string]any{"input": targetPath},
		"status":   "succeeded",
		"created":  "2026-04-11T10:00:00+00:00",
		"finished": "2026-04-11T10:00:05+00:00",
		"result": map[string]any{
			"status": "ok",
			"inputs": []any{map[string]any{
				"role":        "input",
				"kind":        "cram",
				"path":        targetPath,
				"exists":      true,
				"size_bytes":  origInfo.Size(),
				"mtime":       origMtime,
				"fingerprint": origFP,
			}},
			"metrics": map[string]any{
				"sex":            "Male",
				"sex_method":     "chrX/chrY depth",
				"sex_confidence": "high",
				"declared":       false,
			},
			"details": map[string]any{
				"sex_inference_version": 8,
				"input_signature": map[string]any{
					"size":        origStamp.Size,
					"mtime_ns":    origStamp.MtimeNs,
					"ctime_ns":    origStamp.CtimeNs,
					"device":      origStamp.Dev,
					"inode":       origStamp.Ino,
					"fingerprint": origFP,
				},
				"observed": map[string]any{
					"value":      "Male",
					"method":     "chrX/chrY depth",
					"confidence": "high",
					"declared":   false,
				},
			},
		},
	}
	rawJob, err := json.Marshal(jobDoc)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(jobsDir, jobID+".json"), rawJob, 0o600); err != nil {
		t.Fatal(err)
	}

	mgr, err := jobs.NewManager(jobs.ManagerOptions{
		JobsDir: jobsDir,
		Allowed: []string{allowedDir},
	})
	if err != nil {
		t.Fatal(err)
	}
	defer mgr.Close(context.Background())

	libSvc := library.NewService(library.Options{AllowedRoots: []string{allowedDir}})
	_, client, desktopBase, _, _ := setupP4S4ServerWithRemote(t, Config{
		NativeLibrary:    libSvc,
		NativeJobManager: mgr,
		PreflightAllowed: []string{allowedDir},
	})
	desktopHdr := map[string]string{auth.APITokenHeader: testDesktopToken}

	fetchSex := func() (fileSex string, personSex string) {
		t.Helper()
		resp, body := doJSONString(t, client, http.MethodGet, desktopBase+"/api/next/library", nil, desktopHdr)
		if resp.StatusCode != http.StatusOK {
			t.Fatalf("GET /api/next/library = %d %s", resp.StatusCode, body)
		}
		var doc struct {
			People []struct {
				SexEvidence *library.LibrarySex `json:"sex_evidence"`
				Files       []struct {
					Name string `json:"name"`
					Sex  string `json:"sex"`
				} `json:"files"`
			} `json:"people"`
		}
		if err := json.Unmarshal([]byte(body), &doc); err != nil {
			t.Fatal(err)
		}
		for _, p := range doc.People {
			for _, f := range p.Files {
				if f.Name == "large.cram" {
					ps := ""
					if p.SexEvidence != nil {
						ps = p.SexEvidence.Value
					}
					return f.Sex, ps
				}
			}
		}
		t.Fatalf("large.cram not found in %s", body)
		return "", ""
	}

	// 1. Original file matches input_signature -> hydrated as Male.
	if fSex, pSex := fetchSex(); fSex != "Male" || pSex != "Male" {
		t.Fatalf("expected Male on original file, got file=%q person=%q", fSex, pSex)
	}

	// 2. Atomically replace file at same path, changing bytes ONLY outside the
	// 3 sampled wgse-fp1 blocks (offset 1.1 MiB) and preserving size + mtime!
	replacedBytes := append([]byte(nil), origBytes...)
	replacedBytes[(1<<20)+100_000] ^= 0xFF
	tmpReplace := filepath.Join(tmp, "replacement.cram")
	if err := os.WriteFile(tmpReplace, replacedBytes, 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.Chtimes(tmpReplace, origInfo.ModTime(), origInfo.ModTime()); err != nil {
		t.Fatal(err)
	}
	if err := os.Rename(tmpReplace, targetPath); err != nil {
		t.Fatal(err)
	}
	newFP, err := library.ComputeFingerprint(dirFD, "large.cram")
	if err != nil {
		t.Fatal(err)
	}
	if newFP != origFP {
		t.Fatalf("expected replaced bytes outside sampled blocks to keep identical wgse-fp1: %s != %s", newFP, origFP)
	}
	// Verify new inode/ctime differs while size and mtime match!
	newStamp, err := confined.StatInDirNoFollow(personDir, "large.cram")
	if err != nil {
		t.Fatal(err)
	}
	if newStamp.Size != origStamp.Size || newStamp.MtimeNs != origStamp.MtimeNs {
		t.Fatalf("expected same size/mtime on replacement, orig=%+v new=%+v", origStamp, newStamp)
	}
	if newStamp.Ino == origStamp.Ino && newStamp.CtimeNs == origStamp.CtimeNs {
		t.Fatalf("expected distinct inode or ctime on atomic replacement")
	}

	// 3. Stale sex receipt MUST be rejected after same-path replacement!
	if fSex, pSex := fetchSex(); fSex != "" || pSex == "Male" {
		t.Fatalf("expected stale sex rejected after replacement, got file=%q person=%q", fSex, pSex)
	}
}
