// Linux regression shim: one record-formatting failure before file IO.
// This deliberately bypasses htslib's sticky disk-error state.
#define _GNU_SOURCE
#include <dlfcn.h>
#include <errno.h>
#include <unistd.h>

int bcf_write(void* file, void* header, void* record) {
  static int failed = 0;
  if (!failed) {
    failed = 1;
    static const char marker[] = "INJECTED_VCF_WRITE_EINVAL\n";
    write(STDERR_FILENO, marker, sizeof(marker) - 1);
    errno = EINVAL;
    return -1;
  }
  int (*real_write)(void*, void*, void*) = dlsym(RTLD_NEXT, "bcf_write");
  return real_write(file, header, record);
}
