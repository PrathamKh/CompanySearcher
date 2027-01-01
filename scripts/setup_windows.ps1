[CmdletBinding()]
param(
    [switch]$InstallOllama,
    [switch]$InstallJava,
    [switch]$InstallChromium,
    [switch]$Schedule,
    [string[]]$PullModels = @(),
    [switch]$Dev
)
$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent $PSScriptRoot
$Python = Join-Path $Root '.venv\Scripts\python.exe'
$Cli = Join-Path $Root '.venv\Scripts\companysearcher.exe'
function Invoke-Checked {
    param([string]$Exe, [string[]]$Parameters)
    & $Exe @Parameters
    if ($LASTEXITCODE -ne 0) { throw "$Exe failed ($LASTEXITCODE)" }
}
Push-Location $Root
try {
    if (-not (Test-Path $Python)) {
        if (Get-Command py -ErrorAction SilentlyContinue) {
            Invoke-Checked py @('-3.12','-m','venv','.venv')
        } else {
            Invoke-Checked python @('-m','venv','.venv')
        }
    }
    $Package = if ($Dev) {'.[dev]'} else {'.'}
    Invoke-Checked $Python @('-m','pip','install','-e',$Package)
    if ($InstallChromium -or (-not (Test-Path "${env:ProgramFiles(x86)}\Microsoft\Edge\Application\msedge.exe") -and
        -not (Test-Path "$env:ProgramFiles\Google\Chrome\Application\chrome.exe"))) {
        Invoke-Checked $Python @('-m','playwright','install','chromium')
    }
    if (Get-Command nvidia-smi -ErrorAction SilentlyContinue) {
        $Info = (nvidia-smi | Out-String)
        if ($Info -match 'CUDA Version:\s*(\d+\.\d+)') {
            $Cuda = [version]$Matches[1]
            Write-Host "Driver CUDA capability: $Cuda"
            if ($Cuda -lt [version]'12.8') { Write-Warning 'Update the NVIDIA driver for RTX 5080 support.' }
        }
        Invoke-Checked nvidia-smi @('--query-gpu=name,driver_version,memory.total','--format=csv')
    } else { Write-Warning 'NVIDIA driver not detected. CPU runtimes can still work.' }
    if ($InstallJava) { Invoke-Checked winget @('install','--id','EclipseAdoptium.Temurin.21.JRE','-e') }
    if ($InstallOllama -and -not (Get-Command ollama -ErrorAction SilentlyContinue)) {
        Invoke-Checked winget @('install','--id','Ollama.Ollama','-e')
    }
    if ($PullModels.Count) {
        $Ollama = Get-Command ollama -ErrorAction SilentlyContinue
        if (-not $Ollama) { throw 'Start Ollama, reopen PowerShell and retry -PullModels.' }
        foreach ($Model in $PullModels) {
            if ($Model -notmatch '^[A-Za-z0-9][A-Za-z0-9._:/-]*$' -or $Model -match 'cloud') {
                throw 'Provide a local model tag.'
            }
            Invoke-Checked $Ollama.Source @('pull',$Model)
        }
    }
    Invoke-Checked $Cli @('init')
    Invoke-Checked $Cli @('doctor')
    if ($Schedule) {
        $Settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries `
            -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew
        $User = [Security.Principal.WindowsIdentity]::GetCurrent().Name
        $Logon = New-ScheduledTaskTrigger -AtLogOn -User $User
        $Server = New-ScheduledTaskAction -Execute $Cli -Argument 'serve' -WorkingDirectory $Root
        Register-ScheduledTask -TaskName 'CompanySearcher dashboard' -Action $Server -Trigger $Logon `
            -Settings $Settings -User $User -RunLevel Limited -Force | Out-Null
        $Missed = New-ScheduledTaskAction -Execute $Cli -Argument 'scan --due' -WorkingDirectory $Root
        $Daily = New-ScheduledTaskTrigger -Daily -At '08:15'
        Register-ScheduledTask -TaskName 'CompanySearcher catch-up' -Action $Missed -Trigger $Daily `
            -Settings $Settings -User $User -RunLevel Limited -Force | Out-Null
        Write-Host 'Registered login dashboard and daily catch-up for the current user.'
    }
    Write-Host "Start with: & '$Cli' serve"
} finally { Pop-Location }
