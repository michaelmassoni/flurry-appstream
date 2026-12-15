{
  description = "AppStream data for NixOS channels, generated from the binary cache, for Flurry";

  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";

  outputs = { self, nixpkgs }:
    let
      systems = [ "x86_64-linux" "aarch64-linux" ];
      forAll = f: nixpkgs.lib.genAttrs systems (system: f nixpkgs.legacyPackages.${system});
    in
    {
      packages = forAll (pkgs: rec {
        flurry-appstream = pkgs.python3.pkgs.buildPythonApplication {
          pname = "flurry-appstream";
          version = "0.1.0";
          pyproject = true;
          src = pkgs.lib.fileset.toSource {
            root = ./.;
            fileset = pkgs.lib.fileset.unions [ ./pyproject.toml ./flurry_appstream ./tests ];
          };
          build-system = [ pkgs.python3.pkgs.setuptools ];
          dependencies = with pkgs.python3.pkgs; [ brotli pillow ];
          makeWrapperArgs = [ "--prefix" "PATH" ":" (pkgs.lib.makeBinPath [ pkgs.appstream ]) ];
          nativeCheckInputs = [ pkgs.python3.pkgs.pytestCheckHook pkgs.appstream ];
        };
        default = flurry-appstream;
      });

      devShells = forAll (pkgs: {
        default = pkgs.mkShell {
          packages = [
            (pkgs.python3.withPackages (ps: [ ps.brotli ps.pillow ps.pytest ]))
            pkgs.appstream
            pkgs.ruff
          ];
        };
      });
    };
}
