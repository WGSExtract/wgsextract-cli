#include "bwa_shm.h"
#include "fastmap.h"
#include <cstdio>
#include <cstring>

// No Unix subprocesses, socket input or /dev/shm on native Windows.
int kopen_is_local_path(const char *name) { return strcmp(name, "-") != 0; }

void *kopen(const char *name, int *fd)
{
    *fd = kopen_is_local_path(name) ? _open(name, _O_RDONLY | _O_BINARY) : _dup(0);
    if (*fd < 0) return nullptr;
    // The reader closes the descriptor; the caller frees the token on errors.
    void *token = malloc(1);
    if (!token) _close(*fd);
    return token;
}

int kclose(void *token)
{
    free(token);
    return 0;
}

int bwa_shm_test(const char *) { return 0; }
uint8_t *bwa_shm_attach(const char *, size_t *) { return nullptr; }
int bwa_shm_section_find(const uint8_t *, uint32_t, uint64_t *, uint64_t *) { return -1; }
int main_shm(int, char **)
{
    fputs("The shm command needs POSIX shared memory and is unavailable on Windows.\n", stderr);
    return 1;
}
