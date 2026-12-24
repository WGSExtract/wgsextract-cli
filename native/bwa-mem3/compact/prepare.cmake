# Prepare only the generated copy. The regular package and the stock
# executable used to write the index must keep the upstream data layout.
cmake_minimum_required(VERSION 3.24)
find_package(Git REQUIRED)
if(NOT IS_DIRECTORY "${SOURCE}/src" OR NOT DEFINED OUTPUT OR EXISTS "${OUTPUT}/src")
    message(FATAL_ERROR "Set SOURCE to a stock bwa-mem3 tree and OUTPUT to a fresh build tree")
endif()

function(check_source name expected)
    file(SHA256 "${SOURCE}/src/${name}" actual)
    if(NOT actual STREQUAL expected)
        message(FATAL_ERROR "Expected stock bwa-mem3 0.16.0: ${name}")
    endif()
endfunction()
check_source(FMI_search.cpp 45584bf14fa73a2acec7d9f678c28ebecddf3c1ee61330ff4365a2526b21219b)
check_source(FMI_search.h 715b425a777729c0f26ea7e99eb6ff19eaf1751a0ed22c8c7fa429cd7a725c99)
check_source(fastmap.cpp 76fb401bedd9a5502a4d4ee15523f6bbbb97635e79359869d0379c005bb58965)
check_source(main.cpp 968ff9db0c5be110459acc80cb1b71c7de0a0cf807f128289bf847d51363197f)

file(COPY "${SOURCE}/src" DESTINATION "${OUTPUT}")
file(COPY "${CMAKE_CURRENT_LIST_DIR}/checkpoint.h" "${CMAKE_CURRENT_LIST_DIR}/samples.h"
    "${CMAKE_CURRENT_LIST_DIR}/compact_load.h"
    DESTINATION "${OUTPUT}/src")
foreach(step 01-checkpoints 02-stride 03-high-bits 04-parallel-load)
    execute_process(
        COMMAND "${GIT_EXECUTABLE}" apply --no-index --unidiff-zero "${CMAKE_CURRENT_LIST_DIR}/${step}.patch"
        WORKING_DIRECTORY "${OUTPUT}" COMMAND_ERROR_IS_FATAL ANY)
endforeach()
