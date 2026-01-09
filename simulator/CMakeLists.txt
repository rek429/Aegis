option(AEGIS_SANITIZERS "Enable address and undefined-behavior sanitizers" OFF)

add_library(aegis_build_options INTERFACE)
target_compile_features(aegis_build_options INTERFACE cxx_std_20)
if(CMAKE_CXX_COMPILER_ID MATCHES "GNU|Clang")
    target_compile_options(aegis_build_options INTERFACE
        -Wall -Wextra -Wpedantic -Wconversion -Wsign-conversion -Werror)
    if(AEGIS_SANITIZERS)
        target_compile_options(aegis_build_options INTERFACE
            -fsanitize=address,undefined -fno-omit-frame-pointer)
        target_link_options(aegis_build_options INTERFACE -fsanitize=address,undefined)
    endif()
endif()

add_library(aegis_simulation src/clock.cpp src/config.cpp src/state.cpp
    src/orbit.cpp src/power.cpp src/thermal.cpp src/spacecraft.cpp src/telemetry.cpp)
target_include_directories(aegis_simulation PUBLIC include)
target_link_libraries(aegis_simulation PUBLIC aegis_build_options)
set_target_properties(aegis_simulation PROPERTIES CXX_EXTENSIONS OFF)

add_executable(aegis-simulator src/main.cpp src/spacecraft_cli.cpp)
target_link_libraries(aegis-simulator PRIVATE aegis_simulation)
set_target_properties(aegis-simulator PROPERTIES CXX_EXTENSIONS OFF)

if(BUILD_TESTING)
    # System-packaged GoogleTest; no configure-time dependency downloads.
    find_package(GTest 1.14 CONFIG REQUIRED)
    add_executable(clock_tests tests/test_clock.cpp)
    target_link_libraries(clock_tests PRIVATE aegis_simulation GTest::gtest_main)
    include(GoogleTest)
    gtest_discover_tests(clock_tests)
    add_executable(config_tests tests/test_config.cpp)
    target_link_libraries(config_tests PRIVATE aegis_simulation GTest::gtest_main)
    gtest_discover_tests(config_tests)
    add_executable(model_tests tests/test_models.cpp)
    target_link_libraries(model_tests PRIVATE aegis_simulation GTest::gtest_main)
    gtest_discover_tests(model_tests)
    add_executable(spacecraft_tests tests/test_spacecraft.cpp)
    target_link_libraries(spacecraft_tests PRIVATE aegis_simulation GTest::gtest_main)
    gtest_discover_tests(spacecraft_tests)
    add_executable(telemetry_tests tests/test_telemetry.cpp)
    target_link_libraries(telemetry_tests PRIVATE aegis_simulation GTest::gtest_main)
    gtest_discover_tests(telemetry_tests)
endif()
