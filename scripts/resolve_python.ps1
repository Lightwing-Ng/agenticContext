# agenticContext Python resolver.
# Code version: v1.2.3-codex.0

param(
    [ValidateSet("version", "runtime", "test", "quality")]
    [string]$Mode = "version"
)

$ErrorActionPreference = "Stop"
$TestMode = $Mode -in @("test", "quality")
$PythonRequirement = if ($TestMode) { "Python 3.14" } else { "Python 3.14 or newer" }
$LauncherArgument = if ($TestMode) { "-3.14" } else { "-3" }
$env:AGENTIC_CONTEXT_RESOLVED_PYTHON = $null
$env:AGENTIC_CONTEXT_RESOLVED_PYTHON_ARGS = $null

function Test-SupportedPython([string]$Executable, [string[]]$Arguments = @()) {
    try {
        $version = & $Executable @Arguments -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')" 2>$null
        if ($LASTEXITCODE -ne 0 -or [version]$version -lt [version]'3.14' -or
            ($TestMode -and [version]$version -ne [version]'3.14')) {
            return $false
        }
        if ($Mode -eq "version") {
            return $true
        }
        $checker = Join-Path $PSScriptRoot "check_python_requirements.py"
        $requirements = Join-Path (Split-Path -Parent $PSScriptRoot) "requirements.txt"
        $previousErrorActionPreference = $ErrorActionPreference
        try {
            # Windows PowerShell can promote redirected native stderr to a
            # terminating NativeCommandError when the caller uses Stop.
            $ErrorActionPreference = "Continue"
            $requirementOutput = & $Executable @Arguments $checker $Mode $requirements 2>&1
            $requirementExitCode = $LASTEXITCODE
        } finally {
            $ErrorActionPreference = $previousErrorActionPreference
        }
        if ($requirementExitCode -ne 0) {
            Write-Warning (
                "Skipping Python with incompatible $Mode dependencies: " +
                "$Executable ($($requirementOutput -join '; '))"
            )
            return $false
        }
        return $true
    } catch {
        return $false
    }
}

$ExplicitPython = if ($env:AGENTIC_CONTEXT_PYTHON) {
    $env:AGENTIC_CONTEXT_PYTHON
} else {
    $env:CACHELIKES_PYTHON
}

if ($ExplicitPython) {
    if (Test-SupportedPython $ExplicitPython) {
        $env:AGENTIC_CONTEXT_RESOLVED_PYTHON = $ExplicitPython
        return
    }
    throw "AGENTIC_CONTEXT_PYTHON must point to $PythonRequirement with compatible $Mode dependencies."
}

$python = Get-Command py -ErrorAction SilentlyContinue
if ($python -and (Test-SupportedPython $python.Source @($LauncherArgument))) {
    $env:AGENTIC_CONTEXT_RESOLVED_PYTHON = $python.Source
    $env:AGENTIC_CONTEXT_RESOLVED_PYTHON_ARGS = $LauncherArgument
    return
}

$python = Get-Command python -ErrorAction SilentlyContinue
if ($python -and (Test-SupportedPython $python.Source)) {
    $env:AGENTIC_CONTEXT_RESOLVED_PYTHON = $python.Source
    return
}

throw "Install $PythonRequirement, or set AGENTIC_CONTEXT_PYTHON to a supported interpreter."
