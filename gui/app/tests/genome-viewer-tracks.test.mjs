import assert from "node:assert/strict";
import test from "node:test";
import { viewerCytobandSource } from "../dist/shared/viewer-cytobands.js";
import {
    decodeTrackLabel,
    findCytobandAtFraction,
    formatCytobandTooltip,
    indexCytobandsByChr,
    renderLibraryTrackList,
    renderTrackBar,
    setTrackViewVisible,
} from "../dist/web/src/client/genome-viewer-tracks.js";

test("viewerCytobandSource returns undefined for chromosomes without bands so igv draws an unbanded outline", () => {
    const source = viewerCytobandSource([
        { chr: "chr1", start: 0, end: 2_300_000, name: "p36.33", gieStain: "gneg" },
    ]);
    assert.equal(source.getCytobands("chr1")?.length, 1);
    assert.equal(source.getCytobands("chrM"), undefined);
});

test("setTrackViewVisible hides and restores every TrackView column element and repaints on show", () => {
    const makeEl = () => ({ style: { display: "" } });
    let repaints = 0;
    const tv = {
        axis: makeEl(),
        outerScroll: makeEl(),
        dragHandle: makeEl(),
        gearContainer: makeEl(),
        sampleInfoViewport: { viewport: makeEl() },
        sampleNameViewport: { viewport: makeEl() },
        viewports: [{ viewportElement: makeEl(), repaint: () => { repaints++; } }],
    };
    setTrackViewVisible(tv, false);
    assert.equal(tv.axis.style.display, "none");
    assert.equal(tv.outerScroll.style.display, "none");
    assert.equal(tv.dragHandle.style.display, "none");
    assert.equal(tv.gearContainer.style.display, "none");
    assert.equal(tv.sampleInfoViewport.viewport.style.display, "none");
    assert.equal(tv.sampleNameViewport.viewport.style.display, "none");
    assert.equal(tv.viewports[0].viewportElement.style.display, "none");
    assert.equal(repaints, 0);

    setTrackViewVisible(tv, true);
    assert.equal(tv.axis.style.display, "");
    assert.equal(tv.viewports[0].viewportElement.style.display, "");
    assert.equal(repaints, 1);
});

test("cytoband index resolves bands across chr aliases and formats centromere tooltips", () => {
    const index = indexCytobandsByChr([
        { chr: "chr1", start: 0, end: 121_500_000, name: "p36.33", gieStain: "gneg" },
        { chr: "chr1", start: 121_500_000, end: 125_000_000, name: "p11.1", gieStain: "acen" },
        { chr: "chr1", start: 125_000_000, end: 249_000_000, name: "q44", gieStain: "gpos75" },
    ]);
    const band = findCytobandAtFraction(index, "1", 0.495);
    assert.equal(band?.name, "p11.1");
    assert.equal(
        formatCytobandTooltip("chr1", band),
        "chr1 · p11.1 · centromere (121.50 Mb – 125.00 Mb)",
    );
    assert.equal(findCytobandAtFraction(index, "chrM", 0.5), undefined);
});

test("decodeTrackLabel unescapes HTML-encoded track names", () => {
    assert.equal(decodeTrackLabel("sample&#38;1&#39;s.bam"), "sample&1's.bam");
});

test("renderTrackBar renders toggle pills and Add track button", () => {
    const bar = { innerHTML: "", hidden: true };
    renderTrackBar(bar, [
        { id: "track-1", label: "reads.bam", track: {}, visible: true },
        { id: "track-2", label: "RefSeq gene spans", track: {}, visible: false },
    ], {
        canAddTrack: true,
        addTrackLabel: "Add track",
        addTrackTooltip: "Add another track",
        hideLabel: "Hide %{track}",
        showLabel: "Show %{track}",
    });
    assert.equal(bar.hidden, false);
    assert.match(bar.innerHTML, /data-track-toggle="track-1" aria-pressed="true"/);
    assert.match(bar.innerHTML, /data-track-toggle="track-2" aria-pressed="false"/);
    assert.match(bar.innerHTML, /data-add-track/);
});

test("renderTrackBar preserves focus on the toggled track button across rerenders", (t) => {
    class FakeHTMLElement {
        dataset = {};
        hasAttribute() { return false; }
        focus() { focusedSelector = this.selector; }
    }
    const prevDocument = globalThis.document;
    const prevHTMLElement = globalThis.HTMLElement;
    t.after(() => {
        globalThis.document = prevDocument;
        globalThis.HTMLElement = prevHTMLElement;
    });
    let focusedSelector = "";
    const activeButton = new FakeHTMLElement();
    activeButton.dataset = { trackToggle: "track-2" };
    globalThis.HTMLElement = FakeHTMLElement;
    globalThis.document = { activeElement: activeButton };
    const bar = {
        innerHTML: "",
        hidden: true,
        contains: (el) => el === activeButton,
        querySelector: (selector) => {
            const replacement = new FakeHTMLElement();
            replacement.selector = selector;
            return replacement;
        },
    };
    renderTrackBar(bar, [
        { id: "track-1", label: "reads.bam", track: {}, visible: true },
        { id: "track-2", label: "RefSeq gene spans", track: {}, visible: false },
    ], {
        canAddTrack: false,
        addTrackLabel: "Add track",
        addTrackTooltip: "Add another track",
        hideLabel: "Hide %{track}",
        showLabel: "Show %{track}",
    });
    assert.equal(focusedSelector, '[data-track-toggle="track-2"]');
});

test("renderLibraryTrackList filters groups and disables already-loaded or online-only tracks", () => {
    const container = { innerHTML: "" };
    const groups = [
        {
            id: "alice",
            label: "Alice",
            tracks: [
                { name: "alice.bam", path: "C:\\lib\\alice.bam", kind: "BAM", build: "GRCh38", status: "ready" },
                { name: "alice.vcf.gz", path: "C:\\lib\\alice.vcf.gz", kind: "VCF", status: "online_only" },
            ],
        },
        {
            id: "bob",
            label: "Bob",
            tracks: [
                { name: "bob.cram", path: "C:\\lib\\bob.cram", kind: "CRAM", build: "GRCh37", status: "ready" },
            ],
        },
    ];
    const labels = {
        title: "Add track",
        filterPlaceholder: "Filter",
        loading: "Loading",
        empty: "No tracks",
        loaded: "Loaded",
        onlineOnly: "Online only",
        needsFix: "Needs index",
        close: "Close",
    };
    renderLibraryTrackList(container, groups, new Set(["c:\\lib\\alice.bam"]), "", labels);
    assert.match(container.innerHTML, /Alice/);
    assert.match(container.innerHTML, /Bob/);
    assert.match(container.innerHTML, /alice\.bam.*Loaded/s);
    assert.match(container.innerHTML, /Online only/);

    renderLibraryTrackList(container, groups, new Set(), "cram", labels);
    assert.doesNotMatch(container.innerHTML, /Alice/);
    assert.match(container.innerHTML, /bob\.cram/);
});

test("empty viewer track searches announce their qualified absence", () => {
    const container = { innerHTML: "" };
    renderLibraryTrackList(container, [], new Set(), "missing", { empty: "Not found among the listed people and files." });
    assert.match(container.innerHTML, /role="status"/);
    assert.match(container.innerHTML, /Not found among the listed people and files\./);
});
