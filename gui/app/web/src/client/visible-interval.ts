/** Display-only clocks stop waking the renderer while hidden, then catch up from wall time on return.
 * Streams, job state, saves and cancellation must not use this timer.
 */
export function startVisibleInterval(update: () => void, delay: number, doc: Document = document): () => void {
    let timer: ReturnType<typeof setInterval> | undefined;
    let stopped = false;
    const pause = () => {
        if (timer !== undefined) clearInterval(timer);
        timer = undefined;
    };
    const start = () => {
        if (!stopped && !doc.hidden && timer === undefined) timer = setInterval(update, delay);
    };
    const visibilityChanged = () => {
        pause();
        if (!doc.hidden && !stopped) {
            update();
            start();
        }
    };
    doc.addEventListener?.("visibilitychange", visibilityChanged);
    start();
    return () => {
        stopped = true;
        pause();
        doc.removeEventListener?.("visibilitychange", visibilityChanged);
    };
}
