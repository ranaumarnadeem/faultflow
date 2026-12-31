# The ISCAS netlists both test suites read (tests/benchmarks/*/synth*/), made from the
# tracked Verilog by tools/make_benchmarks.py: the same Yosys flow as the tool's own.
{
  lib,
  stdenv,
  version,
  python3,
  yosys,
}:

stdenv.mkDerivation {
  pname = "faultflow-benchmarks";
  inherit version;

  src = lib.fileset.toSource {
    root = ../.;
    fileset = lib.fileset.unions [
      ../tools/make_benchmarks.py
      ../faultflow
      ../VERSION
      ../cells
      ../tests/benchmarks
    ];
  };

  nativeBuildInputs = [
    python3
    yosys
  ];
  dontConfigure = true;

  buildPhase = ''
    runHook preBuild
    python3 tools/make_benchmarks.py --force
    runHook postBuild
  '';

  # Only the made folders: $out/iscas85/synth_sky130/..., to copy over tests/benchmarks.
  installPhase = ''
    runHook preInstall
    for made in tests/benchmarks/*/synth*; do
      mkdir -p "$out/$(basename "$(dirname "$made")")"
      cp -r "$made" "$out/$(basename "$(dirname "$made")")/"
    done
    runHook postInstall
  '';
}
