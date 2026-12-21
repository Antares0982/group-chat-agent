{ nixpkgs }:
{
  config,
  lib,
  pkgs,
  ...
}:
let
  cfg = config.services.group-chat-agent;
  flakePkgs = nixpkgs.legacyPackages.${pkgs.stdenv.hostPlatform.system};
  state = "/var/lib/group-chat-video";
  python = flakePkgs.python314;
  p = python.pkgs;
  video2agent = p.buildPythonPackage {
    pname = "video2agent";
    version = "0.5.1";
    format = "wheel";
    src = pkgs.fetchurl {
      url = "https://files.pythonhosted.org/packages/10/91/725321dfe7b8000161c068b1febddc226b2140dd0f3c76194a22c7a6a78f/video2agent-0.5.1-py3-none-any.whl";
      hash = "sha256-Mrsuko+/+8TKQqtyUbiRk/1b54Br7GB8HRvNKBDwZOQ=";
    };
    # Nixpkgs certifi uses the system CA bundle, updated independently of its Python version.
    pythonRelaxDeps = [ "certifi" ];
    dependencies = with p; [
      certifi
      numpy
      pillow
      pyyaml
      requests
      segno
      yt-dlp
      sherpa-onnx
    ];
    pythonImportsCheck = [
      "video2agent.mcp_server"
      "sherpa_onnx"
    ];
  };
  runtime = python.withPackages (_: [ video2agent ]);
  modelRepo = "csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17/resolve/2365baeacb507f821a0c8120fcee3d484dba7a07";
  modelFile =
    repo: file: hash:
    pkgs.fetchurl {
      urls = map (host: "https://${host}/${repo}/${file}") [
        "huggingface.co"
        "hf-mirror.com"
      ];
      inherit hash;
    };
  models = pkgs.linkFarm "group-chat-video-asr" {
    "sensevoice-int8/model.int8.onnx" =
      modelFile modelRepo "model.int8.onnx"
        "sha256-xx8M4AvslbB3ROEWNF4z2Mu+CM74ljgs+Qe/S1GizVE=";
    "sensevoice-int8/tokens.txt" =
      modelFile modelRepo "tokens.txt"
        "sha256-9EnrKNxWdTPX+lm+NOKryoeE93GFDHikf7cxoxQpodw=";
    "silero_vad.onnx" =
      modelFile "csukuangfj/vad/resolve/fba88cd2e921609e7675c3aaf51e0b9b295da4bc" "silero_vad.onnx"
        "sha256-o16/Uv085fFGmyo2FY26dhvEe5c+ozgrMYbKFbH1ryg=";
  };
  policy = pkgs.writeText "video2agent-cache.json" (
    builtins.toJSON {
      cacheExpire = true;
      cacheDays = 14;
    }
  );
  serviceConfig = {
    User = "group-chat-video";
    Group = "group-chat";
    StateDirectory = "group-chat-video";
    StateDirectoryMode = "0700";
    UMask = "0077";
    PrivateTmp = true;
    PrivateDevices = true;
    ProtectHome = true;
    ProtectSystem = "strict";
    NoNewPrivileges = true;
    BindReadOnlyPaths = [
      "${models}:${state}/models/asr"
      "${policy}:${state}/ui-settings.json"
    ];
  };
  environment = cfg.environment // {
    VIDEO2AGENT_HOME = state;
    VIDEO2AGENT_NO_UPDATE_CHECK = "1";
    SSL_CERT_FILE = "${pkgs.cacert}/etc/ssl/certs/ca-bundle.crt";
  };
in
{
  config = lib.mkIf (cfg.enable && cfg.video.enable) {
    users.users.group-chat-video = {
      isSystemUser = true;
      group = "group-chat";
    };
    systemd.services.group-chat-video = {
      description = "Shared Bilibili Video2Agent MCP service";
      wantedBy = [ "multi-user.target" ];
      path = [
        pkgs.ffmpeg-headless
        p.yt-dlp
      ];
      environment = environment // {
        PYTHONPATH = "${../.}";
      };
      serviceConfig = serviceConfig // {
        RuntimeDirectory = "group-chat-video";
        RuntimeDirectoryPreserve = "yes";
        RuntimeDirectoryMode = "0750";
        ExecStart = "${runtime}/bin/python -m group_chat.video_service";
        Restart = "on-failure";
      };
    };
    systemd.services.group-chat-video-gc = {
      description = "Release expired Video2Agent media";
      inherit environment;
      serviceConfig = serviceConfig // {
        Type = "oneshot";
        ExecStart = "${runtime}/bin/video2agent gc --auto";
      };
    };
    systemd.timers.group-chat-video-gc = {
      wantedBy = [ "timers.target" ];
      timerConfig = {
        OnCalendar = "daily";
        Persistent = true;
      };
    };
  };
}
