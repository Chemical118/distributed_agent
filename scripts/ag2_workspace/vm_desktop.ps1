# One short-lived Windows task. Only the logged-in desktop user can run it.
$ErrorActionPreference='Stop'
$ProgressPreference='SilentlyContinue'
[Console]::OutputEncoding=[Text.UTF8Encoding]::new()
$payload = [Console]::In.ReadLine()
if ($payload -notmatch '^[a-zA-Z0-9+/=]+$') {throw 'malformed job'}
$base=Join-Path $env:LOCALAPPDATA ('ag2tabs-'+[guid]::NewGuid().ToString('N'))
[void](New-Item -Path $base -ItemType Directory)
$out=Join-Path $base 'answer'
$name=Split-Path $base -Leaf
try {
    $body=[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($payload))
    $body=('$dir='''+$base.Replace("'","''")+''';')+$body
    $cli=[Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($body))
    $action=New-ScheduledTaskAction -Execute 'powershell.exe' -Argument ('-NoProfile -NonInteractive -WindowStyle Hidden -EncodedCommand '+$cli)
    $principal=New-ScheduledTaskPrincipal -UserId ([Security.Principal.WindowsIdentity]::GetCurrent().Name) -LogonType Interactive -RunLevel Limited
    $set=New-ScheduledTaskSettingsSet -ExecutionTimeLimit (New-TimeSpan -Seconds 40)
    Register-ScheduledTask -TaskName $name -Action $action -Principal $principal -Settings $set |Out-Null
    Start-ScheduledTask -TaskName $name
    $end=(Get-Date).AddSeconds(24)
    while(-not (Test-Path -LiteralPath $out) -and (Get-Date) -lt $end){Start-Sleep -Milliseconds 130}
    if(!(Test-Path -LiteralPath $out)){throw 'no UI result'}
    [IO.File]::ReadAllText($out,[Text.Encoding]::UTF8)
} finally {
    $task=Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
    if($task){
        if(!(Test-Path -LiteralPath $out) -and $task.State -eq 'Running'){Stop-ScheduledTask -TaskName $name}
        Unregister-ScheduledTask -TaskName $name -Confirm:$false
    }
    Remove-Item -LiteralPath $base -Recurse -Force -ErrorAction SilentlyContinue
}
