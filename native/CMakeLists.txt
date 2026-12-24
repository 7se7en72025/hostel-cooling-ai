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

set(SANITIZE "" CACHE STRING "Sanitizers for planner_check, such as address,undefined")
if(SANITIZE)
  add_executable(planner_check check.cpp)
  target_compile_features(planner_check PRIVATE cxx_std_17)
  target_link_libraries(planner_check PRIVATE Threads::Threads)
  if(MSVC)
    target_compile_options(planner_check PRIVATE /W4 /EHsc /Zi /fsanitize=${SANITIZE})
    target_link_options(planner_check PRIVATE /DEBUG /INCREMENTAL:NO)
  else()
    set(flags -fsanitize=${SANITIZE} -fno-sanitize-recover=all -fno-omit-frame-pointer)
    target_compile_options(planner_check PRIVATE -g -Wall -Wextra ${flags})
    target_link_options(planner_check PRIVATE ${flags})
  endif()
endif()
