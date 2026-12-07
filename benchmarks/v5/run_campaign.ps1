# Campanha benchmarks/v5 (Task 14). Roda destacada; status em benchmarks/v5/campaign-status.txt
# Uso: pwsh -File benchmarks/v5/run_campaign.ps1 [--resume]
# Uma instancia por vez: o arquivo campaign.lock guarda o PID; uma segunda instancia recusa.
$ErrorActionPreference = "Continue"
Set-Location D:\UFSC\TCC1\polyglot-import-csv
$py = ".venv\Scripts\python.exe"
$out = "benchmarks\v5"
$status = "$out\campaign-status.txt"
$lock = "$out\campaign.lock"
function Log($m) { "$(Get-Date -Format s) $m" | Out-File -Append -Encoding utf8 $status }

if (Test-Path $lock) {
  $other = Get-Content $lock -ErrorAction SilentlyContinue
  if ($other -and (Get-Process -Id ([int]$other) -ErrorAction SilentlyContinue)) {
    Write-Host "Another campaign is running (pid $other). Not starting a second one."
    exit 3
  }
}
"$PID" | Out-File -Encoding ascii $lock

$P = @("--sizes","1024,16384,32768,65536","--modes","multi,combined","--repetitions","2","--chunk-sizes","auto","--batch-sizes","2048","--seed","42")
$F = @("--sizes","16384,32768,65536")
$resume = @()
if ($args -contains "--resume") { $resume = @("--resume") }

function Run($name, $extra) {
  if (Test-Path "$out\$name.done") { Log "$name already done, skipping"; return $true }
  # resume when the campaign folder already has a checkpoint
  $r = $resume
  if ((Test-Path "$out\$name\benchmark_checkpoint.json") -and -not $r) { $r = @("--resume") }
  Log "$name start $($r -join ' ')"
  $logfile = "$out\$name.log"
  $proc = Start-Process -FilePath $py -ArgumentList (@("scripts/run_benchmarks.py") + $P + $extra + @("--out","$out\$name") + $r) `
          -NoNewWindow -PassThru -Wait -RedirectStandardOutput $logfile -RedirectStandardError "$out\$name.err.log"
  $code = $proc.ExitCode
  Log "$name exit=$code"
  if ($code -eq 0) { New-Item -ItemType File "$out\$name.done" -Force | Out-Null; return $true }
  return $false
}

try {
  Log "campaign start (commit $(git rev-parse --short HEAD))"
  if (-not (Run "timings" @("--scenarios","initial,repeated","--rollback","on,off","--no-trace-memory"))) { Log "ABORTED at timings"; exit 1 }
  $tj = Get-ChildItem "$out\timings\benchmark_run_*.json" | Sort-Object LastWriteTime | Select-Object -Last 1
  if (-not $tj) { Log "ABORTED: no timings JSON for --auto-chunks-from"; exit 1 }
  if (-not (Run "memory" @("--scenarios","initial,repeated","--rollback","on,off","--auto-chunks-from",$tj.FullName))) { Log "ABORTED at memory"; exit 1 }
  if (-not (Run "rollback-middle" (@($F) + @("--scenarios","repeated","--rollback","on","--failure","middle")))) { Log "ABORTED at rollback-middle"; exit 1 }
  if (-not (Run "rollback-end" (@($F) + @("--scenarios","repeated","--rollback","on","--failure","end")))) { Log "ABORTED at rollback-end"; exit 1 }
  Log "CAMPAIGN DONE"
} finally {
  Remove-Item $lock -ErrorAction SilentlyContinue
}
