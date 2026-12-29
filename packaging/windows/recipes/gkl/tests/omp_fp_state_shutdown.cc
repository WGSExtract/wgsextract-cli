// Link with omp_fp_state.cc and --wrap=omp_pause_resource_all. This makes
// missing worker shutdown fail deterministically, without waiting for a race.
#include <omp.h>
#include <cstdio>
#include <cstdlib>

static bool hard_shutdown_requested = false;

extern "C" int __real_omp_pause_resource_all(omp_pause_resource_t kind);

extern "C" int __wrap_omp_pause_resource_all(omp_pause_resource_t kind) {
    hard_shutdown_requested = kind == omp_pause_hard;
    return __real_omp_pause_resource_all(kind);
}

static void __attribute__((destructor)) check_worker_shutdown() {
    if (!hard_shutdown_requested) {
        std::fputs("FP probe did not request hard OpenMP worker shutdown\n", stderr);
        std::_Exit(1);
    }
}
