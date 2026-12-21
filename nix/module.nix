{ self, nixpkgs }:
{
  config,
  lib,
  pkgs,
  ...
}:
let
  cfg = config.services.group-chat-agent;
  flakePkgs = nixpkgs.legacyPackages.${pkgs.stdenv.hostPlatform.system};
  app = cfg.package;
  codes = [
    "gpt"
    "gemini"
    "deepseek"
  ];
  service = {
    Type = "exec";
    Restart = "on-failure";
    RestartSec = "4s";
    UMask = "0077";
    StateDirectoryMode = "0700";
    ProtectHome = true;
    ProtectSystem = "strict";
    PrivateTmp = true;
    PrivateDevices = true;
    NoNewPrivileges = true;
    ProtectKernelTunables = true;
    ProtectControlGroups = true;
    ProtectKernelModules = true;
    TimeoutStopSec = "30s";
    KillMode = "control-group";
  };
  runtime = pkgs.buildEnv {
    name = "group-chat-shell";
    paths = with pkgs; [
      bash
      coreutils
      findutils
      gnugrep
      gnused
      ripgrep
      git
      (flakePkgs.python314.withPackages (p: [ p.pillow ]))
    ];
  };
  closure = pkgs.closureInfo { rootPaths = [ runtime ]; };
  requirement = (pkgs.formats.toml { }).generate "group-codex-requirements.toml" {
    allowed_approval_policies = [ "never" ];
    allowed_sandbox_modes = [
      "workspace-write"
      "read-only"
    ];
    allow_login_shell = false;
    permissions.filesystem.deny_read = [
      "/var/lib/group-chat-gpt"
      "/run/group-chat"
      "/run/codex-auth"
      "/run/credentials"
      "/etc/group-chat-private"
    ];
  };
  codexConfig = (pkgs.formats.toml { }).generate "group-codex.toml" (
    lib.recursiveUpdate {
      web_search = "live";
      sandbox_workspace_write.network_access = true;
      features = {
        shell_snapshot = false;
        retain_client_developer_messages = true;
      };
    } cfg.codexSettings
  );
  prep = pkgs.writeText "group-chat-workdirs.py" ''
    import json, os, pwd, subprocess, sys
    from pathlib import Path
    from group_chat.config import Config
    cfg = Config.load()
    if cfg.work != Path(sys.argv[1]) or set(cfg.agents) != {"gpt","gemini","deepseek"}:
        raise ValueError("Workspace root or worker registry mismatch")
    group = cfg.work/cfg.group
    group.mkdir(mode=0o711,exist_ok=True)
    if group.is_symlink() or group.stat().st_uid != 0: raise ValueError("Unsafe group directory")
    for code in cfg.agents:
        path = group/code
        path.mkdir(mode=0o700,exist_ok=True)
        if path.is_symlink(): raise ValueError("Unsafe agent workspace")
        user = pwd.getpwnam("group-chat-"+code)
        os.chown(path,user.pw_uid,user.pw_gid)
    # Only the selected GPT leaf is mounted into its private systemd root.
    # The parent directories there can be enumerated by Codex's filesystem sandbox.
    overrides = Path("/run/systemd/system/group-chat-gpt.service.d")
    overrides.mkdir(parents=True, exist_ok=True)
    mount_file = overrides / "60-workspace.conf"
    source = str(group / "gpt").replace("%", "%%")
    content = "[Service]\nBindPaths=" + json.dumps(source, ensure_ascii=False) + "\n"
    if not mount_file.exists() or mount_file.read_text() != content:
        temporary = mount_file.with_suffix(".new")
        temporary.write_text(content)
        temporary.replace(mount_file)
        subprocess.run(["${pkgs.systemd}/bin/systemctl", "daemon-reload"], check=True)
  '';
  worker =
    code:
    let
      user = "group-chat-${code}";
      opts = cfg.credentials.${code} or { };
      state = "/var/lib/${user}";
    in
    {
      name = user;
      value = {
        description = "QQ group chat worker (${code})";
        after = [
          "group-chat-gateway.service"
          "group-chat-workspaces.service"
        ]
        ++ lib.optional cfg.video.enable "group-chat-video.service";
        requires = [ "group-chat-workspaces.service" ];
        wants = [
          "group-chat-gateway.service"
        ]
        ++ lib.optional cfg.video.enable "group-chat-video.service";
        wantedBy = [ "multi-user.target" ];
        path = [
          runtime
          pkgs.bubblewrap
          pkgs.uv
        ]
        ++ cfg.extraPackages;
        environment = cfg.environment // {
          HOME = state;
          GROUP_SHELL_CLOSURE = "${closure}/store-paths";
          GROUP_SHELL_RUNTIME = "${runtime}";
          SSL_CERT_FILE = "${pkgs.cacert}/etc/ssl/certs/ca-bundle.crt";
        };
        serviceConfig =
          service
          // {
            User = user;
            Group = user;
            StateDirectory = user;
            Restart = "always";
            ReadWritePaths = [ cfg.workspaceRoot ];
            LoadCredential = [ "config:${cfg.configFile}" ] ++ lib.mapAttrsToList (k: v: "${k}:${v}") opts;
            ExecStart = "${app}/bin/group-chat-worker ${code}";
          }
          // lib.optionalAttrs (code == "gpt") {
            RootDirectory = "/var/lib/group-chat-gpt-root";
            MountAPIVFS = true;
            BindPaths = [ state ];
            CapabilityBoundingSet = "";
            AmbientCapabilities = "";
            ProtectKernelTunables = false;
            RestrictNamespaces = "user mnt pid net ipc uts cgroup";
            RestrictSUIDSGID = true;
            BindReadOnlyPaths = [
              "/nix/store"
              "/run/group-chat"
              "/run/codex-auth"
              "/etc/resolv.conf"
              "/etc/hosts"
              "/etc/localtime"
              "${pkgs.bash}/bin/bash:/bin/sh"
              "${pkgs.coreutils}/bin/env:/usr/bin/env"
              "${pkgs.emptyDirectory}:${state}/codex/tmp/arg0-linux"
              "${requirement}:/etc/codex/requirements.toml"
              "${codexConfig}:${state}/codex/config.toml"
            ]
            ++ lib.optional cfg.video.enable "/run/group-chat-video"
            ++ cfg.codexMounts;
          };
      };
    };
  mkStrings =
    default:
    lib.mkOption {
      type = lib.types.attrsOf lib.types.str;
      inherit default;
    };
in
{
  imports = [
    (import ./video.nix { inherit nixpkgs; })
    ./agy.nix
  ];
  options.services.group-chat-agent = {
    video.enable = lib.mkEnableOption "shared Bilibili video understanding tools";
    enable = lib.mkEnableOption "shared OneBot group chat gateway and independent workers";
    package = lib.mkOption {
      type = lib.types.package;
      default = self.packages.${pkgs.stdenv.hostPlatform.system}.default;
    };
    configFile = lib.mkOption { type = lib.types.str; };
    workspaceRoot = lib.mkOption {
      type = lib.types.str;
      default = "/var/lib/group-chat-work";
    };
    credentials = lib.mkOption {
      type = lib.types.attrsOf (lib.types.attrsOf lib.types.str);
      default = { };
    };
    environment = mkStrings { };
    codexSettings = lib.mkOption {
      type = (pkgs.formats.toml { }).type;
      default = { };
    };
    codexMounts = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [ ];
    };
    extraPackages = lib.mkOption {
      type = lib.types.listOf lib.types.package;
      default = [ ];
    };
  };
  config = lib.mkIf cfg.enable {
    users.groups = lib.genAttrs ([ "group-chat" ] ++ map (c: "group-chat-${c}") codes) (_: { });
    users.users = builtins.listToAttrs (
      map (code: {
        name = "group-chat-${code}";
        value = {
          isSystemUser = true;
          group = if code == "gateway" then "group-chat" else "group-chat-${code}";
          extraGroups = lib.optional (code != "gateway") "group-chat";
        };
      }) ([ "gateway" ] ++ codes)
    );
    systemd.tmpfiles.rules = [
      "d ${cfg.workspaceRoot} 0711 root root -"
      "d /var/lib/group-chat-gpt-root 0755 root root -"
      "d /var/lib/group-chat-gpt 0700 group-chat-gpt group-chat-gpt -"
      "d /var/lib/group-chat-gpt/codex 0700 group-chat-gpt group-chat-gpt -"
    ];
    systemd.services = {
      group-chat-workspaces = {
        description = "Create separate agent workspaces";
        serviceConfig = {
          Type = "oneshot";
          RemainAfterExit = true;
          LoadCredential = "config:${cfg.configFile}";
          ExecStart = "${app}/bin/python ${prep} ${cfg.workspaceRoot}";
        };
      };
      group-chat-gateway = {
        description = "QQ group chat OneBot gateway";
        wantedBy = [ "multi-user.target" ];
        after = [ "network-online.target" ];
        wants = [ "network-online.target" ];
        environment = cfg.environment;
        serviceConfig = service // {
          Type = "notify";
          User = "group-chat-gateway";
          Group = "group-chat";
          RuntimeDirectory = "group-chat";
          RuntimeDirectoryMode = "0750";
          StateDirectory = "group-chat-gateway";
          LoadCredential = [
            "config:${cfg.configFile}"
          ]
          ++ lib.mapAttrsToList (k: v: "${k}:${v}") cfg.credentials.gateway;
          ExecStart = "${app}/bin/group-chat-gateway";
        };
      };
    }
    // builtins.listToAttrs (map worker codes);
  };
}
