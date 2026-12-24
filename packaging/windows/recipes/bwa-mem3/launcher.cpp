#include <cstdio>
#include <cstring>
#include <cwchar>
#include <windows.h>

#ifdef WGSE_ENGINE_DLL
static int wgse_bwamem3_main(int argc, char **argv)
{
    wchar_t path[32768];
    DWORD length = GetModuleFileNameW(nullptr, path, 32768);
    wchar_t *slash = length && length < 32768 ? wcsrchr(path, L'\\') : nullptr;
    if (!slash || slash + 1 - path + wcslen(WGSE_ENGINE_DLL) >= 32768) {
        fputs("Cannot resolve the bwa-mem3 engine path.\n", stderr);
        return 1;
    }
    wcscpy(slash + 1, WGSE_ENGINE_DLL);
    HMODULE engine = LoadLibraryExW(path, nullptr, LOAD_LIBRARY_SEARCH_SYSTEM32);
    using Run = int (*)(int, char **);
    auto run = engine ? reinterpret_cast<Run>(GetProcAddress(engine, "wgse_mem3_run")) : nullptr;
    if (!run) {
        fprintf(stderr, "Cannot load %ls (Windows error %lu).\n", WGSE_ENGINE_DLL, GetLastError());
        return 1;
    }
    return run(argc, argv);
}
#else
int wgse_bwamem3_main(int argc, char *argv[]);
#endif

int main(int argc, char **argv)
{
#if defined(_M_ARM64)
    const bool available = true;
#else
    __builtin_cpu_init();
    const bool available = __builtin_cpu_supports("avx2");
#endif
    if (argc == 2 && (!strcmp(argv[1], "version") || !strcmp(argv[1], "--version"))) {
#ifdef WGSE_COMPACT
        puts(MEM3_VERSION "-compact");
#else
        printf("wgse-bwa-mem3 %s; bwa-mem3 %s\n", WGSE_VERSION, MEM3_VERSION);
#endif
        return 0;
    }
    if (argc == 3 && !strcmp(argv[1], "capabilities") && !strcmp(argv[2], "--json")) {
        printf("{\"schema_version\":1,\"version\":\"%s\",\"engine\":\"bwa-mem3\","
               "\"engine_version\":\"%s\",\"qualified\":false,\"cpu_available\":%s,"
               "\"metal_available\":false,\"cuda_available\":false,\"cuda_hardware_supported\":false}\n",
               WGSE_VERSION, MEM3_VERSION, available ? "true" : "false");
        return 0;
    }
    if (!available) {
        fputs("bwa-mem3 needs AVX2 on Windows x64. Use bwa-mem2 or bwa instead.\n", stderr);
        return 2;
    }
    return wgse_bwamem3_main(argc, argv);
}
