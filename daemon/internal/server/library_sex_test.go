package server

import (
	"bytes"
	"context"
	"encoding/json"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/library"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/testruntime"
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
	toniMeta, err := confined.StatInDirNoFollow(toniDir, "toni_23andme.txt")
	if err != nil {
		t.Fatal(err)
	}
	toniStamp := library.FileStamp{
		Dev:         toniMeta.Dev,
		Ino:         toniMeta.Ino,
		Ino128:      toniMeta.Ino128,
		Size:        toniMeta.Size,
		MtimeNs:     toniMeta.MtimeNs,
		CtimeNs:     toniMeta.CtimeNs,
		BirthTimeNs: toniMeta.BirthTimeNs,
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
		"op":       "qc/coverage",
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

	// 2. Toni-Li: saved library/facts/detect-sex job receipt
	detectJobID := "bbbbbbbb-1111-4222-8333-222222222222"
	writeRawJob(detectJobID, map[string]any{
		"schema":   jobs.RecordSchema,
		"id":       detectJobID,
		"op":       "library/facts/detect-sex",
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
				"input_signature": map[string]any{
					"size":        toniStamp.Size,
					"mtime_ns":    toniStamp.MtimeNs,
					"ctime_ns":    toniStamp.PythonTuple()[4],
					"device":      toniStamp.Dev,
					"inode":       pythonInode(t, toniStamp),
					"fingerprint": toniFP,
				},
				"observed": map[string]any{
					"value":      "Female",
					"method":     "microarray sex-chromosome markers",
					"confidence": "medium",
					"declared":   false,
				},
			},
		},
	})

	// 3. Chip-person: saved microarray/identify --detailed job receipt WITH Y-probe corroboration
	chipJobID := "cccccccc-1111-4222-8333-333333333333"
	writeRawJob(chipJobID, map[string]any{
		"schema":   jobs.RecordSchema,
		"id":       chipJobID,
		"op":       "microarray/identify",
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

	mgr, err := jobs.NewManager(testManagerOptions(t, jobs.ManagerOptions{
		JobsDir: jobsDir,
		Allowed: []string{allowedDir},
	}))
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
		var wire any
		if err := json.Unmarshal([]byte(raw), &wire); err != nil {
			t.Fatal(err)
		}
		if err := validateAgainstSchemaDef(loadServerResponsesSchemaDefs(t), "Library", decodeJSONUseNumber(t, wire)); err != nil {
			t.Fatalf("real sex-enriched library schema: %v", err)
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
		}
		found := make(map[string]bool)
		sawChip := false
		for _, p := range doc.People {
			for _, f := range p.Files {
				if f.Name == "chip_23andme.txt" {
					sawChip = true
					if f.Sex != "" || f.ObservedSex != nil {
						t.Fatalf("microarray/identify --detailed must NOT be promoted to library sex, got file=%+v", f)
					}
					continue
				}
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
		if len(found) != len(wantByFile) || !sawChip {
			t.Fatalf("expected enriched files + unpromoted chip file, found=%+v sawChip=%v in %s", found, sawChip, raw)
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
	origMeta, err := confined.StatInDirNoFollow(personDir, "large.cram")
	if err != nil {
		t.Fatal(err)
	}
	origStamp := library.FileStamp{
		Dev:         origMeta.Dev,
		Ino:         origMeta.Ino,
		Ino128:      origMeta.Ino128,
		Size:        origMeta.Size,
		MtimeNs:     origMeta.MtimeNs,
		CtimeNs:     origMeta.CtimeNs,
		BirthTimeNs: origMeta.BirthTimeNs,
	}
	origMtime := origInfo.ModTime().UTC().Format(time.RFC3339Nano)

	jobID := "dddddddd-1111-4222-8333-444444444444"
	jobDoc := map[string]any{
		"schema":   jobs.RecordSchema,
		"id":       jobID,
		"op":       "library/facts/detect-sex",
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
					"ctime_ns":    origStamp.PythonTuple()[4],
					"device":      origStamp.Dev,
					"inode":       pythonInode(t, origStamp),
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

	mgr, err := jobs.NewManager(testManagerOptions(t, jobs.ManagerOptions{
		JobsDir: jobsDir,
		Allowed: []string{allowedDir},
	}))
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

func TestPythonInputSignatureMatchesGoSexReceipt(t *testing.T) {
	t.Parallel()

	pythonBin := os.Getenv("WGSE_PYTHON")
	if pythonBin == "" {
		if found, err := testruntime.Python(t, "python3", "python"); err == nil {
			pythonBin = found
		}
	}
	if pythonBin == "" {
		t.Skip("python interpreter unavailable")
	}

	tmp := realServerTempDir(t)
	allowedDir := filepath.Join(tmp, "allowed")
	personDir := filepath.Join(allowedDir, "crosslang")
	jobsDir := filepath.Join(tmp, "jobs")
	for _, dir := range []string{personDir, jobsDir} {
		if err := os.MkdirAll(dir, 0o755); err != nil {
			t.Fatal(err)
		}
	}
	if realAllowed, err := filepath.EvalSymlinks(allowedDir); err == nil {
		allowedDir = realAllowed
		personDir = filepath.Join(allowedDir, "crosslang")
	}

	rawPath := filepath.Join(personDir, "cross_23andme.txt")
	var content []byte
	content = append(content, "# This data file generated by 23andMe\n# rsid\tchromosome\tposition\tgenotype\n# build 37\n"...)
	for i := 0; i < 70; i++ {
		content = append(content, []byte("rsx"+string(rune('0'+i/10))+string(rune('0'+i%10))+"\tX\t"+
			jsonNumberInt(10_000_000+i*1000)+"\tA\n")...)
	}
	for i := 0; i < 25; i++ {
		content = append(content, []byte("rsy"+string(rune('0'+i/10))+string(rune('0'+i%10))+"\tY\t"+
			jsonNumberInt(14_000_000+i*1000)+"\tG\n")...)
	}
	if err := os.WriteFile(rawPath, content, 0o644); err != nil {
		t.Fatal(err)
	}

	repoRoot := filepath.Join("..", "..", "..")
	cmd := exec.Command(pythonBin, "-c", `
import json, sys
from pathlib import Path
from wgsextract_cli import api
res = api.library.facts_detect_sex(api.LibraryFactsDetectSexParams(input=Path(sys.argv[1]), raw=True))
print(json.dumps(res.to_dict()))
`, rawPath)
	cmd.Env = append(os.Environ(), "PYTHONPATH="+filepath.Join(repoRoot, "src"))
	out, err := cmd.Output()
	if err != nil {
		t.Fatalf("python library.facts_detect_sex failed: %v\n%s", err, string(out))
	}

	var resultMap map[string]any
	dec := json.NewDecoder(bytes.NewReader(out))
	dec.UseNumber()
	if err := dec.Decode(&resultMap); err != nil {
		t.Fatalf("unmarshal python result: %v\n%s", err, string(out))
	}

	jobID := "ffffffff-1111-4222-8333-444444444444"
	jobDoc := map[string]any{
		"schema":   jobs.RecordSchema,
		"id":       jobID,
		"op":       "library/facts/detect-sex",
		"kind":     "job",
		"params":   map[string]any{"input": rawPath, "raw": true},
		"status":   "succeeded",
		"created":  "2026-04-12T00:00:00+00:00",
		"finished": "2026-04-12T00:00:01+00:00",
		"result":   resultMap,
	}
	rawJob, err := json.Marshal(jobDoc)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(jobsDir, jobID+".json"), rawJob, 0o600); err != nil {
		t.Fatal(err)
	}

	mgr, err := jobs.NewManager(testManagerOptions(t, jobs.ManagerOptions{
		JobsDir: jobsDir,
		Allowed: []string{allowedDir},
	}))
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
	resp, body := doJSONString(t, client, http.MethodGet, desktopBase+"/api/next/library", nil, map[string]string{
		auth.APITokenHeader: testDesktopToken,
	})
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
			if f.Name == "cross_23andme.txt" {
				if f.Sex != "Male" || p.SexEvidence == nil || p.SexEvidence.Value != "Male" {
					t.Fatalf("Python-produced input_signature failed to match Go daemon: file=%+v person=%+v", f, p.SexEvidence)
				}
				return
			}
		}
	}
	t.Fatalf("cross_23andme.txt not found in %s", body)
}

// pythonInode is st_ino as a Python worker records it, complete on ReFS too.
func pythonInode(t *testing.T, stamp library.FileStamp) json.Number {
	t.Helper()
	inode, ok := stamp.PythonInode()
	if !ok {
		t.Fatal("the volume returned no complete file ID")
	}
	return inode
}

func jsonNumberInt(n int) string {
	b, _ := json.Marshal(n)
	return string(b)
}

func TestPersistedRecordUseNumberPreservesOutputSizesAndRemoteProjections(t *testing.T) {
	dir := t.TempDir()
	outPath := filepath.Join(dir, "derived.vcf.gz")
	if err := os.WriteFile(outPath, []byte("original-bytes"), 0o644); err != nil {
		t.Fatal(err)
	}
	st, err := os.Stat(outPath)
	if err != nil {
		t.Fatal(err)
	}
	jobsDir := filepath.Join(dir, "jobs")
	if err := os.MkdirAll(jobsDir, 0o755); err != nil {
		t.Fatal(err)
	}
	rawJob, err := json.Marshal(map[string]any{
		"schema":   "wgsextract.job/1",
		"id":       "11111111-2222-4333-8444-555555555555",
		"op":       "call/small",
		"kind":     "job",
		"status":   "succeeded",
		"created":  "2026-12-15T10:00:00Z",
		"finished": "2026-12-15T10:01:00Z",
		"result": map[string]any{
			"status":    "ok",
			"op":        "call/small",
			"exit_code": 0,
			"inputs":    []any{map[string]any{"path": filepath.Join(dir, "in.cram"), "role": "input"}},
			"outputs": []any{
				map[string]any{
					"path":       outPath,
					"kind":       "vcf",
					"role":       "output",
					"size_bytes": st.Size(),
				},
			},
		},
	})
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(jobsDir, "11111111-2222-4333-8444-555555555555.json"), rawJob, 0o644); err != nil {
		t.Fatal(err)
	}
	mgr, err := jobs.NewManager(testManagerOptions(t, jobs.ManagerOptions{
		JobsDir: jobsDir,
		Allowed: []string{dir},
	}))
	if err != nil {
		t.Fatal(err)
	}
	defer mgr.Close(context.Background())

	snap, err := mgr.Get("11111111-2222-4333-8444-555555555555")
	if err != nil || snap == nil {
		t.Fatalf("expected persisted record to reload via UseNumber(): err=%v", err)
	}
	// Remote projection must preserve json.Number exit_code and output size_bytes.
	remote := snap.View(jobs.ViewOptions{RedactRemote: true})
	if _, hasCode := remote.Result["exit_code"]; !hasCode {
		t.Fatalf("remote projection dropped exit_code after UseNumber reload: %+v", remote.Result)
	}
	outs, _ := remote.Result["outputs"].([]any)
	if len(outs) != 1 {
		t.Fatalf("expected 1 remote output, got %+v", outs)
	}
	outMap, _ := outs[0].(map[string]any)
	if _, hasSz := outMap["size_bytes"]; !hasSz {
		t.Fatalf("remote projection dropped output size_bytes after UseNumber reload: %+v", outMap)
	}

	// Lineage lookup must preserve OutputSize from reloaded json.Number so a
	// different-sized replacement file does NOT inherit stale job/source links.
	srv := &Server{cfg: Config{NativeJobManager: mgr}}
	lookup := srv.libraryLineageLookup(testWorkspaceView(t, workspaceSnapshot{nativeJobs: mgr}))
	entries := lookup(context.Background())
	if len(entries) != 1 || entries[0].OutputSize == nil || *entries[0].OutputSize != st.Size() {
		t.Fatalf("libraryLineageLookup lost OutputSize on UseNumber reload: %+v", entries)
	}
}
