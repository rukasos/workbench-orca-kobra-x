# Instalador 1-Clique — Anycubic Cloud Workbench (Kobra X) para OrcaSlicer 2.5+
# Uso: Feche o OrcaSlicer antes de executar este script.
$ErrorActionPreference = "Stop"

Write-Host "==========================================================" -ForegroundColor Cyan
Write-Host "  Anycubic Cloud Workbench — Instalador Kobra X (Orca 2.5)" -ForegroundColor Cyan
Write-Host "==========================================================" -ForegroundColor Cyan

# 1. Segurança: garantir que o OrcaSlicer está fechado
$orcaRunning = Get-Process -Name "*orca*" -ErrorAction SilentlyContinue
if ($orcaRunning) {
    Write-Host "[ERRO] O OrcaSlicer esta aberto (PID: $($orcaRunning.Id -join ', '))." -ForegroundColor Red
    Write-Host "       Feche o OrcaSlicer completamente e execute este instalador novamente." -ForegroundColor Yellow
    exit 1
}

$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$srcPlugin = Join-Path $scriptDir "anycubic_cloud_workbench.py"
if (-not (Test-Path $srcPlugin)) {
    Write-Host "[ERRO] Arquivo nao encontrado: $srcPlugin" -ForegroundColor Red
    exit 1
}

# 2. Localizar OrcaSlicer Python 3.12 embutido (para derivar a API Key exata desta maquina)
$orcaPyCandidates = @(
    "$env:ProgramFiles\OrcaSlicer\python\python.exe",
    "$env:LOCALAPPDATA\Programs\OrcaSlicer\python\python.exe"
)
$orcaPy = $orcaPyCandidates | Where-Object { Test-Path $_ } | Select-Object -First 1
if (-not $orcaPy) {
    Write-Host "[ERRO] OrcaSlicer 2.5+ nao encontrado em Program Files nem LocalAppData." -ForegroundColor Red
    Write-Host "       Instale o OrcaSlicer 2.5.0+ primeiro e abra-o ao menos uma vez." -ForegroundColor Yellow
    exit 1
}

$orcaAppData = Join-Path $env:APPDATA "OrcaSlicer"
if (-not (Test-Path $orcaAppData)) {
    Write-Host "[ERRO] Pasta %APPDATA%\OrcaSlicer nao existe. Abra e feche o OrcaSlicer ao menos uma vez." -ForegroundColor Red
    exit 1
}

# 3. Instalar plugin local
$pluginDir = Join-Path $orcaAppData "orca_plugins\anycubic_cloud_workbench"
New-Item -ItemType Directory -Force -Path $pluginDir | Out-Null
Copy-Item -Path $srcPlugin -Destination (Join-Path $pluginDir "anycubic_cloud_workbench.py") -Force
Write-Host "[OK] Plugin instalado em: $pluginDir" -ForegroundColor Green

# 4. Detectar pasta de usuario ativa (Orca Cloud preset_folder ou default)
$presetFolder = "default"
$confPath = Join-Path $orcaAppData "OrcaSlicer.conf"
if (Test-Path $confPath) {
    $m = Select-String -Path $confPath -Pattern '"preset_folder"\s*:\s*"([^"]+)"' | Select-Object -First 1
    if ($m -and $m.Matches.Groups[1].Value) {
        $presetFolder = $m.Matches.Groups[1].Value
    }
}
Write-Host "[OK] Pasta de usuario detectada: $presetFolder" -ForegroundColor Green

# 5. Derivar a API Key deterministica desta maquina e criar preset Kobra X Cloud
$pyCreate = @'
import os, sys, json, hashlib, uuid, platform, getpass

preset_folder = sys.argv[1]
seed = "|".join([
    "anycubic-cloud-plugin/bridge/v1",
    str(uuid.getnode()),
    platform.node(),
    getpass.getuser(),
])
bridge_key = hashlib.sha256(seed.encode("utf-8")).hexdigest()

machine_dir = os.path.join(os.environ["APPDATA"], "OrcaSlicer", "user", preset_folder, "machine")
os.makedirs(machine_dir, exist_ok=True)

preset_name = "Anycubic Kobra X 0.4 nozzle - Anycubic Cloud"
preset = {
    "from": "User",
    "host_type": "octoprint",
    "inherits": "Anycubic Kobra X 0.4 nozzle",
    "instantiation": "true",
    "machine_max_acceleration_extruding": ["10000"],
    "name": preset_name,
    "print_host": "127.0.0.1:5766",
    "print_host_webui": "",
    "printer_settings_id": preset_name,
    "printhost_apikey": bridge_key,
    "type": "machine",
    "version": "2.5.2.0"
}

json_path = os.path.join(machine_dir, f"{preset_name}.json")
with open(json_path, "w", encoding="utf-8", newline="\n") as f:
    json.dump(preset, f, indent=4, ensure_ascii=False)
    f.write("\n")

# Remover .info se existir para evitar HTTP 409 no sync do Orca Cloud
info_path = os.path.join(machine_dir, f"{preset_name}.info")
if os.path.exists(info_path):
    os.remove(info_path)

print("PRESET_OK|" + json_path)
'@

$tmpPy = Join-Path $env:TEMP "setup_kobra_cloud_preset.py"
Set-Content -Path $tmpPy -Value $pyCreate -Encoding UTF8
try {
    $out = & $orcaPy $tmpPy $presetFolder
    Write-Host "[OK] Preset de impressora criado: $($out -replace '^PRESET_OK\|', '')" -ForegroundColor Green
} finally {
    if (Test-Path $tmpPy) { Remove-Item $tmpPy -Force }
}

Write-Host ""
Write-Host "================ PROXIMOS PASSOS NO ORCASLICER ================" -ForegroundColor Cyan
Write-Host "1. Abra o OrcaSlicer 2.5+."
Write-Host "2. Clique na setinha ao lado de Arquivo > Plugins > Atualizar."
Write-Host "   (Se houver outro 'Anycubic Cloud' ativado, desmarque-o primeiro!)"
Write-Host "3. Marque 'Ativar' em 'Anycubic Cloud Workbench' e aceite as permissoes."
Write-Host "4. Expanda 'Anycubic Cloud Workbench' e clique no play (>) de:"
Write-Host "   - Anycubic Login  (puxa o token automaticamente do Anycubic Slicer Next)"
Write-Host "   - Select Printer  (selecione sua Anycubic Kobra X)"
Write-Host "5. Na aba Preparar, selecione: 'Anycubic Kobra X 0.4 nozzle - Anycubic Cloud'"
Write-Host "   A ponte 127.0.0.1:5766 e a API Key ja estao configuradas!"
Write-Host "===============================================================" -ForegroundColor Cyan
