# Windows build and benchmark for bloodgate (PLAN.md section 9.6). PowerShell 7.
#
#   winget install LLVM.LLVM GoLang.Go
#   # Install "Desktop development with C++" from the Visual Studio Build Tools installer.
#   # Unpack the Blood v0.0.22 windows-x86_64 zip and add its bin folder to PATH.
#   pwsh -File bench\windows\run.ps1
#
# Blood calls Windows support experimental. bench/run.py needs ps, lsof, and footprint, which
# Windows lacks, so this script drives the mock and the load generator itself: direct against
# bloodgate, 3 rounds, non-streaming at 64 clients and 200 streams. WSAPoll checks every socket on
# each wait, so expect more CPU per stream than on macOS or Linux.
#
# Not run yet: this file was written on macOS.
$ErrorActionPreference = 'Stop'
Set-Location (Join-Path $PSScriptRoot '..\..')

blood --version
blood check
blood build bloodgate.main --release --lto full --opt s -o bloodgate.exe
"bloodgate.exe: {0} bytes" -f (Get-Item bloodgate.exe).Length

Push-Location bench
go build -o bin\mock.exe .\mock
go build -o bin\load.exe .\load
Pop-Location

$mockPort = 47101
$gatePort = 47102
$work = Join-Path ([IO.Path]::GetTempPath()) ("bloodgate-win-" + [Guid]::NewGuid())
New-Item -ItemType Directory $work | Out-Null
$cfg = Join-Path $work 'config.yaml'
@"
model_list:
  - model_name: mock
    litellm_params: { model: openai/mock, api_base: "http://127.0.0.1:$mockPort/v1", api_key: mock-key }
general_settings: { master_key: os.environ/BG_MASTER }
"@ | Set-Content -NoNewline $cfg

$env:BG_MASTER = 'sk-win-' + [Guid]::NewGuid().ToString('N')
$env:BLOODGATE_LISTEN = "127.0.0.1:$gatePort"

$mock = Start-Process -FilePath bench\bin\mock.exe -ArgumentList '-addr', "127.0.0.1:$mockPort" -PassThru -NoNewWindow `
  -RedirectStandardOutput (Join-Path $work 'mock.out') -RedirectStandardError (Join-Path $work 'mock.err')
$gate = Start-Process -FilePath .\bloodgate.exe -PassThru -NoNewWindow -RedirectStandardInput $cfg `
  -RedirectStandardOutput (Join-Path $work 'spend.log') -RedirectStandardError (Join-Path $work 'gate.err')
try {
  $ready = $false
  foreach ($i in 1..100) {
    try { if ((Invoke-WebRequest -UseBasicParsing "http://127.0.0.1:$gatePort/health/readiness").StatusCode -eq 200) { $ready = $true; break } } catch { }
    Start-Sleep -Milliseconds 50
  }
  if (-not $ready) { Get-Content (Join-Path $work 'gate.err'); throw 'bloodgate did not become ready' }
  Get-Content (Join-Path $work 'gate.err')

  $rows = @()
  foreach ($round in 1..3) {
    foreach ($t in @(@{ name = 'direct'; url = "http://127.0.0.1:$mockPort/v1/chat/completions" },
                     @{ name = 'bloodgate'; url = "http://127.0.0.1:$gatePort/v1/chat/completions" })) {
      $json = bench\bin\load.exe -url $t.url -key $env:BG_MASTER -c 64 -d 5s -stream=false -json | ConvertFrom-Json
      $stream = bench\bin\load.exe -url $t.url -key $env:BG_MASTER -c 200 -d 8s -json | ConvertFrom-Json
      $rows += [pscustomobject]@{
        round = $round; target = $t.name
        json64_rps = [math]::Round($json.rps); json64_failed = $json.failed
        stream200_p50_us = [math]::Round($stream.p50_us); stream200_p99_us = [math]::Round($stream.p99_us); stream200_failed = $stream.failed
      }
    }
  }
  $rows | Format-Table -AutoSize
  $gate.Refresh()
  "bloodgate CPU seconds: {0:N2}, working set: {1:N1} MB" -f $gate.TotalProcessorTime.TotalSeconds, ($gate.WorkingSet64 / 1MB)
}
finally {
  if (-not $gate.HasExited) { Stop-Process -Id $gate.Id }
  if (-not $mock.HasExited) { Stop-Process -Id $mock.Id }
  Remove-Item -Recurse -Force $work
}
