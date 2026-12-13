{
  config,
  lib,
  pkgs,
  ...
}:
let
  cfg = config.services.group-chat-agent;
  agy = lib.getExe cfg.agyPackage;
  user = "group-chat-gemini";
  state = "/var/lib/${user}";
  cli = "${state}/.gemini/antigravity-cli";
  settings = pkgs.writeText "group-chat-agy-settings.json" (
    builtins.toJSON {
      agentMode = "";
      toolPermission = "request-review";
      allowNonWorkspaceAccess = false;
      permissions = {
        allow = [ "mcp(group_tools/*)" ];
        deny = [
          "read_file(*)"
          "write_file(*)"
          "command(*)"
          "read_url(*)"
          "execute_url(*)"
        ];
      };
    }
  );
  loginEnv = cfg.environment // {
    HOME = state;
    SSL_CERT_FILE = "${pkgs.cacert}/etc/ssl/certs/ca-bundle.crt";
  };
  login = pkgs.writeShellApplication {
    name = "group-chat-gemini-login";
    runtimeInputs = [ pkgs.systemd ];
    text = ''
      if (( EUID != 0 )); then
        echo "Run sudo group-chat-gemini-login" >&2
        exit 1
      fi
      systemctl stop ${user}.service
      systemd-run --unit=group-chat-gemini-login --collect --quiet --wait --pty \
        --uid=${user} --gid=${user} --service-type=exec \
        -p StateDirectory=${user} -p StateDirectoryMode=0700 -p UMask=0077 \
        -p WorkingDirectory=${state} -p ProtectHome=true -p PrivateTmp=true \
        ${lib.escapeShellArgs (lib.mapAttrsToList (k: v: "--setenv=${k}=${v}") loginEnv)} \
        ${agy} acp --login --disable-telemetry
      systemctl start ${user}.service
      systemctl is-active ${user}.service
    '';
  };
in
{
  options.services.group-chat-agent.agyPackage = lib.mkOption {
    type = lib.types.package;
    default = pkgs.antigravity-cli;
    defaultText = lib.literalExpression "pkgs.antigravity-cli";
    description = "Antigravity CLI used by the Gemini worker and interactive login.";
  };

  config = lib.mkIf cfg.enable {
    environment.systemPackages = [ login ];
    users.users.${user}.home = state;
    systemd.tmpfiles.rules = [
      "d ${state} 0700 ${user} ${user} -"
      "d ${state}/.gemini 0700 ${user} ${user} -"
      "d ${cli} 0700 ${user} ${user} -"
    ];
    systemd.services.${user} = {
      environment.GROUP_CHAT_AGY = agy;
      serviceConfig = {
        ExecCondition = "${cfg.package}/bin/python -I -m group_chat.backends.acp";
        BindReadOnlyPaths = [ "${settings}:${cli}/settings.json" ];
      };
    };
  };
}
