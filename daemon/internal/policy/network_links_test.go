package policy

import (
	"errors"
	"strings"
	"testing"
)

func TestNetworkModeRankAndActivityPolicy(t *testing.T) {
	t.Parallel()
	resolved := Default()

	if resolved.NetworkModeRank(NetworkModeOff) != 0 ||
		resolved.NetworkModeRank(NetworkModeLow) != 1 ||
		resolved.NetworkModeRank(NetworkModeFull) != 2 ||
		resolved.NetworkModeRank(NetworkMode("unknown")) != 0 {
		t.Fatalf("unexpected network mode ranking")
	}

	if got := resolved.MoreRestrictiveNetworkMode(NetworkModeFull, NetworkModeLow); got != NetworkModeLow {
		t.Fatalf("MoreRestrictiveNetworkMode(full, low) = %q, want low", got)
	}
	if got := resolved.MoreRestrictiveNetworkMode(NetworkModeLow, NetworkModeOff); got != NetworkModeOff {
		t.Fatalf("MoreRestrictiveNetworkMode(low, off) = %q, want off", got)
	}

	// Pending consent stays strictly offline.
	pending := NetworkSettings{
		Consent:           DesktopConsentPending,
		AllowUpdateChecks: true,
		Mode:              NetworkPreferenceFull,
		DetectedCost:      NetworkCostUnconstrained,
	}
	if got := resolved.EffectiveNetworkMode(pending); got != NetworkModeOff {
		t.Fatalf("pending EffectiveNetworkMode = %q, want off", got)
	}
	for _, activity := range []NetworkActivity{
		NetworkActivityExplicit,
		NetworkActivityExternal,
		NetworkActivityStartupSetup,
		NetworkActivityStartupUpdate,
		NetworkActivityStartupDownload,
	} {
		if resolved.NetworkAllowed(pending, activity) {
			t.Fatalf("pending consent must block activity %q", activity)
		}
		err := resolved.RequireNetworkActivity(pending, activity)
		if !errors.Is(err, ErrNetworkActivityDenied) {
			t.Fatalf("RequireNetworkActivity(pending, %q) = %v, want ErrNetworkActivityDenied", activity, err)
		}
	}

	// Accepted + off blocks external links but allows explicit user confirmation.
	acceptedOff := NetworkSettings{
		Consent:           DesktopConsentAccepted,
		AllowUpdateChecks: true,
		Mode:              NetworkPreferenceOff,
		DetectedCost:      NetworkCostUnconstrained,
	}
	if !resolved.NetworkAllowed(acceptedOff, NetworkActivityExplicit) {
		t.Fatalf("accepted + off should allow explicit activity")
	}
	if resolved.NetworkAllowed(acceptedOff, NetworkActivityExternal) {
		t.Fatalf("accepted + off must block external links")
	}

	// Accepted + low allows external links and small update checks, not startup setup/download.
	acceptedLow := NetworkSettings{
		Consent:           DesktopConsentAccepted,
		AllowUpdateChecks: true,
		Mode:              NetworkPreferenceLow,
		DetectedCost:      NetworkCostConstrained,
	}
	if !resolved.NetworkAllowed(acceptedLow, NetworkActivityExternal) {
		t.Fatalf("accepted + low should allow external activity")
	}
	if !resolved.NetworkAllowed(acceptedLow, NetworkActivityStartupUpdate) {
		t.Fatalf("accepted + low with allowUpdateChecks should allow startup-update")
	}
	if resolved.NetworkAllowed(acceptedLow, NetworkActivityStartupSetup) {
		t.Fatalf("accepted + low must block startup-setup")
	}
	if resolved.NetworkAllowed(acceptedLow, NetworkActivityStartupDownload) {
		t.Fatalf("accepted + low must block startup-download")
	}

	// Deferred + automatic unconstrained allows external links, not automatic startup-setup.
	deferredAuto := NetworkSettings{
		Consent:           DesktopConsentDeferred,
		AllowUpdateChecks: false,
		Mode:              NetworkPreferenceAutomatic,
		DetectedCost:      NetworkCostUnconstrained,
	}
	if got := resolved.EffectiveNetworkMode(deferredAuto); got != NetworkModeFull {
		t.Fatalf("deferred automatic unconstrained = %q, want full", got)
	}
	if !resolved.NetworkAllowed(deferredAuto, NetworkActivityExternal) {
		t.Fatalf("deferred + full should allow external activity")
	}
	if resolved.NetworkAllowed(deferredAuto, NetworkActivityStartupSetup) {
		t.Fatalf("deferred consent must hold back startup-setup")
	}
}

func TestDocsLearnAndExternalToolAllowlists(t *testing.T) {
	t.Parallel()
	resolved := Default()

	// Owner-approved call #6: wgse.bio accepted, stale wgsextract.github.io rejected.
	if u, ok := resolved.LearnDocURL("https://wgse.bio/wgsextract-cli/install.html"); !ok || u.String() != "https://wgse.bio/wgsextract-cli/install.html" {
		t.Fatalf("canonical install.html must be accepted, got ok=%v u=%v", ok, u)
	}
	if _, ok := resolved.LearnDocURL("https://wgsextract.github.io/wgsextract-cli/install.html"); ok {
		t.Fatalf("stale wgsextract.github.io install.html must be rejected")
	}
	if _, ok := resolved.AllowedExternalURL("https://wgsextract.github.io/wgsextract-cli/install.html"); ok {
		t.Fatalf("AllowedExternalURL must reject stale wgsextract.github.io")
	}

	if got := resolved.DocURL("docs/privacy.md", ""); got != "https://wgse.bio/wgsextract-cli/docs/privacy.html" {
		t.Fatalf("DocURL(docs/privacy.md) = %q", got)
	}
	if got := resolved.DocURL("gui/docs/genome-viewer.md", "reads"); got != "https://wgse.bio/wgsextract-cli/app/docs/genome-viewer.html#reads" {
		t.Fatalf("DocURL(gui/docs/genome-viewer.md) = %q", got)
	}
	if u, ok := resolved.DiagnosticDocURL("https://wgse.bio/wgsextract-cli/docs/error-codes.html#low_coverage"); !ok || u.Fragment != "low_coverage" {
		t.Fatalf("DiagnosticDocURL valid failed: ok=%v u=%v", ok, u)
	}
	if _, ok := resolved.DiagnosticDocURL("https://wgse.bio/wgsextract-cli/docs/error-codes.html#BadCode"); ok {
		t.Fatalf("DiagnosticDocURL must reject uppercase fragment")
	}

	if u, ok := resolved.CertificationEvidenceURL("bam info"); !ok || u.String() != "https://wgse.bio/wgsextract-cli/certification.html#command-bam-info" {
		t.Fatalf("CertificationEvidenceURL = %v (ok=%v)", u, ok)
	}

	if u, ok := resolved.GeneIobioURL("BRCA1", "hg38"); !ok || u.String() != "https://gene.iobio.io/?build=GRCh38&gene=BRCA1" {
		t.Fatalf("GeneIobioURL = %v (ok=%v)", u, ok)
	}
	if _, ok := resolved.GeneIobioURL("BRCA1", "t2t"); ok {
		t.Fatalf("GeneIobioURL must reject unsupported build t2t")
	}
}

func TestLineageLinksParityWithPythonAndGUI(t *testing.T) {
	t.Parallel()
	resolved := Default()

	// RFC 3986 encoding parity.
	if got := EncodeHaplogroup("H1a+152"); got != "H1a%2B152" {
		t.Fatalf("EncodeHaplogroup(H1a+152) = %q", got)
	}
	if got := EncodeHaplogroup("L3b'f"); got != "L3b%27f" {
		t.Fatalf("EncodeHaplogroup(L3b'f) = %q", got)
	}
	if got := EncodeHaplogroup("R-M269*(xR-L23)"); got != "R-M269%2A%28xR-L23%29" {
		t.Fatalf("EncodeHaplogroup(R-M269*(xR-L23)) = %q", got)
	}

	// Owner-approved call #4: YFull + HRAS + FTDNA parity for both Y and mtDNA.
	yLinks := resolved.LineageExternalLinks(LineageKindY, "J-ZS241")
	wantY := []LineageExternalLink{
		{ID: "yfull", Label: "YFull", Href: "https://www.yfull.com/tree/J-ZS241/"},
		{ID: "hras", Label: "HRAS", Href: "https://hras.yseq.net/?dna_type=y&hg=J-ZS241"},
		{ID: "ftdna", Label: "FTDNA", Href: "https://discover.familytreedna.com/y-dna/J-ZS241/classic"},
	}
	if len(yLinks) != len(wantY) {
		t.Fatalf("len(yLinks) = %d, want %d", len(yLinks), len(wantY))
	}
	for i := range wantY {
		if yLinks[i] != wantY[i] {
			t.Fatalf("yLinks[%d] = %+v, want %+v", i, yLinks[i], wantY[i])
		}
		if u, ok := resolved.LineageLinkURL(yLinks[i].Href); !ok || u.String() != yLinks[i].Href {
			t.Fatalf("LineageLinkURL rejected generated link %q", yLinks[i].Href)
		}
	}

	mtLinks := resolved.LineageExternalLinks(LineageKindMt, "H1a+152")
	wantMt := []LineageExternalLink{
		{ID: "phylotree", Label: "PhyloTree", Href: "https://www.phylotree.org/tree/R0.htm"},
		{ID: "hras", Label: "HRAS mtDNA", Href: "https://hras.yseq.net/?dna_type=mt&hg=H1a%2B152"},
		{ID: "ftdna", Label: "FTDNA mtDNA", Href: "https://discover.familytreedna.com/mtdna/H1a%2B152/classic"},
	}
	if len(mtLinks) != len(wantMt) {
		t.Fatalf("len(mtLinks) = %d, want %d", len(mtLinks), len(wantMt))
	}
	for i := range wantMt {
		if mtLinks[i] != wantMt[i] {
			t.Fatalf("mtLinks[%d] = %+v, want %+v", i, mtLinks[i], wantMt[i])
		}
		if u, ok := resolved.AllowedExternalURL(mtLinks[i].Href); !ok || u.String() != mtLinks[i].Href {
			t.Fatalf("AllowedExternalURL rejected generated mt link %q", mtLinks[i].Href)
		}
	}

	// Tree-specific links match Python tree_links_for.
	if ftdnaOnly := resolved.LineageExternalLinksForTree(LineageKindMt, "mitotree-rcrs", "H1a"); len(ftdnaOnly) != 1 || ftdnaOnly[0].ID != "ftdna" || !strings.HasSuffix(ftdnaOnly[0].Href, "/classic") {
		t.Fatalf("mitotree-rcrs links = %+v, want single ftdna /classic link", ftdnaOnly)
	}
	if mlOnly := resolved.LineageExternalLinksForTree(LineageKindMt, "mitoleaf-rcrs", "H1a"); len(mlOnly) != 1 || mlOnly[0].ID != "mitoleaf" {
		t.Fatalf("mitoleaf-rcrs links = %+v, want single mitoleaf link", mlOnly)
	} else if u, ok := resolved.AllowedExternalURL(mlOnly[0].Href); !ok || u.String() != mlOnly[0].Href {
		t.Fatalf("AllowedExternalURL rejected mitoleaf link %q", mlOnly[0].Href)
	}
	if isoggOnly := resolved.LineageExternalLinksForTree(LineageKindY, "isogg", "R-M269"); len(isoggOnly) != 1 || isoggOnly[0].ID != "isogg" || isoggOnly[0].Href != "https://isogg.org/tree/ISOGG_HapgrpR.html" {
		t.Fatalf("isogg links = %+v, want single isogg top-level link", isoggOnly)
	} else if u, ok := resolved.AllowedExternalURL(isoggOnly[0].Href); !ok || u.String() != isoggOnly[0].Href {
		t.Fatalf("AllowedExternalURL rejected isogg link %q", isoggOnly[0].Href)
	}

	// Unknown/oversized/unsafe haplogroups produce zero links.
	for _, bad := range []string{"", "   ", "NA", "Unknown", "-", ".", "..", "?", "R-M269\n", strings.Repeat("A", 129)} {
		if links := resolved.LineageExternalLinks(LineageKindY, bad); len(links) != 0 {
			t.Fatalf("expected empty links for %q, got %+v", bad, links)
		}
	}

	// Strict allowlist rejects altered/downgraded/unknown URLs.
	for _, badURL := range []string{
		"http://www.yfull.com/tree/J-ZS241/",
		"https://www.yfull.com/tree/J-ZS241/?sample=private",
		"https://www.yfull.com/tree/J-ZS241/#frag",
		"https://www.yfull.com/tree/NA/",
		"https://hras.yseq.net/?dna_type=y&hg=J-ZS241&sample=private",
		"https://discover.familytreedna.com/y-dna/J-ZS241/classic?sample=private",
		"https://discover.familytreedna.com/y-dna/Unknown/classic",
	} {
		if _, ok := resolved.LineageLinkURL(badURL); ok {
			t.Fatalf("LineageLinkURL must reject %q", badURL)
		}
	}
}
