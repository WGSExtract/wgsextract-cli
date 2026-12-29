// Link with omp_fp_state.cc, --wrap=omp_pause_resource_all and --wrap=GOMP_parallel.
// Reject missing shutdown or restarted workers without waiting for a race.
#include <omp.h>
#include <cstdio>
#include <cstdlib>

static bool hard_shutdown_requested = false;

extern "C" int __real_omp_pause_resource_all(omp_pause_resource_t kind);

extern "C" int __wrap_omp_pause_resource_all(omp_pause_resource_t kind) {
    hard_shutdown_requested = kind == omp_pause_hard;
    return __real_omp_pause_resource_all(kind);
}

// GCC lowers this probe's parallel regions to this libgomp entry point.
extern "C" void __real_GOMP_parallel(void (*fn)(void*), void* data,
                                     unsigned num_threads, unsigned flags);

extern "C" void __wrap_GOMP_parallel(void (*fn)(void*), void* data,
                                     unsigned num_threads, unsigned flags) {
    if (hard_shutdown_requested) {
        std::fputs("FP probe started a parallel region after worker shutdown\n", stderr);
        std::_Exit(1);
    }
    __real_GOMP_parallel(fn, data, num_threads, flags);
}

static void __attribute__((destructor)) check_worker_shutdown() {
    if (!hard_shutdown_requested) {
        std::fputs("FP probe did not request hard OpenMP worker shutdown\n", stderr);
        std::_Exit(1);
    }
}
