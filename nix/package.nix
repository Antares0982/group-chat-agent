{ inputs, system }:
let
  pkgs = inputs.nixpkgs.legacyPackages.${system};
  source = ../.;
  workspace = inputs.uv2nix.lib.workspace.loadWorkspace { workspaceRoot = source; };
  pythonSet =
    (pkgs.callPackage inputs.pyproject-nix.build.packages {
      python = pkgs.python314;
    }).overrideScope
      (
        pkgs.lib.composeManyExtensions [
          inputs.pyproject-build-systems.overlays.default
          (workspace.mkPyprojectOverlay { sourcePreference = "wheel"; })
          (_final: prev: {
            openai-codex-cli-bin = prev.openai-codex-cli-bin.overrideAttrs (old: {
              buildInputs = (old.buildInputs or [ ]) ++ [ pkgs.ncurses ];
            });
          })
        ]
      );
  env = pythonSet.mkVirtualEnv "group-chat-agent" workspace.deps.default;
in
pkgs.runCommand "group-chat-agent" { } ''
  mkdir -p "$out/bin"
  for program in group-chat-worker group-chat-gateway python; do
    ln -s "${env}/bin/$program" "$out/bin/$program"
  done
  cd ${source}
  PYTHONDONTWRITEBYTECODE=1 ${env}/bin/python -m unittest discover -s tests
''
