# SPDX-License-Identifier: MIT
# Copyright (c) 2025 LibreLane Contributors
# Copyright (c) 2023-2025 UmbraLogic Technologies LLC
{
  lib,
  llvmPackages,
  fetchGitHubSnapshot,
  openroad-abc,
  qt5,
  opensta,
  boost186,
  eigen,
  cudd,
  tcl,
  tclreadline,
  python3,
  readline,
  yaml-cpp,
  spdlog,
  libffi,
  lemon-graph,
  or-tools,
  glpk,
  zlib,
  clp,
  cbc,
  re2,
  # Compile-time requirements
  cmake,
  ninja,
  git,
  gtest,
  darwin,
  swig,
  pkg-config,
  gnumake,
  flex,
  bison,
  buildEnv,
  makeBinaryWrapper,
  ctestCheckHook,
  tclint,
  # Environments
  openroad,
  buildPythonEnvForInterpreter,
  # top
  version ? "26.4.post5",
  rev ? null,
  sha256 ? "sha256-aYxUhp/PdwHk3GVtxoVNJRKGaTSP1aOZfXtf9xG0bBs=",
  # tests tend to time out and fail, esp on Darwin. imperatively it's easy to
  # re-run them but in Nix it starts the long compile all over again.
  enableTesting ? false,
}:
let
  stdenv = llvmPackages.stdenv;
  cmakeFlagsCommon = debug: [
    "-DTCL_LIBRARY=${tcl}/lib/libtcl${stdenv.hostPlatform.extensions.sharedLibrary}"
    "-DTCL_HEADER=${tcl}/include/tcl.h"
    "-DUSE_SYSTEM_BOOST:BOOL=ON"
    "-DCMAKE_CXX_FLAGS=-Wno-deprecated-declarations -DBOOST_STACKTRACE_GNU_SOURCE_NOT_REQUIRED=1 -I${eigen}/include/eigen3 ${lib.strings.optionalString debug "-g -O0"}"
    "-DCUDD_LIB=${cudd}/lib/libcudd.a"
  ];
  join_flags = lib.strings.concatMapStrings (x: " \"${x}\" ");
in
stdenv.mkDerivation (finalAttrs: {
  __structuredAttrs = true; # better serialization; enables spaces in cmakeFlags

  pname = "openroad";
  inherit version;

  src = fetchGitHubSnapshot {
    owner = "librelane";
    repo = "OpenROAD";
    rev = if rev == null then "v${version}" else rev;
    hash = sha256;
  };

  cmakeFlags =
    (
      #                debug:
      cmakeFlagsCommon false
    )
    ++ [
      (lib.cmakeBool "ENABLE_TESTS" enableTesting)
      (lib.cmakeBool "USE_SYSTEM_ABC" true)
      (lib.cmakeBool "USE_SYSTEM_OPENSTA" true)
      (lib.cmakeFeature "OPENSTA_INCLUDE_DIR" "${opensta.dev}/include")
      (lib.cmakeFeature "OPENSTA_HOME" "${opensta.dev}")
      (lib.cmakeFeature "ABC_LIBRARY" "${openroad-abc}/lib/libabc.a")
      (lib.cmakeFeature "OPENROAD_VERSION" "lln-${finalAttrs.version}")
    ];

  postPatch = ''
    patchShebangs .

    pushd third-party/slang-elab/third_party/slang
    grep -rl "fmt/core.h" | xargs -n1 sed -i 's@fmt/core.h@fmt/format.h@'
    popd
  '';

  qt5Libs = with qt5; [
    qtbase
    qtcharts
    qtsvg
    qtdeclarative
  ];

  buildInputs = [
    openroad-abc
    boost186
    eigen
    cudd
    tcl
    python3
    readline
    tclreadline
    spdlog
    libffi
    llvmPackages.openmp
    llvmPackages.libunwind

    lemon-graph
    opensta
    glpk
    zlib
    clp
    cbc
    gtest
    yaml-cpp

    re2
    or-tools
  ]
  ++ finalAttrs.qt5Libs;

  nativeBuildInputs = [
    swig
    pkg-config
    cmake
    gnumake
    flex
    bison
    ninja
    qt5.wrapQtAppsHook
    llvmPackages.clang-tools
    tclint
    ctestCheckHook
  ]
  ++ lib.optionals stdenv.hostPlatform.isDarwin [
    darwin.DarwinTools # sw_vers
  ];

  shellHook = ''
    ord-format-changed() {
      ${git}/bin/git diff --name-only | grep -E '\.(cpp|cc|c|h|hh)$' | xargs clang-format -i -style=file:.clang-format
      ${git}/bin/git diff --name-only | grep -E '\.(tcl)$' | xargs tclfmt --in-place
    }
    alias ord-cmake-nix='cmake -DCMAKE_BUILD_TYPE=Release ${join_flags finalAttrs.cmakeFlags} -G Ninja'
    alias ord-cmake-debug='cmake -DCMAKE_BUILD_TYPE=Debug ${
      join_flags (
        #                debug:
        cmakeFlagsCommon true
      )
    } -G Ninja'
    alias ord-cmake-release='cmake -DCMAKE_BUILD_TYPE=Release ${
      join_flags (
        #                debug:
        cmakeFlagsCommon false
      )
    } -G Ninja'
  '';

  doCheck = enableTesting;

  passthru = {
    inherit python3;
    withPythonPackages = buildPythonEnvForInterpreter {
      target = openroad;
      inherit lib;
      inherit buildEnv;
      inherit makeBinaryWrapper;
    };
  };

  meta = {
    description = "OpenROAD's unified application implementing an RTL-to-GDS flow";
    homepage = "https://theopenroadproject.org";
    # OpenROAD code is BSD-licensed, but OpenSTA is GPLv3 licensed,
    # so the combined work is GPLv3
    license = lib.licenses.gpl3Plus;
    platforms = lib.platforms.linux ++ lib.platforms.darwin;
  };
})
