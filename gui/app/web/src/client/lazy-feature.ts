import { errorMessage } from "./model.js";
import { captureBundleToken, isBundleTokenCurrent } from "./operations-state.js";
import { scheduleRender } from "./rerender.js";
import { state } from "./state.js";
import { appendTerminal } from "./terminal.js";
import { setTerminalVisible } from "./terminal-visibility.js";

/** Closing an overlay must not load it, or let an outstanding import reopen it. */
export function lazyFeature<T>(load: () => Promise<T>, close: (feature: T) => void) {
    let loaded: T | undefined;
    let pending: Promise<T> | undefined;
    let generation = 0;
    return {
        async run(open: (feature: T) => void | Promise<void>): Promise<void> {
            const bundle = captureBundleToken();
            const requestGeneration = generation;
            const current = () => requestGeneration === generation && isBundleTokenCurrent(bundle);
            if (!current()) return;
            try {
                if (!loaded) {
                    pending ??= load().then((feature) => {
                        loaded = feature;
                        return feature;
                    }).finally(() => { pending = undefined; });
                    await pending;
                }
                if (loaded && current()) await open(loaded);
            } catch (error) {
                if (!current()) return;
                appendTerminal("error", state.labels.terminalProcessErrorTitle, errorMessage(error));
                setTerminalVisible(true);
                scheduleRender();
            }
        },
        close() {
            generation++;
            if (loaded) close(loaded);
        },
    };
}
