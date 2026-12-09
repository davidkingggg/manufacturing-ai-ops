$ErrorActionPreference = "Stop"

$LocalDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$RemoteHost = "app-node-01"
$RemoteDir = "/home/deploy/apps/ops-panel"

Write-Host "[1/4] Preparing remote directories..."
ssh $RemoteHost "mkdir -p $RemoteDir/static $RemoteDir/data $RemoteDir/logs ~/.config/systemd/user"

Write-Host "[2/4] Uploading files (excluding .env, data, logs)..."
$RootFiles = @(
    "server.py",
    "collectors.py",
    "tasks.py",
    "bots.py",
    "set_password.py",
    "config.json",
    "ops-panel.service",
    "README.md"
) | ForEach-Object { Join-Path $LocalDir $_ }

scp @RootFiles "${RemoteHost}:${RemoteDir}/"
scp "$LocalDir/static/*" "${RemoteHost}:${RemoteDir}/static/"

Write-Host "[3/4] Normalizing line endings (LF) and installing systemd user unit..."
$RemoteCmd = @'
set -euo pipefail
cd /home/deploy/apps/ops-panel
find . -maxdepth 2 -type f \( -name '*.py' -o -name '*.sh' -o -name '*.service' -o -name '*.json' -o -name '*.html' -o -name '*.js' -o -name '*.css' \) -exec sed -i 's/\r$//' {} +
chmod +x server.py set_password.py
cp ops-panel.service ~/.config/systemd/user/ops-panel.service
export XDG_RUNTIME_DIR="/run/user/$(id -u)"
systemctl --user daemon-reload
if [ -f .env ]; then
  systemctl --user enable --now ops-panel.service
  systemctl --user restart ops-panel.service
  systemctl --user status ops-panel.service --no-pager | head -12
else
  echo "NOTICE: .env not found yet. Run: python3 set_password.py && systemctl --user enable --now ops-panel.service"
fi
'@
$RemoteBytes = [System.Text.Encoding]::UTF8.GetBytes(($RemoteCmd -replace "`r", ""))
$RemoteB64 = [Convert]::ToBase64String($RemoteBytes)
ssh $RemoteHost "echo $RemoteB64 | base64 -d | bash -s"

Write-Host "[4/4] Done."
