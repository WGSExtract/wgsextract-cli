# GPU kernels read the uncompressed tables directly. Use the upstream CPU
# entry point, not the wrapper, and never patch the shared source directory.
set(compact "${generated}/compact")
file(REMOVE_RECURSE "${compact}/src")
execute_process(COMMAND "${CMAKE_COMMAND}" "-DSOURCE=${mem3_SOURCE_DIR}" "-DOUTPUT=${compact}"
    -P "${CMAKE_CURRENT_SOURCE_DIR}/prepare.cmake" COMMAND_ERROR_IS_FATAL ANY)
file(COPY "${mem3_SOURCE_DIR}/ext/pdqsort" DESTINATION "${compact}/ext")
file(GLOB inputs CONFIGURE_DEPENDS "*.patch" "*.h" "prepare.cmake")
set_property(DIRECTORY APPEND PROPERTY CMAKE_CONFIGURE_DEPENDS ${inputs})

function(cpu_mapper name source version)
    file(WRITE "${source}/version.h" "#define PACKAGE_VERSION \"${version}\"\n")
    mem3_core(${name}_core "${source}")
    add_executable(${name} "${source}/main.cpp")
    set_target_properties(${name} PROPERTIES CXX_STANDARD 14 CXX_EXTENSIONS ON)
    target_compile_options(${name} PRIVATE -O3 -UNDEBUG -fpermissive -w)
    target_link_libraries(${name} PRIVATE ${name}_core)
endfunction()

cpu_mapper(wgse-bwa-mem3-compact "${compact}/src" "${MEM3_VERSION}-compact")
install(TARGETS wgse-bwa-mem3-compact RUNTIME DESTINATION bin)

if(BUILD_TESTING)
    file(COPY "${mem3_SOURCE_DIR}/src/" DESTINATION "${generated}/upstream-src")
    cpu_mapper(bwa-mem3-upstream "${generated}/upstream-src" "${MEM3_VERSION}")
    cpu_mapper(compact-scalar "${compact}/src" "${MEM3_VERSION}-compact")
    target_compile_definitions(compact-scalar_core PUBLIC WGSE_COMPACT_SCALAR)
    add_test(NAME compact_ordered_records COMMAND bash "${CMAKE_CURRENT_SOURCE_DIR}/smoke.sh"
        $<TARGET_FILE:bwa-mem3-upstream> $<TARGET_FILE:wgse-bwa-mem3-compact>
        $<TARGET_FILE:compact-scalar> "${CMAKE_CURRENT_BINARY_DIR}/smoke")
    add_test(NAME compact_contig_start COMMAND python3
        "${PROJECT_SOURCE_DIR}/tests/test_mem2_contig_start.py"
        $<TARGET_FILE:wgse-bwa-mem3-compact> "${CMAKE_CURRENT_BINARY_DIR}/contig-start"
        --indexer $<TARGET_FILE:bwa-mem3-upstream> --compat=bwa-mem)
    foreach(test checkpoint samples)
        add_executable(${test}_test "${test}_test.cpp")
        target_compile_options(${test}_test PRIVATE -UNDEBUG)
        target_link_libraries(${test}_test PRIVATE wgse-bwa-mem3-compact_core)
        add_test(NAME compact_${test} COMMAND ${test}_test)
    endforeach()
endif()
