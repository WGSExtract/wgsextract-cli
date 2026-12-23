import { mount } from "svelte";
import catalogue from "virtual:next-catalogue/fr/core";
import { installCatalogues, setLocale } from "../../src/locale.ts";
import FailureNotice from "../../src/jobs/FailureNotice.svelte";
import CoreSetup from "../../src/settings/CoreSetup.svelte";
import ViewerView from "../../src/routes/access/ViewerView.svelte";
installCatalogues({ fr: catalogue });
setLocale("fr");
const target = globalThis.document.querySelector("main");
if (!target) throw new Error("Missing fixture target");
if (globalThis.location.search.includes("failure")) {
  mount(FailureNotice, {
    target,
    props: { diagnostic: { code: "setup_required", message: "English API log message" } },
  });
} else if (globalThis.location.search.includes("viewer")) {
  mount(ViewerView, {
    target,
    props: { entry: { source: "library", fileId: "fixture", name: "sample.bam" }, theme: "light" },
  });
} else {
  mount(CoreSetup, {
    target,
    props: {
      settings: {
        path: "/fixture/config.toml",
        target: "/fixture/config.toml",
        values: { keep_awake: false },
        workspace: "/fixture",
        bundleWorkspace: "/fixture/app",
        ui: "next",
        workspaceRevision: "1",
        network: { mode: "full", consent: "accepted", detectedCost: "unconstrained", allowUpdateChecks: false },
      },
      finished() {},
    },
  });
}
