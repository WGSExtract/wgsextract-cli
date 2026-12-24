# Changes apply only to the generated stock/compact copy, never the pinned source.
function(mem3_replace name before after)
    file(READ "${src}/${name}" body)
    string(FIND "${body}" "${before}" match)
    if(match EQUAL -1)
        message(FATAL_ERROR "Unexpected bwa-mem3 ${name}: ${before}")
    endif()
    string(REPLACE "${before}" "${after}" body "${body}")
    file(WRITE "${src}/${name}" "${body}")
endfunction()

mem3_replace(compat_target.cpp
    "/* .sa_sentinel_drop_offset */ 1,     /* bwa-mem2 call_one_step sets sa_entry = 0 */"
    "/* .sa_sentinel_drop_offset */ 0,")
mem3_replace(fmi_seed_api.h "unsigned long x" "uint64_t x")
mem3_replace(fmi_seed_api.h "__builtin_popcountl(x)" "__builtin_popcountll(x)")
mem3_replace(kswv.cpp "0x1L << i" "1ULL << i")
foreach(name utils.h utils.cpp)
    mem3_replace(${name} "long offset, int whence" "int64_t offset, int whence")
    mem3_replace(${name} "long err_ftell" "int64_t err_ftell")
endforeach()
mem3_replace(utils.cpp "int ret = fseek(" "int ret = _fseeki64(")
mem3_replace(utils.cpp "long ret = ftell(" "int64_t ret = _ftelli64(")
mem3_replace(kthread.cpp "aligned_alloc(64, n_threads * sizeof(ktf_worker_t))"
    "_aligned_malloc(n_threads * sizeof(ktf_worker_t), 64)")
mem3_replace(kthread.cpp "free(g_kt_pool.w);" "_aligned_free(g_kt_pool.w);")
mem3_replace(libsais_build.cpp "if (!mkdtemp(workdir))" "if (!wgse_mkdtemp(workdir))")
mem3_replace(libsais_build.cpp "return std::string(\"/tmp\");"
    "if (const char *e = std::getenv(\"TEMP\")) return std::string(e);\n    return std::string(\".\");")
if(MSVC)
    mem3_replace(read_index_ele.cpp "#include <sys/file.h>" "#include <fcntl.h>")
    mem3_replace(simd_compat.h "if (posix_memalign(&ptr, align, size) != 0)"
        "if ((ptr = _aligned_malloc(size, align)) == NULL)")
    mem3_replace(simd_compat.h "free(ptr);" "_aligned_free(ptr);")
else()
    # MinGW uses GCC's inline assembler, not the MSVC __cpuid intrinsic.
    mem3_replace(fastmap.cpp "#ifdef _WIN32\n    __cpuid(" "#ifdef _MSC_VER\n    __cpuid(")
endif()

# The UCRT's st_ino is always zero. The Windows pread shim already reopens
# the original handle per read; never risk splicing in a replaced index.
mem3_replace(FMI_search.cpp "int fd = open(path, O_RDONLY | O_CLOEXEC);"
    "(void)path; return shared_fd;\n#if !defined(_WIN32)\n    int fd = open(path, O_RDONLY | O_CLOEXEC);")
mem3_replace(FMI_search.cpp "return fd;\n}\n\nvoid *pread_chunk_worker"
    "return fd;\n#endif\n}\n\nvoid *pread_chunk_worker")
# Preserve the destination ACL at publication rather than using POSIX mode bits.
mem3_replace(bwtindex.cpp "#include <sys/mman.h>" "#include <sys/mman.h>\n#include \"resample.h\"")
mem3_replace(bwtindex.cpp "int fd = open(cp_path, O_RDONLY);" "int fd = wgse_open_resample(cp_path);")
mem3_replace(fm_index_writer.cpp "mode_t publish_mode = 0644;" "#if !defined(_WIN32)\n    mode_t publish_mode = 0644;")
mem3_replace(fm_index_writer.cpp "if (ftruncate(fd, total_bytes) != 0) {"
    "#endif\n    if (ftruncate(fd, total_bytes) != 0) {")
mem3_replace(fm_index_writer.cpp "if (rename(tmp_path.c_str(), out_path)" "if (wgse_publish_index(tmp_path.c_str(), out_path)")
mem3_replace(main.cpp "int main(int argc, char* argv[])" "int wgse_bwamem3_main(int argc, char* argv[])")
