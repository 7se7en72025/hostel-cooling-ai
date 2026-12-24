cmake_minimum_required(VERSION 3.20)
project(hostel_planner LANGUAGES CXX)

if(NOT CMAKE_BUILD_TYPE AND NOT CMAKE_CONFIGURATION_TYPES)
  set(CMAKE_BUILD_TYPE Release)
endif()

find_package(Threads REQUIRED)
add_library(hostel_planner SHARED planner.cpp)
target_compile_features(hostel_planner PRIVATE cxx_std_17)
target_link_libraries(hostel_planner PRIVATE Threads::Threads)
# Results must match the Python reference, so forbid value-changing maths.
target_compile_options(hostel_planner PRIVATE
  $<$<CXX_COMPILER_ID:MSVC>:/W4 /fp:precise>
  $<$<NOT:$<CXX_COMPILER_ID:MSVC>>:-Wall -Wextra -ffp-contract=off>)

# Place the library beside native.py, whichever generator is used.
set(out "${CMAKE_CURRENT_SOURCE_DIR}/../hostel_cooling")
set_target_properties(hostel_planner PROPERTIES
  PREFIX "" OUTPUT_NAME "_planner"
  RUNTIME_OUTPUT_DIRECTORY "$<1:${out}>"
  LIBRARY_OUTPUT_DIRECTORY "$<1:${out}>")
