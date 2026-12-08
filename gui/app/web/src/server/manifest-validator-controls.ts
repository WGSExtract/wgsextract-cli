import type { ActionSpec, ConfigFileSpec, ConfigSetting, ControlSpec, ServerOperationSpec } from "../../../shared/types.js";
import {
    BundleValidationError,
    requireNonEmpty,
    validateConditions,
    validateConfigFilePath,
    validateConfirmation,
    validateDataSource,
    validateRelativePath,
    validateTextIcon,
    validateUniqueIDs,
} from "./manifest-validation.js";

export function validateAction(action: ActionSpec, basePath: string): void {
    requireNonEmpty(action.id, `${basePath}.id`);
    requireNonEmpty(action.title, `${basePath}.title`);
    if (action.advancedTitle != null) {
        requireNonEmpty(action.advancedTitle, `${basePath}.advancedTitle`);
    }
    validateTextIcon(action.textIcon, `${basePath}.textIcon`);
    const hasCommand = typeof action.command?.executable === "string" && action.command.executable.trim().length > 0;
    const hasViewerInput = typeof action.viewerInput === "string" && action.viewerInput.trim().length > 0;
    if (action.viewerInput != null && !hasViewerInput) {
        throw new BundleValidationError(`Invalid ${basePath}.viewerInput: expected a non-empty control id.`);
    }
    const selection = action.checkSelection as { control?: unknown; kind?: unknown } | undefined;
    const hasSelection = selection != null;
    if (hasSelection && (typeof selection.control !== "string" || !selection.control.trim()
        || !["all", "none", "recommended"].includes(String(selection.kind)))) {
        throw new BundleValidationError(`Invalid ${basePath}.checkSelection: expected a control id and a kind of all, none or recommended.`);
    }
    const hasSetFields = action.setFields != null;
    if (hasSetFields) {
        const fields: unknown = action.setFields;
        if (typeof fields !== "object" || fields === null || Array.isArray(fields) || !Object.keys(fields).length
            || !Object.entries(fields).every(([id, value]) => id.trim() && typeof value === "string")) {
            throw new BundleValidationError(`Invalid ${basePath}.setFields: expected an object of field ids and string values.`);
        }
    }
    if (action.openPage != null && !hasSetFields) {
        throw new BundleValidationError(`Invalid ${basePath}.openPage: only an action with setFields opens a page.`);
    }
    if ([hasCommand, hasViewerInput, hasSelection, hasSetFields].filter(Boolean).length > 1) {
        throw new BundleValidationError(`Action '${action.id}' can define only one of command, viewerInput, checkSelection and setFields.`);
    }
    if (!hasCommand && !hasViewerInput && !hasSelection && !hasSetFields) {
        throw new BundleValidationError(`Action '${action.id}' must define a command executable, viewerInput, checkSelection or setFields.`);
    }
    if (action.row != null && (typeof action.row !== "number" || !Number.isInteger(action.row) || action.row < 1)) {
        throw new BundleValidationError(`Invalid ${basePath}.row: expected a positive integer.`);
    }
    validateConditions(action.visibleWhen, `${basePath}.visibleWhen`);
    validateConditions(action.disabledWhen, `${basePath}.disabledWhen`);
    validateConfirmation(action.confirm, `${basePath}.confirm`);
    if (action.serverOperation != null) {
        validateServerOperation(action.serverOperation, `${basePath}.serverOperation`);
    }
    const prerequisiteArguments: unknown = action.prerequisiteArguments;
    if (prerequisiteArguments != null && !(Array.isArray(prerequisiteArguments) && prerequisiteArguments.every((argument) => typeof argument === "string"))) {
        throw new BundleValidationError(`Invalid ${basePath}.prerequisiteArguments: expected an array of strings.`);
    }
    if (action.primaryInput != null) {
        requireNonEmpty(action.primaryInput, `${basePath}.primaryInput`);
    }
    if (action.resultCard != null && typeof action.resultCard !== "boolean") {
        throw new BundleValidationError(`Invalid ${basePath}.resultCard: expected true or false.`);
    }
    if (action.quiet != null && typeof action.quiet !== "boolean") {
        throw new BundleValidationError(`Invalid ${basePath}.quiet: expected true or false.`);
    }
    if (action.quiet === true && !hasCommand) {
        throw new BundleValidationError(`Invalid ${basePath}.quiet: only an action with a command runs quietly.`);
    }
    const openOutput: unknown = action.openOutput;
    if (openOutput != null && !(Array.isArray(openOutput) && openOutput.length > 0 && openOutput.every((role) => typeof role === "string" && role.trim()))) {
        throw new BundleValidationError(`Invalid ${basePath}.openOutput: expected a non-empty array of output roles.`);
    }
}

function validateServerOperation(operation: ServerOperationSpec, basePath: string): void {
    // The operation becomes part of the job server URL, so only plain path segments are allowed.
    if (typeof operation.operation !== "string" || !/^[A-Za-z0-9_-]+(\/[A-Za-z0-9_-]+)*$/.test(operation.operation)) {
        throw new BundleValidationError(`Invalid ${basePath}.operation: expected names separated by '/'.`);
    }
    const parameters: unknown = operation.parameters;
    if (parameters != null && (typeof parameters !== "object" || Array.isArray(parameters))) {
        throw new BundleValidationError(`Invalid ${basePath}.parameters: expected an object.`);
    }
}

export function validateControl(control: ControlSpec, sectionPath: string): void {
    const basePath = `${sectionPath}.controls.${control.id}`;
    validateConditions(control.visibleWhen, `${basePath}.visibleWhen`);
    requireNonEmpty(control.id, `${basePath}.id`);
    requireNonEmpty(control.label, `${basePath}.label`);
    if (control.persist != null && typeof control.persist !== "boolean") {
        throw new BundleValidationError(`Invalid ${basePath}.persist: expected true or false.`);
    }
    validateUniqueIDs(control.options, `${basePath}.options`);
    for (const option of control.options ?? []) {
        validateConditions(option.disabledWhen, `${basePath}.options.${option.id}.disabledWhen`);
    }
    validateUniqueIDs(control.columns, `${basePath}.columns`);
    validateUniqueIDs(control.rows, `${basePath}.rows`);
    validateUniqueIDs(control.rowActions, `${basePath}.rowActions`);
    validateUniqueIDs(control.settings, `${basePath}.settings`);
    if (control.rowTemplate != null) {
        requireNonEmpty(control.rowTemplate.id, `${basePath}.rowTemplate.id`);
    }
    if (control.dataSource != null) {
        validateDataSource(control.dataSource, `${basePath}.dataSource`);
    }
    if (control.configFile != null) {
        validateConfigFile(control.configFile, basePath);
    }
    for (const column of control.columns ?? []) {
        requireNonEmpty(column.title, `${basePath}.columns.${column.id}.title`);
    }
    for (const rowAction of control.rowActions ?? []) {
        validateAction(rowAction, `${basePath}.rowActions.${rowAction.id}`);
    }
    for (const setting of control.settings ?? []) {
        validateSetting(setting, `${basePath}.settings.${setting.id}`);
    }
}

function validateConfigFile(configFile: ConfigFileSpec, basePath: string): void {
    requireNonEmpty(configFile.path, `${basePath}.configFile.path`);
    validateConfigFilePath(configFile.path, `${basePath}.configFile.path`);
    if (configFile.previousPaths != null) {
        if (!Array.isArray(configFile.previousPaths)) {
            throw new BundleValidationError(`${basePath}.configFile.previousPaths must be an array of paths.`);
        }
        configFile.previousPaths.forEach((previous, index) => {
            requireNonEmpty(previous, `${basePath}.configFile.previousPaths.${index}`);
            validateConfigFilePath(previous, `${basePath}.configFile.previousPaths.${index}`);
        });
    }
    const script = configFile.bootstrap?.script;
    if (script == null) {
        return;
    }
    requireNonEmpty(script.path, `${basePath}.configFile.bootstrap.script.path`);
    validateRelativePath(script.path, `${basePath}.configFile.bootstrap.script.path`);
    if (script.workingDirectory != null) {
        validateRelativePath(script.workingDirectory, `${basePath}.configFile.bootstrap.script.workingDirectory`);
    }
}

function validateSetting(setting: ConfigSetting, basePath: string): void {
    requireNonEmpty(setting.key, `${basePath}.key`);
    requireNonEmpty(setting.label, `${basePath}.label`);
    validateUniqueIDs(setting.options, `${basePath}.options`);
    if (setting.dataSource != null) {
        validateDataSource(setting.dataSource, `${basePath}.dataSource`);
    }
}
