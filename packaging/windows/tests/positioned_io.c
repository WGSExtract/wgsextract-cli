/* #1750: Exercise the Windows shim and the equivalent POSIX file contract. */
#ifndef _WIN32
#define _POSIX_C_SOURCE 200809L
#endif
#include <errno.h>
#include <fcntl.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>

#ifdef _WIN32
#include <windows.h>
#include <winioctl.h>
#include <process.h>
#include <share.h>
#include "wgse_compat.h"
#define seek _lseeki64
#else
#include <pthread.h>
#include <unistd.h>
#define seek lseek
#endif

#define REQUIRE(test) do { if (!(test)) { \
	fprintf(stderr, "positioned I/O line %d: %s (errno %d)\n", __LINE__, #test, errno); \
	exit(1); \
} } while (0)

static void interleaved(int fd)
{
	char buf[4] = {0};
	REQUIRE(write(fd, "abcdef", 6) == 6);
	REQUIRE(seek(fd, 2, SEEK_SET) == 2);
	REQUIRE(pread(fd, buf, sizeof(buf), 4) == 2 && memcmp(buf, "ef", 2) == 0);
	REQUIRE(seek(fd, 0, SEEK_CUR) == 2);
	REQUIRE(read(fd, buf, 1) == 1 && buf[0] == 'c');
	REQUIRE(pwrite(fd, "X", 1, 0) == 1);
	REQUIRE(seek(fd, 0, SEEK_CUR) == 3);
	REQUIRE(write(fd, "Y", 1) == 1);
	REQUIRE(pread(fd, buf, sizeof(buf), 0) == 4 && memcmp(buf, "XbcY", 4) == 0);
	REQUIRE(pread(fd, buf, sizeof(buf), 6) == 0);
	REQUIRE(pread(fd, buf, 0, 0) == 0);
	REQUIRE(pwrite(fd, "Z", 0, 0) == 0);
	REQUIRE(seek(fd, 0, SEEK_CUR) == 4);
	REQUIRE(pread(fd, buf, 1, -1) == -1 && errno == EINVAL);
	REQUIRE(pwrite(fd, "Z", 1, -1) == -1 && errno == EINVAL);
	REQUIRE(seek(fd, 0, SEEK_CUR) == 4);
}

#ifdef _WIN32
static unsigned __stdcall sequential_reader(void *arg)
#else
static void *sequential_reader(void *arg)
#endif
{
	int fd = *(int *)arg;
	char ch;
	for (int i = 0; i < 2048; ++i)
		REQUIRE(read(fd, &ch, 1) == 1 && ch == 's');
	return 0;
}

static void shared_cursor(int fd)
{
	char data[2048];
	memset(data, 's', sizeof(data));
	REQUIRE(seek(fd, 8, SEEK_SET) == 8);
	REQUIRE(write(fd, data, sizeof(data)) == sizeof(data));
	REQUIRE(seek(fd, 8, SEEK_SET) == 8);
#ifdef _WIN32
	HANDLE worker = (HANDLE)_beginthreadex(NULL, 0, sequential_reader, &fd, 0, NULL);
	REQUIRE(worker != NULL);
#else
	pthread_t worker;
	REQUIRE(pthread_create(&worker, NULL, sequential_reader, &fd) == 0);
#endif
	for (int i = 0; i < 2048; ++i) {
		char ch;
		REQUIRE(pwrite(fd, "z", 1, 0) == 1);
		REQUIRE(pread(fd, &ch, 1, 0) == 1 && ch == 'z');
	}
#ifdef _WIN32
	REQUIRE(WaitForSingleObject(worker, 30000) == WAIT_OBJECT_0);
	REQUIRE(CloseHandle(worker));
#else
	REQUIRE(pthread_join(worker, NULL) == 0);
#endif
	REQUIRE(seek(fd, 0, SEEK_CUR) == 8 + sizeof(data));
}

static void large_offset(int fd)
{
	const off_t offset = (off_t)(UINT64_C(1) << 32) + 37;
	char ch;
#ifdef _WIN32
	DWORD done;
	REQUIRE(DeviceIoControl((HANDLE)_get_osfhandle(fd), FSCTL_SET_SPARSE,
				NULL, 0, NULL, 0, &done, NULL));
#endif
	REQUIRE(seek(fd, 1, SEEK_SET) == 1);
	REQUIRE(pwrite(fd, "H", 1, offset) == 1);
	REQUIRE(pread(fd, &ch, 1, offset) == 1 && ch == 'H');
	REQUIRE(seek(fd, 0, SEEK_CUR) == 1);
	REQUIRE(read(fd, &ch, 1) == 1 && ch == 'b');
	REQUIRE(seek(fd, 0, SEEK_END) == offset + 1);
	REQUIRE(seek(fd, offset, SEEK_SET) == offset);
	REQUIRE(read(fd, &ch, 1) == 1 && ch == 'H');
}

static void file_mapping(const char *path)
{
	const off_t offset = (off_t)UINT64_C(1) << 32;
	int fd = open(path, O_RDONLY);
	REQUIRE(fd >= 0);
	const char *view = mmap(NULL, 38, PROT_READ, MAP_PRIVATE, fd, offset);
	REQUIRE(view != MAP_FAILED);
	REQUIRE(seek(fd, 0, SEEK_CUR) == 0);
	REQUIRE(close(fd) == 0);
	REQUIRE(view[37] == 'H');
	REQUIRE(munmap((void *)view, 38) == 0);
	REQUIRE(mmap(NULL, 38, PROT_READ, MAP_PRIVATE, fd, offset) == MAP_FAILED);
	REQUIRE(errno == EBADF);
#ifdef _WIN32
	fd = open(path, O_RDONLY);
	REQUIRE(fd >= 0);
	REQUIRE(mmap(NULL, 39, PROT_READ, MAP_PRIVATE, fd, offset) == MAP_FAILED);
	REQUIRE(errno == EINVAL);
	REQUIRE(mmap(NULL, 0, PROT_READ, MAP_PRIVATE, fd, 0) == MAP_FAILED);
	REQUIRE(errno == EINVAL);
	REQUIRE(close(fd) == 0);
	char *anon = mmap(NULL, 4096, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANON, -1, 0);
	REQUIRE(anon != MAP_FAILED);
	anon[0] = 'x';
	REQUIRE(munmap(anon, 4096) == 0);
#endif
}

static void access_errors(const char *path)
{
	int pipes[2];
	char ch;
	int fd = open(path, O_RDONLY);
	REQUIRE(fd >= 0);
	REQUIRE(pwrite(fd, "X", 1, 0) == -1 && errno == EBADF);
	REQUIRE(pread(fd, &ch, 1, 0) == 1 && ch == 'z');
	REQUIRE(close(fd) == 0);
	REQUIRE(pread(fd, &ch, 1, 0) == -1 && errno == EBADF);
	fd = open(path, O_WRONLY);
	REQUIRE(fd >= 0);
	REQUIRE(pread(fd, &ch, 1, 0) == -1 && errno == EBADF);
	REQUIRE(pwrite(fd, "X", 1, 0) == 1);
	REQUIRE(close(fd) == 0);
#ifdef _WIN32
	REQUIRE(_pipe(pipes, 4096, _O_BINARY) == 0);
#else
	REQUIRE(pipe(pipes) == 0);
#endif
	REQUIRE(pread(pipes[0], &ch, 1, 0) == -1 && errno == ESPIPE);
	REQUIRE(pwrite(pipes[1], "X", 1, 0) == -1 && errno == ESPIPE);
	REQUIRE(close(pipes[0]) == 0 && close(pipes[1]) == 0);
}

#ifdef _WIN32
static void sharing_and_append(const char *path)
{
	char ch;
	int fd = _sopen(path, _O_RDWR, _SH_DENYRW);
	REQUIRE(fd >= 0);
	REQUIRE(seek(fd, 1, SEEK_SET) == 1);
	REQUIRE(pread(fd, &ch, 1, 0) == -1 && errno == EACCES);
	REQUIRE(pwrite(fd, "A", 1, 0) == -1 && errno == EACCES);
	REQUIRE(seek(fd, 0, SEEK_CUR) == 1);
	REQUIRE(close(fd) == 0);

	fd = _sopen(path, _O_RDWR | _O_APPEND | _O_TRUNC, _SH_DENYNO);
	REQUIRE(fd >= 0);
	REQUIRE(write(fd, "ab", 2) == 2);
	REQUIRE(seek(fd, 1, SEEK_SET) == 1);
	REQUIRE(pwrite(fd, "X", 1, 0) == 1);
	REQUIRE(seek(fd, 0, SEEK_CUR) == 1);
	REQUIRE(write(fd, "c", 1) == 1);
	REQUIRE(pread(fd, &ch, 1, 0) == 1 && ch == 'X');
	REQUIRE(pread(fd, &ch, 1, 2) == 1 && ch == 'c');
	REQUIRE(seek(fd, 0, SEEK_CUR) == 3);
	REQUIRE(close(fd) == 0);

	HANDLE append_only = CreateFileA(path, FILE_APPEND_DATA, FILE_SHARE_READ | FILE_SHARE_WRITE,
					NULL, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, NULL);
	REQUIRE(append_only != INVALID_HANDLE_VALUE);
	fd = _open_osfhandle((intptr_t)append_only, _O_APPEND | _O_BINARY);
	REQUIRE(fd >= 0);
	REQUIRE(pwrite(fd, "Y", 1, 0) == -1 && errno == EBADF);
	REQUIRE(close(fd) == 0);
}

static void unbuffered_handle(const char *path)
{
	HANDLE handle = CreateFileA(path, GENERIC_WRITE, FILE_SHARE_READ | FILE_SHARE_WRITE,
				    NULL, OPEN_EXISTING, FILE_FLAG_NO_BUFFERING, NULL);
	REQUIRE(handle != INVALID_HANDLE_VALUE);
	int fd = _open_osfhandle((intptr_t)handle, _O_WRONLY | _O_BINARY);
	REQUIRE(fd >= 0);
	REQUIRE(pwrite(fd, "Y", 1, 0) == -1 && errno == EINVAL);
	REQUIRE(seek(fd, 0, SEEK_CUR) == 0);
	REQUIRE(close(fd) == 0);
}
#endif

int main(int argc, char **argv)
{
	REQUIRE(argc == 2);
	int fd = open(argv[1], O_RDWR | O_CREAT | O_EXCL, 0600);
	REQUIRE(fd >= 0);
	interleaved(fd);
	shared_cursor(fd);
	large_offset(fd);
	REQUIRE(close(fd) == 0);
	file_mapping(argv[1]);
	access_errors(argv[1]);
#ifdef _WIN32
	sharing_and_append(argv[1]);
	unbuffered_handle(argv[1]);
#endif
	REQUIRE(remove(argv[1]) == 0);
	puts("Positioned I/O preserves the sequential cursor");
	return 0;
}
