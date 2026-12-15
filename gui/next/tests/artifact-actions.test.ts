import assert from "node:assert/strict";
import test from "node:test";
import { canNativeOpen, extractFileActionError, resolveArtifactActions } from "../src/components/artifact-actions.ts";
import { isLocalDesktopHost } from "../src/desktop-location.ts";

test("canNativeOpen rejects binary sequencing, alignment, index, and compressed files", () => {
  const blocked = [
    "byron.cram",
    "BYRON.CRAM",
    "byron.cram.crai",
    "sample.bam",
    "sample.bam.bai",
    "sample.bam.csi",
    "sample.sam",
    "reads_R1.fastq",
    "reads_R1.fq",
    "reads_R1.fastq.gz",
    "reads_R2.fq.gz",
    "sample.vcf.gz",
    "SAMPLE.VCF.GZ",
    "sample.vcf.gz.tbi",
    "sample.g.vcf.gz",
    "sample.bcf",
    "hg38.fa",
    "hg38.fna",
    "hg38.fasta",
    "hg38.fa.gz",
    "sample.dfna",
    "sample.dfna.gz",
    "sample.somalier",
    "archive.tar.gz",
    "archive.bgz",
    "archive.bz2",
    "archive.xz",
    "table.parquet",
    "bundle.zip",
  ];
  for (const name of blocked) {
    assert.equal(canNativeOpen(name), false, `expected canNativeOpen(${JSON.stringify(name)}) to be false`);
  }
});

test("canNativeOpen allows desktop-openable documents, reports, tables, and images", () => {
  const allowed = [
    "report.html",
    "REPORT.HTML",
    "summary.htm",
    "report.pdf",
    "haplogrep_results.txt",
    "ancestry.tsv",
    "markers.csv",
    "run.json",
    "chart.png",
    "photo.jpg",
    "photo.jpeg",
    "diagram.svg",
    "notes.md",
    "regions.bed",
    "calls.vcf",
  ];
  for (const name of allowed) {
    assert.equal(canNativeOpen(name), true, `expected canNativeOpen(${JSON.stringify(name)}) to be true`);
  }
});

test("isLocalDesktopHost allows loopback hosts (including 127.0.0.0/8) and rejects remote/invalid/empty hosts", () => {
  for (const host of ["localhost", "LOCALHOST", "127.0.0.1", "127.0.0.2", "127.255.255.254", "::1", "[::1]"]) {
    assert.equal(isLocalDesktopHost(host), true, `expected loopback host ${JSON.stringify(host)} to be local`);
  }
  for (const host of [
    "",
    "   ",
    "127.999.0.1",
    "127.0.0",
    "127.0.0.1.1",
    "127.01.0.1",
    "128.0.0.1",
    "genome-host.example.test",
    "192.168.1.5",
    "10.0.0.12",
    "wgse.example.com",
  ]) {
    assert.equal(isLocalDesktopHost(host), false, `expected host ${JSON.stringify(host)} not to be local`);
  }
  // Without window (SSR/Node), isLocalDesktopHost() fails closed to false.
  assert.equal(isLocalDesktopHost(), false);
});

test("resolveArtifactActions hides host Open/Show-in-folder over Tailscale and keeps Download/View primary", () => {
  // Local desktop browser on binary genome file (byron.cram): Download primary, no Open, Reveal in overflow.
  assert.deepEqual(
    resolveArtifactActions({
      local: true,
      localDesktop: true,
      installed: true,
      nativeSave: false,
      nativeOpen: canNativeOpen("byron.cram"),
      openFirst: true,
      reveal: true,
      viewable: false,
      hasRead: false,
      hasViewer: false,
    }),
    ["download", "save", "reveal"]
  );

  // Tailscale/LAN browser on binary genome file (byron.cram): Download primary, Save in overflow, NO Open or Reveal.
  assert.deepEqual(
    resolveArtifactActions({
      local: true,
      localDesktop: false,
      installed: true,
      nativeSave: false,
      nativeOpen: canNativeOpen("byron.cram"),
      openFirst: true,
      reveal: true,
      viewable: false,
      hasRead: false,
      hasViewer: false,
    }),
    ["download", "save"]
  );

  // Tailscale/LAN browser on viewable HTML report: View primary, Download + Save in overflow, NO Open or Reveal.
  assert.deepEqual(
    resolveArtifactActions({
      local: true,
      localDesktop: false,
      installed: true,
      nativeSave: false,
      nativeOpen: canNativeOpen("report.html"),
      openFirst: true,
      reveal: true,
      viewable: true,
      hasRead: false,
      hasViewer: false,
    }),
    ["view", "download", "save"]
  );

  // Local desktop browser on viewable HTML report: Open primary, View/Download/Save/Reveal available.
  assert.deepEqual(
    resolveArtifactActions({
      local: true,
      localDesktop: true,
      installed: true,
      nativeSave: false,
      nativeOpen: canNativeOpen("report.html"),
      openFirst: true,
      reveal: true,
      viewable: true,
      hasRead: false,
      hasViewer: false,
    }),
    ["open", "view", "download", "save", "reveal"]
  );

  // Tauri desktop webview on binary genome file: Reveal + Download (no Open).
  assert.deepEqual(
    resolveArtifactActions({
      local: true,
      localDesktop: true,
      installed: true,
      nativeSave: true,
      nativeOpen: canNativeOpen("byron.cram"),
      openFirst: true,
      reveal: true,
      viewable: false,
      hasRead: false,
      hasViewer: false,
    }),
    ["reveal", "download"]
  );

  // Read-only Remote Access mode on viewable HTML report: View + Download only.
  assert.deepEqual(
    resolveArtifactActions({
      local: false,
      localDesktop: false,
      installed: true,
      nativeSave: false,
      nativeOpen: canNativeOpen("report.html"),
      openFirst: true,
      reveal: true,
      viewable: true,
      hasRead: false,
      hasViewer: false,
    }),
    ["view", "download"]
  );
});

test("extractFileActionError surfaces server error text and falls back cleanly when absent", () => {
  assert.equal(
    extractFileActionError({ error: "This file has no supported system file action.", code: "unsupported_media_type" }),
    "This file has no supported system file action."
  );
  assert.equal(
    extractFileActionError({ error: { code: "io_error", message: "Could not open file: no desktop session" } }),
    "Could not open file: no desktop session"
  );
  assert.equal(extractFileActionError({ message: "File changed on disk." }), "File changed on disk.");
  assert.equal(extractFileActionError({ error: "   " }), undefined);
  assert.equal(extractFileActionError(undefined), undefined);
  assert.equal(extractFileActionError("plain text"), undefined);
});
