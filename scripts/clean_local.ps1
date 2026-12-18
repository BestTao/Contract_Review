param(
    [switch]$DryRun,
    [switch]$IncludeEnv
)

$ErrorActionPreference = "Stop"
$root = [System.IO.Path]::GetFullPath((Split-Path -Parent $PSScriptRoot))
$prefix = $root.TrimEnd('\') + '\'
$targets = @(
    ".venv", ".tmp", ".pip-cache", ".pytest_cache", ".smoke", "runtime",
    "build", "dist", ".coverage", "htmlcov", ".ruff_cache", ".mypy_cache"
)
$removedBytes = 0
$removedItems = 0

function Remove-SafeTarget {
    param([string]$Path)
    $full = [System.IO.Path]::GetFullPath($Path)
    if (-not ($full + "\").StartsWith($prefix, [System.StringComparison]::OrdinalIgnoreCase)) {
        throw "Refusing to remove path outside project: $full"
    }
    if (-not (Test-Path -LiteralPath $full)) {
        return
    }
    $bytes = (Get-ChildItem -LiteralPath $full -Recurse -Force -File -ErrorAction SilentlyContinue |
        Measure-Object Length -Sum).Sum
    if ($DryRun) {
        Write-Host "Would remove: $full"
    } else {
        Remove-Item -LiteralPath $full -Recurse -Force
    }
    $script:removedBytes += [long]($bytes | ForEach-Object { if ($_ -eq $null) { 0 } else { $_ } })
    $script:removedItems++
}

foreach ($name in $targets) {
    Remove-SafeTarget (Join-Path $root $name)
}

if ($IncludeEnv) {
    Remove-SafeTarget (Join-Path $root ".env")
}

$extra = @()
foreach ($scanName in @("src", "tests", "examples", "scripts")) {
    $scanRoot = Join-Path $root $scanName
    if (Test-Path -LiteralPath $scanRoot) {
        $extra += Get-ChildItem -LiteralPath $scanRoot -Recurse -Directory -Force -ErrorAction SilentlyContinue |
            Where-Object { $_.Name -eq "__pycache__" -or $_.Name -like "*.egg-info" }
    }
}
foreach ($item in $extra) {
    Remove-SafeTarget $item.FullName
}

if ($DryRun) {
    Write-Host ("Dry run only; would remove {0} targets (~{1:N1} MB)." -f $removedItems, ($removedBytes / 1MB))
} else {
    Write-Host ("Removed {0} targets (~{1:N1} MB)." -f $removedItems, ($removedBytes / 1MB))
}
if (-not $IncludeEnv) {
    Write-Host "Kept .env (if present). Use -IncludeEnv to remove saved API settings before sharing."
}
