// Linux test shim: fail exactly one kernel-facing output write with ENOSPC.
#define _GNU_SOURCE
#define _LARGEFILE64_SOURCE
#include <dlfcn.h>
#include <errno.h>
#include <stdio.h>
#include <stdint.h>
#include <sys/stat.h>
#include <sys/uio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

static int failed;
static int prefix_written;
static int matches(int fd) {
  const char* target = getenv("WGSE_TEST_FAIL_OUTPUT");
  if (!target) return 0;
  char link[64], path[4096];
  snprintf(link, sizeof(link), "/proc/self/fd/%d", fd);
  ssize_t n = readlink(link, path, sizeof(path) - 1);
  if (n < 0) return 0;
  path[n] = '\0';
  return strcmp(path, target) == 0;
}

static void report(const char* message) {
  ssize_t (*real_write)(int, const void*, size_t) = dlsym(RTLD_NEXT, "write");
  real_write(STDERR_FILENO, message, strlen(message));
}

static int inject(int fd) {
  if (getenv("WGSE_TEST_FAIL_CLOSE") || getenv("WGSE_TEST_TRUNCATE_BYTES") ||
      getenv("WGSE_TEST_EMPTY_SPOOL") || !matches(fd) ||
      !__sync_bool_compare_and_swap(&failed, 0, 1)) return 0;
  report("INJECTED_ONE_ENOSPC_AT_OUTPUT_FD\n");
  errno = ENOSPC;
  return 1;
}

ssize_t write(int fd, const void* buffer, size_t size) {
  ssize_t (*real_write)(int, const void*, size_t) = dlsym(RTLD_NEXT, "write");
  // Complete one raw TFRecord, then let the retry receive ENOSPC. This
  // produces a syntactically valid, nonempty but incomplete intermediate.
  if (getenv("WGSE_TEST_RECORD_PREFIX") && matches(fd) &&
      __sync_bool_compare_and_swap(&prefix_written, 0, 1)) {
    uint64_t length = 0;
    if (size >= 16) memcpy(&length, buffer, 8);
    if (size >= 16 && length <= size - 16) {
      ssize_t written = real_write(fd, buffer, length + 16);
      if (written == (ssize_t)(length + 16))
        report("WROTE_COMPLETE_RECORD_PREFIX\n");
      return written;
    }
  }
  if (inject(fd)) return -1;
  return real_write(fd, buffer, size);
}

ssize_t pwrite(int fd, const void* buffer, size_t size, off_t offset) {
  if (inject(fd)) return -1;
  ssize_t (*real_write)(int, const void*, size_t, off_t) =
      dlsym(RTLD_NEXT, "pwrite");
  return real_write(fd, buffer, size, offset);
}

ssize_t pwrite64(int fd, const void* buffer, size_t size, off64_t offset) {
  if (inject(fd)) return -1;
  ssize_t (*real_write)(int, const void*, size_t, off64_t) =
      dlsym(RTLD_NEXT, "pwrite64");
  return real_write(fd, buffer, size, offset);
}

int close(int fd) {
  // Simulate a successful close with no complete records left for readback.
  if (getenv("WGSE_TEST_EMPTY_SPOOL") && matches(fd) &&
      __sync_bool_compare_and_swap(&failed, 0, 1) && ftruncate(fd, 0) == 0)
    report("INJECTED_ONE_EMPTY_SPOOL\n");
  int fail = getenv("WGSE_TEST_FAIL_CLOSE") && matches(fd) &&
             __sync_bool_compare_and_swap(&failed, 0, 1);
  int (*real_close)(int) = dlsym(RTLD_NEXT, "close");
  int result = real_close(fd);
  if (fail) {
    report("INJECTED_ONE_EIO_AT_CLOSE\n");
    errno = EIO;
    return -1;
  }
  return result;
}

// libstdc++ closes ofstream through libc's hidden close, not the interposable
// close symbol. Force a real EBADF at that close: flush first, release only
// this output fd, then let real fclose attempt its normal kernel close.
int fclose(FILE* stream) {
  int fd = fileno(stream);
  int fail = getenv("WGSE_TEST_FAIL_CLOSE") && matches(fd) &&
             __sync_bool_compare_and_swap(&failed, 0, 1);
  int (*real_fclose)(FILE*) = dlsym(RTLD_NEXT, "fclose");
  const char* cut = getenv("WGSE_TEST_TRUNCATE_BYTES");
  if (cut && matches(fd) && __sync_bool_compare_and_swap(&failed, 0, 1)) {
    struct stat info;
    fflush(stream);
    if (fstat(fd, &info) == 0 && info.st_size >= atol(cut) &&
        ftruncate(fd, info.st_size - atol(cut)) == 0)
      report("TRUNCATED_COMPLETE_LINE\n");
  }
  if (fail) {
    int (*real_close)(int) = dlsym(RTLD_NEXT, "close");
    fflush(stream);
    real_close(fd);
    report("INJECTED_ONE_CLOSE_EBADF\n");
  }
  return real_fclose(stream);
}

// ofstream uses writev for full buffers and write for the final flush.
ssize_t writev(int fd, const struct iovec* vectors, int count) {
  if (inject(fd)) return -1;
  ssize_t (*real_writev)(int, const struct iovec*, int) = dlsym(RTLD_NEXT, "writev");
  return real_writev(fd, vectors, count);
}
