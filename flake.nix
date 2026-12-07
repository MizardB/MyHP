{
  description = "myhp — CLI and library for HP Prime (G1 / G2) calculators over Linux hidraw";

  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";
  };

  outputs = { self, nixpkgs }:
    let
      supportedSystems = [ "x86_64-linux" "aarch64-linux" ];
      forAllSystems = f:
        nixpkgs.lib.genAttrs supportedSystems (system:
          let
            pkgs = import nixpkgs { inherit system; };
          in
          f system pkgs
        );
    in
    {
      packages = forAllSystems (system: pkgs:
        let
          fs = pkgs.lib.fileset;
          noPyc = dir: fs.fileFilter (file: !file.hasExt "pyc") dir;
          src = fs.toSource {
            root = ./.;
            fileset = fs.unions [
              ./pyproject.toml
              ./README.md
              (noPyc ./myhp)
              (if builtins.pathExists ./tests then noPyc ./tests else fs.empty)
            ];
          };

          mkMyhp = { withPdf ? true }:
            pkgs.python3Packages.buildPythonApplication {
              pname = "myhp";
              version = "0.1.0";
              pyproject = true;
              inherit src;

              build-system = with pkgs.python3Packages; [
                setuptools
              ];

              dependencies = pkgs.lib.optionals withPdf (with pkgs.python3Packages; [
                pypdfium2
                pillow
              ]);

              nativeCheckInputs = with pkgs.python3Packages; [
                pytestCheckHook
              ];

              meta = {
                description = "Python tool and library for communication with HP Prime graphing calculators";
                mainProgram = "myhp";
                license = pkgs.lib.licenses.gpl3Plus;
                platforms = pkgs.lib.platforms.linux;
              };
            };
        in
        {
          myhp = mkMyhp { withPdf = true; };
          minimal = mkMyhp { withPdf = false; };
          default = self.packages.${system}.myhp;
        }
      );

      apps = forAllSystems (system: _pkgs: {
        default = {
          type = "app";
          program = "${self.packages.${system}.default}/bin/myhp";
        };
      });

      devShells = forAllSystems (_system: pkgs: {
        default = pkgs.mkShell {
          packages = [
            (pkgs.python3.withPackages (ps: with ps; [
              pypdfium2
              pillow
              pytest
              setuptools
            ]))
            pkgs.poppler-utils
            pkgs.imagemagick
          ];

          shellHook = ''
            export PYTHONPATH="$PWD''${PYTHONPATH:+:$PYTHONPATH}"
            echo "myhp devShell listo."
            echo "  Tests : pytest"
            echo "  CLI   : python -m myhp.cli --help"
          '';
        };
      });
    };
}
