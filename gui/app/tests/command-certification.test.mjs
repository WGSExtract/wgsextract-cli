import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { actionCertification } from "../dist/shared/command-certification.js";
import { localizationLabels, parseTomlStrings } from "../dist/shared/localization.js";
import { visibleActions, visibleControls, visiblePages, visibleSections } from "../dist/shared/ui-mode.js";
import { renderCertificationBadge } from "../dist/web/src/client/view/certification-badge.js";
import { loadManifestFromRoot } from "../dist/web/src/server/bundle-loader.js";

const bundle = fileURLToPath(new URL("../../examples/WGSExtract", import.meta.url));

for (const mode of ["basic", "advanced"]) {
    test(`#1974: ${mode} only shows the intended levels of CLI certification`, async () => {
        const manifest = await loadManifestFromRoot(bundle);
        const catalog = await readFile(new URL("../../resources/BuiltinStrings/strings.en.toml", import.meta.url), "utf8");
        const { certificationStrings } = localizationLabels(parseTomlStrings(catalog));
        const checked = new Set();
        const hidden = new Set();
        for (const page of visiblePages(manifest, mode)) {
            for (const section of visibleSections(page, mode)) {
                const actions = [...(section.actions ?? []), ...visibleControls(section, mode)
                    .flatMap(control => [...(control.actions ?? []), ...(control.rowActions ?? [])])];
                for (const action of visibleActions(actions, mode)) {
                    const badge = renderCertificationBadge(action, action.id, mode, certificationStrings);
                    if (!action.command && !action.serverOperation) {
                        assert.equal(badge, undefined);
                        continue;
                    }
                    const description = actionCertification(action);
                    if (action.command?.arguments?.[0] === "deps") {
                        // Tool rows: the dependency manager's level isn't the tool's.
                        assert.equal(description, undefined);
                        assert.equal(badge, undefined);
                        continue;
                    }
                    assert.ok(description,`${page.id}/${section.id}/${action.id} has no CLI certification`);
                    const { path, level } = description;
                    assert.ok(certificationStrings[`${level}.tooltip`], `No help text for ${level}`);
                    if (mode === "basic" && level !== "Experimental") {
                        assert.equal(badge, undefined, `${path} should omit its ${level} badge in Basic`);
                        hidden.add(level);
                        continue;
                    }
                    assert.ok(badge?.html.includes(`data-certification-command="${path}"`));
                    assert.ok(badge.html.includes(`>${certificationStrings[`${level}.label`]}</button>`));
                    checked.add(level);
                }
            }
        }
        assert.ok(checked.has("Experimental"));
        assert.ok((mode === "basic" ? hidden : checked).has("Tested"));
        assert.ok((mode === "basic" ? hidden : checked).has("Validated"));
    });
}
