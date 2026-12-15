/**
 * Stops a running Setup and resolves once it has ended, so an app update never installs over a Setup still changing
 * the CLI runtime. Setup registers how it stops; the updater only calls this, which keeps the two modules apart.
 * Without a running Setup there is nothing to wait for, and the result is undefined.
 */
type SetupStopper = () => Promise<void> | undefined;

let stopper: SetupStopper | null = null;

export function registerSetupStopper(stop: SetupStopper | null): SetupStopper | null {
    const previous = stopper;
    stopper = stop;
    return previous;
}

export function stopRunningSetup() {
    return stopper?.();
}
