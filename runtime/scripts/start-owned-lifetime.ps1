param([Parameter(Mandatory)][string]$Manifest)
$ErrorActionPreference = 'Stop'
$taskManifestPath = (Resolve-Path -LiteralPath $Manifest).Path
$taskManifest = Get-Content -LiteralPath $taskManifestPath -Raw | ConvertFrom-Json
$taskName = 'Microstructure-Owned-' + [Guid]::NewGuid().ToString('N')
$taskRunner = Join-Path $PSScriptRoot 'owned-lifetime.py'
$taskReconciler = Join-Path $PSScriptRoot 'owned_lifetime_state.py'
foreach ($taskPath in @($taskManifestPath, $taskRunner, $taskReconciler, $taskManifest.observer_python)) {
  if ($taskPath.Contains('"')) { throw 'invalid quoted path' }
}
$taskRecord = (& $taskManifest.observer_python -B $taskReconciler prepare $taskManifestPath --task-name $taskName) | ConvertFrom-Json
if ($LASTEXITCODE -ne 0) { throw 'could not persist dispatch identity' }
& $taskRecord.manifest.reconciler_python -B -c 'import psutil, msvcrt'
if ($LASTEXITCODE -ne 0) { throw 'reconciler runtime lacks required existing dependencies' }
$taskAction = New-ScheduledTaskAction -Execute $taskManifest.observer_python -Argument $taskRecord.owner_arguments -WorkingDirectory (Split-Path (Split-Path $PSScriptRoot))
# PT0S is unlimited. The owning task must outlive capture, settlement and finalization.
$taskSettings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew
$taskPrincipal = New-ScheduledTaskPrincipal -UserId ([Security.Principal.WindowsIdentity]::GetCurrent().Name) -LogonType Interactive -RunLevel Limited
# Independent bounded invocations, registered BEFORE the owner can start. The
# persisted dispatch remains reconcilable even if this dispatcher disappears.
$taskReconcileAction = New-ScheduledTaskAction -Execute $taskRecord.manifest.reconciler_python -Argument ('-B "' + $taskReconciler + '" reconcile "' + $taskRecord.dispatch_path + '"') -WorkingDirectory $PSScriptRoot
$taskTrigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 1)
$taskReconcileSettings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit (New-TimeSpan -Seconds 50) -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName $taskRecord.reconciler_identity -Action $taskReconcileAction -Trigger $taskTrigger -Settings $taskReconcileSettings -Principal $taskPrincipal | Out-Null
Register-ScheduledTask -TaskName $taskName -Action $taskAction -Settings $taskSettings -Principal $taskPrincipal | Out-Null
$taskRegistered = Get-ScheduledTask -TaskName $taskName
if ($taskRegistered.Settings.ExecutionTimeLimit -ne 'PT0S') { throw 'owner execution limit is not unlimited' }
$taskService = New-Object -ComObject 'Schedule.Service'
$taskService.Connect()
$taskInstance = $taskService.GetFolder('\').GetTask($taskName).Run($null)
@{instance_guid=$taskInstance.InstanceGuid;engine_pid=$taskInstance.EnginePID;at=[DateTime]::UtcNow.ToString('o')} | ConvertTo-Json -Compress | & $taskManifest.observer_python -B $taskReconciler record-start $taskRecord.dispatch_path
if ($LASTEXITCODE -ne 0) { throw 'could not persist Scheduler start receipt; dispatch identity remains reconcilable' }
$taskRecord | ConvertTo-Json -Depth 10
