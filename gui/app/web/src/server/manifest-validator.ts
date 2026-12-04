import { resultDocumentFormats } from "../../../shared/result-document.js";
import { setupPlatformAlias } from "../../../shared/setup-platforms.js";
import { isSetupStepKind, scriptSetupStepKinds, setupStepKinds } from "../../../shared/setup-step-kinds.js";
import type { BundleManifest, BundlePage, PageSection, SetupStep } from "../../../shared/types.js";
import {
    BundleValidationError,
    requireNonEmpty,
    validateConditions,
    validateDataSource,
    validateRelativePath,
    validateTextIcon,
    validateUniqueIDs,
    validateUniqueValues,
} from "./manifest-validation.js";
import { validateAction, validateControl } from "./manifest-validator-controls.js";


/** Checks a loaded manifest (with page files already inlined) against the rules in devdocs/schema. */
export function validateManifest(manifest: BundleManifest): void {
    requireNonEmpty(manifest.id, "id");
    if (manifest.version != null) {
        requireNonEmpty(manifest.version, "version");
    }
    requireNonEmpty(manifest.displayName, "displayName");
    requireNonEmpty(manifest.summary, "summary");
    if (manifest.iconPath != null) {
        validateRelativePath(manifest.iconPath, "iconPath");
    }
    validateTextIcon(manifest.textIcon, "textIcon");

    if (!Array.isArray(manifest.pages) || manifest.pages.length === 0) {
        throw new BundleValidationError("Bundle manifest must define at least one page.");
    }
    validateUniqueIDs(manifest.pages, "pages");
    validateUniqueValues(pageFiles(manifest), "pages");
    validateExitCodeReference(manifest);
    validateJobServer(manifest);
    validateResultDocument(manifest);
    validatePrerequisites(manifest);
    validateSelection(manifest);
    validateSetupSteps(manifest.setup?.steps, "setup.steps");
    validateSetupSteps(manifest.uninstall?.steps, "uninstall.steps");
    const pageIDs = new Set(manifest.pages.map((page) => page.id));
    for (const page of manifest.pages) {
        validatePage(page);
        for (const section of page.sections ?? []) {
            if (section.pageLink == null) continue;
            requireNonEmpty(section.title, `${page.id}.${section.id}.title`);
            if (!pageIDs.has(section.pageLink)) {
                throw new BundleValidationError(`Unknown page link: ${page.id}.${section.id} → ${section.pageLink}`);
            }
        }
    }
}

function pageFiles(manifest: BundleManifest): string[] {
    return Array.isArray(manifest.pageFiles) ? manifest.pageFiles.map(String) : [];
}

function validateExitCodeReference(manifest: BundleManifest): void {
    const entries = manifest.exitCodeReference ?? [];
    validateUniqueValues(entries.map((entry) => String(entry.code)), "exitCodeReference");
    for (const entry of entries) {
        requireNonEmpty(entry.title, `exitCodeReference.${entry.code}.title`);
        requireNonEmpty(entry.summary, `exitCodeReference.${entry.code}.summary`);
    }
}

function validateSelection(manifest: BundleManifest): void {
    const selection = manifest.selection;
    if (selection == null) {
        return;
    }
    requireNonEmpty(selection.field, "selection.field");
    if (selection.page != null && !manifest.pages.some((page) => page.id === selection.page)) {
        throw new BundleValidationError(`Invalid selection.page: no page '${selection.page}'.`);
    }
    if (selection.clearFields != null && !(Array.isArray(selection.clearFields) && selection.clearFields.every((id) => typeof id === "string" && id.trim()))) {
        throw new BundleValidationError("Invalid selection.clearFields: expected an array of field ids.");
    }
}

function validateJobServer(manifest: BundleManifest): void {
    const jobServer = manifest.jobServer;
    if (jobServer == null) {
        return;
    }
    requireNonEmpty(jobServer.command?.executable, "jobServer.command.executable");
    const timeout = jobServer.startupTimeoutSeconds;
    if (timeout != null && (typeof timeout !== "number" || !(timeout > 0))) {
        throw new BundleValidationError("Invalid jobServer.startupTimeoutSeconds: expected a positive number.");
    }
}

function validateResultDocument(manifest: BundleManifest): void {
    const spec = manifest.resultDocument;
    if (spec == null) {
        return;
    }
    if (!(resultDocumentFormats as readonly string[]).includes(spec.format)) {
        throw new BundleValidationError(`Invalid resultDocument.format: expected one of ${resultDocumentFormats.join(", ")}.`);
    }
    if (!Array.isArray(spec.executables) || spec.executables.length === 0) {
        throw new BundleValidationError("Invalid resultDocument.executables: expected at least one executable.");
    }
    spec.executables.forEach((executable, index) => requireNonEmpty(executable, `resultDocument.executables.${index}`));
    if (spec.arguments != null && !(Array.isArray(spec.arguments) && spec.arguments.every((argument) => typeof argument === "string"))) {
        throw new BundleValidationError("Invalid resultDocument.arguments: expected an array of strings.");
    }
    if (spec.cardArguments != null && !(Array.isArray(spec.cardArguments) && spec.cardArguments.every((argument) => typeof argument === "string"))) {
        throw new BundleValidationError("Invalid resultDocument.cardArguments: expected an array of strings.");
    }
}

function validatePrerequisites(manifest: BundleManifest): void {
    const spec = manifest.prerequisites;
    if (spec == null) {
        return;
    }
    requireNonEmpty(spec.command?.executable, "prerequisites.command.executable");
    if (!isStringArray(spec.command.arguments ?? [])) {
        throw new BundleValidationError("Invalid prerequisites.command.arguments: expected an array of strings.");
    }
    const executables = spec.executables;
    if (executables == null || typeof executables !== "object" || Array.isArray(executables) || Object.keys(executables).length === 0) {
        throw new BundleValidationError("Invalid prerequisites.executables: expected an object naming at least one executable.");
    }
    for (const [executable, prefix] of Object.entries(executables)) {
        if (!isStringArray(prefix)) {
            throw new BundleValidationError(`Invalid prerequisites.executables.${executable}: expected an array of strings.`);
        }
    }
    for (const [kind, label] of Object.entries(spec.kindLabels ?? {})) {
        requireNonEmpty(label, `prerequisites.kindLabels.${kind}`);
    }
}

function isStringArray(value: unknown): value is string[] {
    return Array.isArray(value) && value.every((item) => typeof item === "string");
}

function validateSetupSteps(steps: SetupStep[] | undefined, scope: string): void {
    validateUniqueIDs(steps, scope);
    for (const [index, step] of (steps ?? []).entries()) {
        const base = `${scope}.${step.id}`;
        const indexedBase = `${scope}.${index}`;
        requireNonEmpty(step.id, `${base}.id`);
        requireNonEmpty(step.label, `${base}.label`);
        requireNonEmpty(step.value, `${base}.value`);
        if (!isSetupStepKind(step.kind)) {
            throw new BundleValidationError(`Invalid ${base}.kind: expected one of ${setupStepKinds.join(", ")}.`);
        }
        if (scriptSetupStepKinds.has(step.kind)) {
            validateRelativePath(step.value, `${base}.value`);
        }
        if (step.workingDirectory != null) {
            validateRelativePath(step.workingDirectory, `${base}.workingDirectory`);
        }
        for (const key of ["toolName", "toolVersion", "installedVersionFile", "legacyPixiVersionFile"] as const) {
            if (step[key] != null) {
                requireNonEmpty(step[key], `${base}.${key}`);
            }
        }
        if (step.toolVersionFile != null) {
            validateRelativePath(step.toolVersionFile, `${base}.toolVersionFile`);
        }
        if (step.installedVersionFile && !step.toolVersion && !step.toolVersionFile) {
            throw new BundleValidationError(`Invalid ${base}.installedVersionFile: requires an expected tool version.`);
        }
        if (step.requiresAdmin != null && typeof step.requiresAdmin !== "boolean") {
            throw new BundleValidationError(`Invalid ${indexedBase}.requiresAdmin: expected a boolean.`);
        }
        validateSetupPlatforms(step, indexedBase);
    }
}

function validateSetupPlatforms(step: SetupStep, stepPath: string): void {
    if (step.platforms == null) {
        return;
    }
    if (!Array.isArray(step.platforms)) {
        throw new BundleValidationError(`Invalid ${stepPath}.platforms: expected an array.`);
    }
    step.platforms.forEach((platform, index) => {
        if (setupPlatformAlias(String(platform)) == null) {
            throw new BundleValidationError(`Unsupported setup platform at ${stepPath}.platforms.${index}: ${platform}`);
        }
    });
}

function validatePage(page: BundlePage): void {
    const base = `pages.${page.id}`;
    requireNonEmpty(page.id, `${base}.id`);
    requireNonEmpty(page.title, `${base}.title`);
    requireNonEmpty(page.summary, `${base}.summary`);
    validateTextIcon(page.textIcon, `${base}.textIcon`);
    if (!Array.isArray(page.sections) || page.sections.length === 0) {
        throw new BundleValidationError(`Page '${page.id}' must define at least one section.`);
    }
    validateUniqueIDs(page.sections, `${base}.sections`);
    for (const section of page.sections) {
        validateSection(section, page.id);
    }
}

function validateSection(section: PageSection, pageID: string): void {
    const base = `pages.${pageID}.sections.${section.id}`;
    requireNonEmpty(section.id, `${base}.id`);
    validateTextIcon(section.textIcon, `${base}.textIcon`);
    validateConditions(section.visibleWhen, `${base}.visibleWhen`);
    if (section.dataSource != null) {
        validateDataSource(section.dataSource, `${base}.dataSource`);
    }
    validateUniqueIDs(section.controls, `${base}.controls`);
    validateUniqueIDs(section.actions, `${base}.actions`);
    for (const control of section.controls ?? []) {
        validateControl(control, base);
    }
    for (const action of section.actions ?? []) {
        validateAction(action, `${base}.actions.${action.id}`);
    }
}
