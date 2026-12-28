import { contextValue } from "./rendering-context.js";
import { interpolate, placeholdersIn } from "./rendering-placeholders.js";
import { visibleOptions } from "./ui-mode.js";
import type { ActionSpec, CommandContext, ConditionSpec, ControlOption, ControlSpec, LooseRecord, PageSection } from "./types.js";

export function isPrecheckReady(precheck: LooseRecord | null | undefined, context: CommandContext): boolean {
    if (!precheck?.diskSpaceGB) {
        return false;
    }
    return placeholdersIn([precheck.diskSpaceGB])
        .filter((placeholder) => placeholder.endsWith(".fileSizeGB") || placeholder.endsWith(".fileSize"))
        .every((placeholder) => {
        const fieldID = placeholder.slice(0, placeholder.lastIndexOf("."));
        return String(context.fieldValues?.[fieldID] ?? context.configValues?.[fieldID] ?? "").trim().length > 0;
    });
}

export function isActionVisible(action: ActionSpec, context: CommandContext): boolean {
    return (action.visibleWhen ?? []).every((condition) => conditionMatches(condition, context));
}
export function isSectionVisible(section: PageSection, context: CommandContext): boolean {
    return (section.visibleWhen ?? []).every((condition) => conditionMatches(condition, context));
}
export function disabledReason(action: ActionSpec, context: CommandContext, fallback = "This action is not available."): string | undefined {
    if (!(action.disabledWhen ?? []).some((condition) => conditionMatches(condition, context))) {
        return undefined;
    }
    return action.disabledTooltip ? interpolate(action.disabledTooltip, context) : fallback;
}
/** Why a checkbox option can't be chosen now, or undefined when it can. */
export function optionDisabledReason(option: ControlOption, context: CommandContext, fallback = "This option is not available."): string | undefined {
    if (!(option.disabledWhen ?? []).some((condition) => conditionMatches(condition, context))) {
        return undefined;
    }
    return option.disabledTooltip ? interpolate(option.disabledTooltip, context) : fallback;
}
/**
 * The context with the disabled options of these controls dropped, so no command passes one: a checkbox group's are
 * unchecked, and a dropdown whose choice is disabled takes its first enabled option instead (none: empty).
 */
export function withoutDisabledOptions(context: CommandContext, controls: ControlSpec[]): CommandContext {
    const original = context.checkedOptions ?? {};
    let checkedOptions = original;
    const originalFields = context.fieldValues ?? {};
    let fieldValues = originalFields;
    for (const control of controls) {
        if (control.kind !== "checkboxGroup" && control.kind !== "dropdown" && control.kind !== "radio") {
            continue;
        }
        const disabled = new Set((control.options ?? [])
            .filter((option) => optionDisabledReason(option, context) != null)
            .map((option) => option.id));
        if (control.kind === "dropdown" || control.kind === "radio") {
            const modeOptions = context.uiMode ? visibleOptions(control.options, context.uiMode) : (control.options ?? []);
            const options = modeOptions.filter((option) => (option.visibleWhen ?? []).every((condition) => conditionMatches(condition, context)));
            const enabledOptions = options.filter((option) => !disabled.has(option.id));
            const chosen = String(fieldValues[control.id] ?? control.value ?? options.find((option) => option.selected)?.id ?? "");
            if (options.length > 0 && !enabledOptions.some((option) => option.id === chosen)) {
                const defaultID = typeof control.value === "string" ? control.value : options.find((option) => option.selected)?.id ?? "";
                const fallback = enabledOptions.find((option) => option.id === defaultID)?.id ?? enabledOptions[0]?.id ?? "";
                fieldValues = { ...fieldValues, [control.id]: fallback };
            }
            continue;
        }
        if (disabled.size === 0) {
            continue;
        }
        const selected = String(checkedOptions[control.id] ?? "").split(",").filter(Boolean);
        if (selected.some((id) => disabled.has(id))) {
            checkedOptions = { ...checkedOptions, [control.id]: selected.filter((id) => !disabled.has(id)).join(",") };
        }
    }
    if (checkedOptions === original && fieldValues === originalFields) {
        return context;
    }
    return { ...context, checkedOptions, fieldValues, configValues: { ...context.configValues, ...fieldValues } };
}
export function conditionMatches(condition: ConditionSpec, context: CommandContext): boolean {
    const rawValue = contextValue(context, condition.placeholder) ?? "";
    const value = String(rawValue).trim();
    if (condition.exists != null && condition.exists !== value.length > 0) {
        return false;
    }
    if (condition.equals != null && value !== interpolate(condition.equals, context)) {
        return false;
    }
    if (condition.notEquals != null && value === interpolate(condition.notEquals, context)) {
        return false;
    }
    const includeValues = condition.in ?? [];
    if (includeValues.length > 0 && !includeValues.map((item) => interpolate(item, context)).includes(value)) {
        return false;
    }
    if ((condition.notIn ?? []).map((item) => interpolate(item, context)).includes(value)) {
        return false;
    }
    if (condition.lessThan != null && !compareNumeric(value, interpolate(condition.lessThan, context), (left, right) => left < right)) {
        return false;
    }
    if (condition.lessThanOrEqual != null &&
        !compareNumeric(value, interpolate(condition.lessThanOrEqual, context), (left, right) => left <= right)) {
        return false;
    }
    if (condition.greaterThan != null &&
        !compareNumeric(value, interpolate(condition.greaterThan, context), (left, right) => left > right)) {
        return false;
    }
    if (condition.greaterThanOrEqual != null &&
        !compareNumeric(value, interpolate(condition.greaterThanOrEqual, context), (left, right) => left >= right)) {
        return false;
    }
    return true;
}

function compareNumeric(left: unknown, right: unknown, op: (left: number, right: number) => boolean): boolean {
    const leftValue = evaluateNumeric(left);
    const rightValue = evaluateNumeric(right);
    return Number.isFinite(leftValue) && Number.isFinite(rightValue) && op(leftValue, rightValue);
}
export function evaluateNumeric(expression: unknown): number {
    const parser = new NumericParser(String(expression ?? ""));
    return parser.parse();
}
class NumericParser {
    text: string;
    index: number;
    constructor(text: string) {
        this.text = text;
        this.index = 0;
    }
    parse(): number {
        const value = this.expression();
        this.skipWhitespace();
        return this.index === this.text.length ? value : Number.NaN;
    }
    expression(): number {
        let value = this.term();
        while (true) {
            this.skipWhitespace();
            if (this.consume("+")) {
                value += this.term();
            }
            else if (this.consume("-")) {
                value -= this.term();
            }
            else {
                return value;
            }
        }
    }
    term(): number {
        let value = this.factor();
        while (true) {
            this.skipWhitespace();
            if (this.consume("*")) {
                value *= this.factor();
            }
            else if (this.consume("/")) {
                value /= this.factor();
            }
            else {
                return value;
            }
        }
    }
    factor(): number {
        this.skipWhitespace();
        if (this.consume("+")) {
            return this.factor();
        }
        if (this.consume("-")) {
            return -this.factor();
        }
        if (this.consume("(")) {
            const value = this.expression();
            return this.consume(")") ? value : Number.NaN;
        }
        return this.number();
    }
    number(): number {
        this.skipWhitespace();
        const start = this.index;
        while (/[0-9.]/.test(this.text[this.index] ?? "")) {
            this.index += 1;
        }
        return start === this.index ? Number.NaN : Number(this.text.slice(start, this.index));
    }
    consume(token: string): boolean {
        if (this.text[this.index] === token) {
            this.index += 1;
            return true;
        }
        return false;
    }
    skipWhitespace(): void {
        while (/\s/.test(this.text[this.index] ?? "")) {
            this.index += 1;
        }
    }
}
