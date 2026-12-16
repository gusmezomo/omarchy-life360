#!/usr/bin/env bash
# Instala (ou remove, com --uninstall) o life360d como serviço de usuário do systemd.
set -euo pipefail

service=life360d.service
here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
daemon=$here/life360d.py
unit_dir=$HOME/.config/systemd/user
config=$HOME/.config/life360/config.json
state_dir=$HOME/.local/state/life360

uninstall() {
  if [[ -e $unit_dir/$service ]]; then
    systemctl --user disable --now "$service"
    rm -f -- "$unit_dir/$service"
    systemctl --user daemon-reload
    echo "Serviço removido."
  else
    echo "O serviço não está instalado."
  fi
  echo "Config e estado foram mantidos:"
  echo "  $config"
  echo "  $state_dir"
}

config_help() {
  cat <<'HELP'
Falta o ~/.config/life360/config.json. Para criar, rode isto e cole o token
(o header Authorization de uma chamada à API em life360.com):

  install -d -m 700 ~/.config/life360
  read -rsp "Token: " T && echo
  (umask 077; T="$T" python3 -c '
  import json, os
  print(json.dumps({"token": os.environ["T"], "interval": 60}, indent=2))' \
    > ~/.config/life360/config.json); unset T

Depois rode este instalador de novo.
HELP
}

install_service() {
  if [[ ! -f $config ]]; then
    config_help >&2
    exit 1
  fi

  local mode
  mode=$(stat -Lc %a -- "$config")
  if ((8#$mode & 8#177)); then
    chmod 600 -- "$config"
    echo "Aviso: $config estava com permissão $mode; corrigida para 600." >&2
  fi

  # O ReadWritePaths da unit exige que o diretório já exista.
  mkdir -p -- "$state_dir" "$unit_dir"
  chmod 700 -- "$state_dir"

  # Escapa o caminho para as aspas e os especificadores (%) do systemd.
  local path=$daemon unit
  path=${path//\\/\\\\}
  path=${path//\"/\\\"}
  path=${path//%/%%}
  unit=$(<"$here/$service")
  printf '%s\n' "${unit//@DAEMON@/"$path"}" >"$unit_dir/$service"

  systemctl --user daemon-reload
  # Numa atualização o serviço já está rodando, e enable --now não o reinicia.
  systemctl --user try-restart "$service"
  systemctl --user enable --now "$service"
  echo "Serviço instalado: $unit_dir/$service"
}

case "${1-}" in
  "") install_service ;;
  --uninstall) uninstall ;;
  *)
    echo "Uso: install.sh [--uninstall]" >&2
    exit 2
    ;;
esac
