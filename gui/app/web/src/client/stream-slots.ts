// The local app server speaks HTTP/1.1. Leave room for Stop and other short
// requests even when every open stream is waiting on a long-running job.
const streamLimit = 4;
let active = 0;
const waiters: (() => void)[] = [];

export function reserveStream(signal?: AbortSignal): (() => void) | Promise<() => void> {
    signal?.throwIfAborted();
    if (active < streamLimit) {
        active += 1;
        return releaseStream;
    }
    return new Promise((resolve, reject) => {
        const start = () => {
            signal?.removeEventListener("abort", cancel);
            resolve(releaseStream);
        };
        const cancel = () => {
            const index = waiters.indexOf(start);
            if (index >= 0) waiters.splice(index, 1);
            reject(signal?.reason);
        };
        waiters.push(start);
        signal?.addEventListener("abort", cancel, { once: true });
    });
}

function releaseStream() {
    const next = waiters.shift();
    if (next) next();
    else active -= 1;
}
