#!/usr/bin/env bash
set -euo pipefail

if (( EUID == 0 )); then
  echo 'Run install-server.sh as the normal user.' >&2
  exit 1
fi

source_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
data_dir="$HOME/.local/share/server-housekeeping"
bin_dir="$HOME/.local/bin"
unit_dir="$HOME/.config/systemd/user"
mkdir -p -- "$data_dir" "$bin_dir" "$unit_dir"
if [[ -e "$bin_dir/server-housekeeping" || -L "$bin_dir/server-housekeeping" ]]; then
  if [[ ! -L "$bin_dir/server-housekeeping" || $(readlink -- "$bin_dir/server-housekeeping") != "$data_dir/housekeeping.py" ]]; then
    echo "Refusing to replace unrelated command: $bin_dir/server-housekeeping" >&2
    exit 1
  fi
else
  ln -s -- "$data_dir/housekeeping.py" "$bin_dir/server-housekeeping"
fi
install -m 0755 -- "$source_dir/housekeeping.py" "$data_dir/housekeeping.py"
install -m 0644 -- "$source_dir/systemd/user/server-housekeeping.service" "$unit_dir/server-housekeeping.service"
install -m 0644 -- "$source_dir/systemd/user/server-housekeeping.timer" "$unit_dir/server-housekeeping.timer"
systemd-analyze --user verify "$unit_dir/server-housekeeping.service" "$unit_dir/server-housekeeping.timer"
systemctl --user daemon-reload
systemctl --user enable --now server-housekeeping.timer
echo 'Installed server housekeeping. Preview with server-housekeeping --server-safe.'
