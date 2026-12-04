param(
    [string]$Notes = "",
    [string]$PublicRepoUrl = "https://github.com/rukasos/workbench-orca-kobra-x.git",
    [switch]$SkipOrcaCloudRelease
)

$ErrorActionPreference = "Continue"
$env:GIT_TERMINAL_PROMPT = "0"

function Invoke-Git {
    param([string[]]$GitArgs)
    $out = & git @GitArgs 2>&1
    return @{ Code = $LASTEXITCODE; Output = ($out -join "`n") }
}

$SourceDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$PluginFile = Join-Path $SourceDir "anycubic_cloud_workbench.py"

# Reaproveita credencial HTTPS do remote origin local (em memoria, sem logar nem gravar)
$PushRepoUrl = $PublicRepoUrl
$originUrl = (git -C $SourceDir remote get-url origin 2>$null)
if ($originUrl -and $originUrl -match '^https://([^@]+)@github\.com/') {
    $cred = $Matches[1]
    if ($PublicRepoUrl -match '^https://github\.com/(.+)$') {
        $PushRepoUrl = "https://$cred@github.com/$($Matches[1])"
    }
}

if (-not (Test-Path $PluginFile)) {
    throw "Arquivo não encontrado: $PluginFile"
}

# 1. Valida sintaxe Python antes de publicar
python -m py_compile $PluginFile
if ($LASTEXITCODE -ne 0) {
    throw "Erro de sintaxe em anycubic_cloud_workbench.py. Publicação abortada."
}

# 2. Lê PLUGIN_VERSION e calcula SHA-256 exatamente em LF (como raw.githubusercontent.com entrega)
$Content = Get-Content -Raw -Encoding UTF8 $PluginFile
if ($Content -notmatch 'PLUGIN_VERSION\s*=\s*"([^"]+)"') {
    throw "Não foi possível localizar PLUGIN_VERSION em anycubic_cloud_workbench.py"
}
$Version = $Matches[1]
$LfContent = $Content -replace "`r`n", "`n"
$Utf8NoBom = New-Object System.Text.UTF8Encoding($false)
$LfBytes = $Utf8NoBom.GetBytes($LfContent)
$shaObj = [System.Security.Cryptography.SHA256]::Create()
$Sha256 = ([System.BitConverter]::ToString($shaObj.ComputeHash($LfBytes)) -replace '-', '').ToLower()
$shaObj.Dispose()

Write-Host "Publicando Anycubic Cloud Workbench v$Version (SHA256 LF: $Sha256)..." -ForegroundColor Cyan

# 3. Prepara clone temporário do repositório público
$TempDir = Join-Path $env:TEMP ("wb_public_release_" + [guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Path $TempDir | Out-Null

try {
    $cloneRes = Invoke-Git @("clone", $PushRepoUrl, $TempDir)
    if ($cloneRes.Code -ne 0) {
        # Repo vazio recém-criado: inicializa localmente
        Push-Location $TempDir
        Invoke-Git @("init", "-b", "main") | Out-Null
        Invoke-Git @("remote", "add", "origin", $PushRepoUrl) | Out-Null
        Pop-Location
    }

    Push-Location $TempDir
    # Herda user.name / user.email do repo principal caso nao estejam no global
    $srcName = (git -C $SourceDir config user.name 2>$null)
    $srcEmail = (git -C $SourceDir config user.email 2>$null)
    if ($srcName) { Invoke-Git @("config", "user.name", $srcName.Trim()) | Out-Null }
    if ($srcEmail) { Invoke-Git @("config", "user.email", $srcEmail.Trim()) | Out-Null }

    # Garante branch main
    $branchRes = Invoke-Git @("rev-parse", "--abbrev-ref", "HEAD")
    $branch = $branchRes.Output.Trim()
    if ($branchRes.Code -ne 0 -or -not $branch -or $branch -eq "HEAD") {
        Invoke-Git @("checkout", "-B", "main") | Out-Null
    } elseif ($branch -ne "main") {
        Invoke-Git @("checkout", "-B", "main") | Out-Null
    }

    # Copia apenas arquivos públicos seguros (nunca state.json / wb_prefs.json / __pycache__)
    $PublicFiles = @(
        "anycubic_cloud_workbench.py",
        "gerar_versao_orca_cloud.py",
        "Instalar_Workbench_Kobra_X.bat",
        "instalar_anycubic_cloud_workbench.ps1",
        "README.md",
        "CHANGELOG.md"
    )
    foreach ($f in $PublicFiles) {
        $src = Join-Path $SourceDir $f
        if (Test-Path $src) {
            if ($f -eq "anycubic_cloud_workbench.py") {
                [System.IO.File]::WriteAllBytes((Join-Path $TempDir $f), $LfBytes)
            } else {
                Copy-Item -Force $src (Join-Path $TempDir $f)
            }
        }
    }

    # Copia workflow do GitHub Actions para publicacao automatica no Orca Cloud
    $SrcWorkflow = Join-Path $SourceDir ".github\workflows\publish-orcacloud.yml"
    if (Test-Path $SrcWorkflow) {
        $DstWfDir = Join-Path $TempDir ".github\workflows"
        New-Item -ItemType Directory -Path $DstWfDir -Force | Out-Null
        Copy-Item -Force $SrcWorkflow (Join-Path $DstWfDir "publish-orcacloud.yml")
    }

    # Copia imagens de documentação (screenshots sanitizados) se existirem
    $SrcDocsImg = Join-Path $SourceDir "docs\images"
    if (Test-Path $SrcDocsImg) {
        $DstDocsImg = Join-Path $TempDir "docs\images"
        New-Item -ItemType Directory -Path $DstDocsImg -Force | Out-Null
        Copy-Item -Force (Join-Path $SrcDocsImg "*.png") $DstDocsImg -ErrorAction SilentlyContinue
    }

    # Gera version.json sem BOM
    $ManifestObj = [ordered]@{
        version    = $Version
        sha256     = $Sha256
        updated_at = (Get-Date).ToUniversalTime().ToString("yyyy-MM-ddTHH:mm:ssZ")
        notes      = $Notes
    }
    $ManifestJson = $ManifestObj | ConvertTo-Json -Depth 4
    [System.IO.File]::WriteAllText((Join-Path $TempDir "version.json"), $ManifestJson + "`n", $Utf8NoBom)

    $AddArgs = @("add", "anycubic_cloud_workbench.py", "gerar_versao_orca_cloud.py", "Instalar_Workbench_Kobra_X.bat", "instalar_anycubic_cloud_workbench.ps1", "README.md", "CHANGELOG.md", "version.json")
    if (Test-Path (Join-Path $TempDir "docs\images")) {
        $AddArgs += "docs/images"
    }
    if (Test-Path (Join-Path $TempDir ".github\workflows\publish-orcacloud.yml")) {
        $AddArgs += ".github/workflows/publish-orcacloud.yml"
    }
    Invoke-Git $AddArgs | Out-Null
    $statusRes = Invoke-Git @("status", "--porcelain")
    if (-not $statusRes.Output.Trim()) {
        Write-Host "Nenhuma alteração nova para publicar no repositório público." -ForegroundColor Yellow
    } else {
        $msg = if ($Notes) { "release: Workbench v$Version - $Notes" } else { "release: Workbench v$Version" }
        $commitRes = Invoke-Git @("commit", "-m", $msg)
        if ($commitRes.Code -ne 0) {
            throw "Falha no git commit: $($commitRes.Output)"
        }
        $pushRes = Invoke-Git @("push", "-u", "origin", "main")
        if ($pushRes.Code -ne 0) {
            throw "Falha no git push para $PublicRepoUrl : $($pushRes.Output)"
        }
        Write-Host "Publicado com sucesso: v$Version em $PublicRepoUrl" -ForegroundColor Green
    }

    # 4. Cria automaticamente a GitHub Release v$Version (se ainda nao existir) para disparar o workflow OIDC do Orca Cloud
    if (-not $SkipOrcaCloudRelease -and $PublicRepoUrl -match 'github\.com/([^/]+/[^/.]+)') {
        $OwnerRepo = $Matches[1]
        $TagName = "v$Version"
        $GhToken = ""
        if ($originUrl -and $originUrl -match '^https://(?:[^:@]+:)?([^@]+)@github\.com/') {
            $GhToken = $Matches[1]
        }
        if (-not $GhToken) {
            try {
                $credIn = "protocol=https`nhost=github.com`n`n"
                $credOut = $credIn | git credential fill 2>$null
                foreach ($line in $credOut) {
                    if ($line -match '^password=(.+)$') { $GhToken = $Matches[1].Trim() }
                }
            } catch {}
        }
        if ($GhToken) {
            $Headers = @{
                "Authorization" = "Bearer $GhToken"
                "Accept"        = "application/vnd.github+json"
                "User-Agent"    = "AnycubicCloudWorkbench-Release"
            }
            $ReleaseExists = $false
            try {
                Invoke-RestMethod -Uri "https://api.github.com/repos/$OwnerRepo/releases/tags/$TagName" -Headers $Headers -Method Get -TimeoutSec 15 | Out-Null
                $ReleaseExists = $true
            } catch {
                $ReleaseExists = $false
            }
            if ($ReleaseExists) {
                Write-Host "GitHub Release $TagName já existe em $OwnerRepo (Orca Cloud já acionado para esta versão)." -ForegroundColor Yellow
            } else {
                # Extrai a secao da versao atual do CHANGELOG.md (ou usa -Notes)
                $ReleaseBody = $Notes
                $ChangelogPath = Join-Path $SourceDir "CHANGELOG.md"
                if (Test-Path $ChangelogPath) {
                    $clRaw = Get-Content -Raw -Encoding UTF8 $ChangelogPath
                    $verEsc = [regex]::Escape($Version)
                    if ($clRaw -match "(?ms)^##\s*\[$verEsc\][^\r\n]*\r?\n(.*?)(?=^##\s*\[|\z)") {
                        $ReleaseBody = $Matches[1].Trim()
                    }
                }
                if (-not $ReleaseBody) { $ReleaseBody = "Anycubic Cloud Workbench $TagName" }
                if ($ReleaseBody.Length -gt 3800) { $ReleaseBody = $ReleaseBody.Substring(0, 3800) }
                $RelPayload = @{
                    tag_name         = $TagName
                    target_commitish = "main"
                    name             = $TagName
                    body             = $ReleaseBody
                    draft            = $false
                    prerelease       = $false
                } | ConvertTo-Json -Depth 4
                $RelBytes = $Utf8NoBom.GetBytes($RelPayload)
                $relResp = Invoke-RestMethod -Uri "https://api.github.com/repos/$OwnerRepo/releases" -Headers $Headers -Method Post -Body $RelBytes -ContentType "application/json; charset=utf-8" -TimeoutSec 20
                Write-Host "GitHub Release $TagName criada com sucesso! Workflow 'Publish to OrcaCloud' acionado automaticamente ($($relResp.html_url))." -ForegroundColor Green
            }
        } else {
            Write-Host "Aviso: token GitHub não encontrado para criar a Release $TagName automaticamente." -ForegroundColor Yellow
        }
    }

    Pop-Location
}
finally {
    if (Test-Path $TempDir) {
        Remove-Item -Recurse -Force $TempDir -ErrorAction SilentlyContinue
    }
}
