/* #3088: fail a real read(2) on one named input after a byte offset. */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <errno.h>
#include <limits.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

ssize_t read(int fd, void *buffer, size_t count) {
  static ssize_t (*real_read)(int, void *, size_t);
  if (!real_read) real_read = dlsym(RTLD_NEXT, "read");
  const char *target = getenv("WGSE_TEST_FAIL_INPUT");
  const char *offset = getenv("WGSE_TEST_INPUT_OFFSET");
  if (target && offset) {
    char link[64], path[PATH_MAX];
    snprintf(link, sizeof(link), "/proc/self/fd/%d", fd);
    ssize_t size = readlink(link, path, sizeof(path) - 1);
    if (size >= 0) {
      path[size] = 0;
      if (!strcmp(path, target) && (lseek(fd, 0, SEEK_CUR) >= atoll(offset) &&
          lseek(fd, 0, SEEK_CUR) < atoll(offset) + 65536)) {
        const char message[] = "INJECTED_INPUT_EIO\n";
        write(STDERR_FILENO, message, sizeof(message) - 1);
        errno = EIO;
        return -1;
      }
    }
  }
  return real_read(fd, buffer, count);
}
