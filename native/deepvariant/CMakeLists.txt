# wgse-deepvariant: DeepVariant 1.10.0 without Docker, for Apple Silicon, Linux
# and Windows.
#
# Builds the native macOS port of DeepVariant (IPNP-BIPN/deepvariant,
# feature/apple-silicon-native-v2) with the patches in patches/, which make
# its WGS make_examples match google/deepvariant:1.10.0 and (0008) build it on
# Linux with call_variants on ONNX Runtime (CUDA or CPU). On macOS every
# dependency is built here as a static library, so the binary links only
# macOS system libraries and frameworks; on Linux they come from
# CMAKE_PREFIX_PATH, a conda environment (packaging/wgse-deepvariant). On
# Windows (64-bit MinGW) they are static too, windows/patches applies as well,
# and packaging/windows/recipes/wgse-deepvariant supplies htslib and ONNX
# Runtime. See README.md.
cmake_minimum_required(VERSION 3.27)
set(CMAKE_OSX_DEPLOYMENT_TARGET 14.0 CACHE STRING "Minimum macOS version")
project(wgse_deepvariant VERSION 0.4.3 LANGUAGES C CXX)

if(APPLE AND NOT CMAKE_SYSTEM_PROCESSOR MATCHES "^(arm64|aarch64)$")
    message(FATAL_ERROR "wgse-deepvariant requires Apple Silicon on macOS")
elseif(WIN32 AND NOT (MINGW AND CMAKE_SIZEOF_VOID_P EQUAL 8))
    message(FATAL_ERROR "wgse-deepvariant builds with 64-bit MinGW on Windows")
elseif(NOT APPLE AND NOT WIN32 AND NOT CMAKE_SYSTEM_NAME STREQUAL "Linux")
    message(FATAL_ERROR "wgse-deepvariant builds on Apple Silicon macOS, Linux and Windows")
endif()
include(ExternalProject)
cmake_host_system_information(RESULT cores QUERY NUMBER_OF_LOGICAL_CORES)
# Parallel compile jobs for the port (conda builds pass CPU_COUNT).
set(WGSE_BUILD_JOBS ${cores} CACHE STRING "Parallel jobs for the port's build")

# Bump when the wgse-deepvariant package changes; versioned separately from DeepVariant.
set(WGSE_DEEPVARIANT_VERSION 0.4.3)
set(PORT_COMMIT 0b7b9c57ad84c55918fc0429dacf16f943808c0b)
set(deps "${CMAKE_BINARY_DIR}/deps")
if(APPLE OR WIN32)
if(APPLE)
    set(platform_args
        -DCMAKE_OSX_DEPLOYMENT_TARGET=${CMAKE_OSX_DEPLOYMENT_TARGET}
        -DCMAKE_OSX_ARCHITECTURES=arm64)
else()
    # The generated protobuf code has more sections than plain COFF objects hold.
    set(platform_args
        -DCMAKE_C_COMPILER=${CMAKE_C_COMPILER}
        -DCMAKE_CXX_COMPILER=${CMAKE_CXX_COMPILER}
        "-DCMAKE_CXX_FLAGS=-Wa,-mbig-obj"
        "-DCMAKE_CXX_FLAGS_RELEASE=-O2 -DNDEBUG"
        "-DCMAKE_EXE_LINKER_FLAGS=-static")
endif()
set(common_args
    -DCMAKE_BUILD_TYPE=Release
    -DCMAKE_INSTALL_PREFIX=${deps}
    -DCMAKE_PREFIX_PATH=${deps}
    ${platform_args}
    -DCMAKE_CXX_STANDARD=17
    -DCMAKE_POSITION_INDEPENDENT_CODE=ON
    -DBUILD_SHARED_LIBS=OFF
    -DBUILD_TESTING=OFF)
set(autotools_env
    "CC=${CMAKE_C_COMPILER}"
    "CFLAGS=-O2 -arch arm64 -mmacosx-version-min=${CMAKE_OSX_DEPLOYMENT_TARGET}")

set(abseil_patch "")
if(WIN32)
    set(abseil_patch PATCH_COMMAND patch -p1 --forward --batch
        -i ${CMAKE_CURRENT_SOURCE_DIR}/windows/abseil-O_NONBLOCK.patch)
endif()
ExternalProject_Add(abseil
    URL https://github.com/abseil/abseil-cpp/archive/refs/tags/20260817.0.tar.gz
    URL_HASH SHA256=f7e05179df39c45434cad433f5783840bb3788ef322976f9138bc6b72b3a107d
    DOWNLOAD_EXTRACT_TIMESTAMP TRUE
    ${abseil_patch}
    CMAKE_ARGS ${common_args} -DABSL_PROPAGATE_CXX_STD=ON -DABSL_BUILD_TESTING=OFF)

ExternalProject_Add(protobuf
    URL https://github.com/protocolbuffers/protobuf/releases/download/v36.2/protobuf-36.2.tar.gz
    URL_HASH SHA256=3d9642a662d10e68ebae5e53f14dcce5105684212d5078f8e0d47d1ab3ae6b64
    DOWNLOAD_EXTRACT_TIMESTAMP TRUE
    CMAKE_ARGS ${common_args} -Dprotobuf_ABSL_PROVIDER=package -Dprotobuf_BUILD_TESTS=OFF
        -Dprotobuf_BUILD_CONFORMANCE=OFF -Dprotobuf_BUILD_EXAMPLES=OFF -Dprotobuf_INSTALL=ON
    DEPENDS abseil)

ExternalProject_Add(re2
    URL https://github.com/google/re2/archive/refs/tags/2025-11-05.tar.gz
    URL_HASH SHA256=87f6029d2f6de8aa023654240a03ada90e876ce9a4676e258dd01ea4c26ffd67
    DOWNLOAD_EXTRACT_TIMESTAMP TRUE
    CMAKE_ARGS ${common_args} -DRE2_BUILD_TESTING=OFF
    DEPENDS abseil)

if(APPLE)
ExternalProject_Add(libdeflate
    URL https://github.com/ebiggers/libdeflate/archive/refs/tags/v1.26.tar.gz
    URL_HASH SHA256=bba03fffc5538576213675ce6968fcff6ce2e67d82e4d5febea2d05f9f13cf85
    DOWNLOAD_EXTRACT_TIMESTAMP TRUE
    CMAKE_ARGS ${common_args} -DLIBDEFLATE_BUILD_SHARED_LIB=OFF -DLIBDEFLATE_BUILD_GZIP=OFF)

# liblzma, for CRAM's LZMA codec (macOS has the library but not its header).
# libcurl and libbz2 are macOS's own; libcurl lets DeepVariant read https:// BAMs.
ExternalProject_Add(xz
    URL https://github.com/tukaani-project/xz/releases/download/v5.8.1/xz-5.8.1.tar.gz
    URL_HASH SHA256=507825b599356c10dca1cd720c9d0d0c9d5400b9de300af00e4d1ea150795543
    DOWNLOAD_EXTRACT_TIMESTAMP TRUE
    CMAKE_ARGS ${common_args} -DXZ_NLS=OFF -DXZ_TOOL_XZ=OFF -DXZ_TOOL_XZDEC=OFF
        -DXZ_TOOL_LZMADEC=OFF -DXZ_TOOL_LZMAINFO=OFF -DXZ_TOOL_SCRIPTS=OFF -DXZ_DOC=OFF)

ExternalProject_Add(htslib
    URL https://github.com/samtools/htslib/releases/download/1.25/htslib-1.25.tar.bz2
    URL_HASH SHA256=158c271e4e2986bb2dd11283b640edc10c56695b293df77a109ce99480303730
    DOWNLOAD_EXTRACT_TIMESTAMP TRUE
    BUILD_IN_SOURCE TRUE
    CONFIGURE_COMMAND ./configure --prefix=${deps} ${autotools_env}
        "CPPFLAGS=-I${deps}/include" "LDFLAGS=-L${deps}/lib"
        --with-libdeflate --enable-bz2 --enable-lzma --enable-libcurl --disable-gcs
        --disable-s3 --disable-plugins
    BUILD_COMMAND make -j4 lib-static
    # The static library and headers only, so nothing can pick up a dylib.
    INSTALL_COMMAND ${CMAKE_COMMAND} -E copy <SOURCE_DIR>/libhts.a ${deps}/lib/libhts.a
        COMMAND ${CMAKE_COMMAND} -E copy_directory <SOURCE_DIR>/htslib ${deps}/include/htslib
    DEPENDS libdeflate xz)
endif()

# Boost: header-only use (graph, interprocess, math, process headers).
ExternalProject_Add(boost
    URL https://archives.boost.io/release/1.92.0/source/boost_1_92_0.tar.bz2
    URL_HASH SHA256=5c1d40cb8e19adbf740a4ec2da35b3e58f3f5804b1dce44deb53df72193cbc6c
    DOWNLOAD_EXTRACT_TIMESTAMP TRUE
    CONFIGURE_COMMAND ""
    BUILD_COMMAND ""
    INSTALL_COMMAND ${CMAKE_COMMAND} -E copy_directory <SOURCE_DIR>/boost ${deps}/include/boost)

if(APPLE)
    set(port_args ${common_args} -DWGSE_DEPS_PREFIX=${deps})
    set(port_depends abseil protobuf re2 htslib boost)
else()
    # htslib with WGS Extract's Windows patches, and an ONNX Runtime SDK
    # (include/, lib/onnxruntime.lib), both prepared by the package recipe.
    foreach(input IN ITEMS WGSE_HTSLIB_ROOT WGSE_HTS_STATIC_DEPS WGSE_ORT_ROOT ZLIB_LIBRARY)
        if(NOT ${input})
            message(FATAL_ERROR "Set ${input} (packaging/windows/recipes/wgse-deepvariant/build.sh)")
        endif()
    endforeach()
    string(REPLACE ";" "|" hts_static_deps "${WGSE_HTS_STATIC_DEPS}")
    set(port_args ${common_args}
        -DHTSLIB_LIBRARY=${WGSE_HTSLIB_ROOT}/libhts.a
        -DHTSLIB_INCLUDE_DIR=${WGSE_HTSLIB_ROOT}
        "-DWGSE_HTS_STATIC_DEPS=${hts_static_deps}"
        -DZLIB_LIBRARY=${ZLIB_LIBRARY}
        -DWGSE_ORT_ROOT=${WGSE_ORT_ROOT}
        -DWGSE_WINDOWS_DENSE_TEST=${CMAKE_CURRENT_SOURCE_DIR}/windows/dense_test.cc)
    set(port_depends abseil protobuf re2 boost)
endif()
else()
# Linux: the conda environment's shared libraries (ONNX Runtime links the
# same abseil and protobuf).
string(REPLACE ";" "|" prefix_path "${CMAKE_PREFIX_PATH}")
set(port_args -DCMAKE_BUILD_TYPE=Release -DCMAKE_CXX_STANDARD=17 -DBUILD_TESTING=OFF
    "-DCMAKE_PREFIX_PATH=${prefix_path}"
    -DCMAKE_C_COMPILER=${CMAKE_C_COMPILER} -DCMAKE_CXX_COMPILER=${CMAKE_CXX_COMPILER}
    "-DCMAKE_C_FLAGS=${CMAKE_C_FLAGS}" "-DCMAKE_CXX_FLAGS=${CMAKE_CXX_FLAGS}"
    "-DCMAKE_EXE_LINKER_FLAGS=${CMAKE_EXE_LINKER_FLAGS}")
set(port_depends "")
endif()

file(GLOB port_patches CONFIGURE_DEPENDS "${CMAKE_CURRENT_SOURCE_DIR}/patches/*.patch")
list(SORT port_patches)
if(WIN32)
    file(GLOB windows_patches CONFIGURE_DEPENDS "${CMAKE_CURRENT_SOURCE_DIR}/windows/patches/*.patch")
    list(SORT windows_patches)
    list(APPEND port_patches ${windows_patches})
endif()
set(apply_patches "")
foreach(p IN LISTS port_patches)
    list(APPEND apply_patches COMMAND patch -p1 --forward --batch -i ${p})
endforeach()
set(port_download DOWNLOAD_EXTRACT_TIMESTAMP TRUE)
if(WIN32)
    # The archive has a dangling development symlink, which Windows can't
    # create without extra rights: unpack it here, without that link.
    set(port_download DOWNLOAD_NO_EXTRACT TRUE)
    list(PREPEND apply_patches COMMAND tar --force-local -xzf <DOWNLOADED_FILE>
        --strip-components=1 --exclude=*/third_party/tf_example -C <SOURCE_DIR>)
endif()
list(POP_FRONT apply_patches)  # PATCH_COMMAND supplies the first COMMAND itself.
# A fresh source tree whenever the patches change.
set(patch_text "")
foreach(p IN LISTS port_patches)
    file(READ ${p} text)
    string(APPEND patch_text "${text}")
endforeach()
string(SHA256 patch_hash "${patch_text}")
string(SUBSTRING ${patch_hash} 0 12 patch_hash)

ExternalProject_Add(port
    URL https://github.com/IPNP-BIPN/deepvariant/archive/${PORT_COMMIT}.tar.gz
    URL_HASH SHA256=a66c61c564752faf58fba086d0ff971124d4c6cfa66555b0ef0746003e341d9b
    ${port_download}
    SOURCE_DIR ${CMAKE_BINARY_DIR}/port-src-${patch_hash}
    BINARY_DIR ${CMAKE_BINARY_DIR}/port-build-${patch_hash}
    PATCH_COMMAND ${apply_patches}
    LIST_SEPARATOR |
    CMAKE_ARGS ${port_args}
        -DDV_VERSION=${WGSE_DEEPVARIANT_VERSION} -DDV_SOURCE_ID=${PORT_COMMIT}+wgse
        -DFETCHCONTENT_BASE_DIR=${CMAKE_BINARY_DIR}/port-deps
        -DWGSE_ONNX_LIFETIME_TEST=${CMAKE_CURRENT_SOURCE_DIR}/tests/onnx_environment_lifetime.cc
    BUILD_COMMAND ${CMAKE_COMMAND} --build <BINARY_DIR> --target deepvariant --parallel ${WGSE_BUILD_JOBS}
    INSTALL_COMMAND ""
    DEPENDS ${port_depends})
ExternalProject_Get_Property(port SOURCE_DIR BINARY_DIR)
install(PROGRAMS "${BINARY_DIR}/bin/deepvariant${CMAKE_EXECUTABLE_SUFFIX}" DESTINATION bin
    RENAME wgse-deepvariant${CMAKE_EXECUTABLE_SUFFIX})

set(licenses share/licenses/wgse-deepvariant)
install(FILES "${CMAKE_CURRENT_SOURCE_DIR}/../../LICENSE" DESTINATION ${licenses}
    RENAME WGSE-LICENSE)
# Google's DeepVariant and the port share this BSD-3-Clause licence; Google
# distributes the 1.10.0 models (converted into the weight assets) under it too.
install(FILES "${SOURCE_DIR}/LICENSE" DESTINATION ${licenses} RENAME DeepVariant-LICENSE)
# libssw (MIT; its licence is in its README) and sse2neon, which the port builds in.
install(FILES "${CMAKE_BINARY_DIR}/port-deps/libssw-src/README.md" DESTINATION ${licenses}
    RENAME libssw-LICENSE)
if(APPLE)
install(FILES "${SOURCE_DIR}/release/vendored/sse2neon.h" DESTINATION ${licenses}
    RENAME sse2neon-LICENSE)
endif()
if(APPLE OR WIN32)
# The static dependencies' licences (on Linux, their conda packages carry them;
# on Windows, the package recipe adds those of the ones it supplies).
set(dep_files abseil:LICENSE protobuf:LICENSE re2:LICENSE boost:LICENSE_1_0.txt)
if(APPLE)
    list(APPEND dep_files htslib:LICENSE htslib:htscodecs/LICENSE.md libdeflate:COPYING
        xz:COPYING xz:COPYING.0BSD)
endif()
foreach(dep_file IN LISTS dep_files)
    string(REPLACE ":" ";" parts "${dep_file}")
    list(GET parts 0 dep)
    list(GET parts 1 file)
    ExternalProject_Get_Property(${dep} SOURCE_DIR)
    string(REGEX REPLACE "^htscodecs/" "htscodecs-" name "${file}")
    install(FILES "${SOURCE_DIR}/${file}" DESTINATION ${licenses} RENAME ${dep}-${name})
endforeach()
endif()
