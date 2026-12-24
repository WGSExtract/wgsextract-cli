// Linux regression shim: one ENOSPC record write, followed by successful IO.
// This models space becoming available before Close(), unlike /dev/full.
#define _GNU_SOURCE
#include <dlfcn.h>
#include <errno.h>

int bcf_write(void* file, void* header, void* record) {
  static int failed = 0;
  if (!failed) {
    failed = 1;
    errno = ENOSPC;
    return -1;
  }
  int (*real_write)(void*, void*, void*) = dlsym(RTLD_NEXT, "bcf_write");
  return real_write(file, header, record);
}
