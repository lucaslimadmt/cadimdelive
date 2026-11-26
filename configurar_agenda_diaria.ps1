param(
    [ValidatePattern('^(?:[01]\d|2[0-3]):[0-5]\d$')]
    [string]$Horario = '07:30',
    [switch]$Executar
)

$ErrorActionPreference = 'Stop'
$projeto = $PSScriptRoot
$python = Join-Path $projeto '.venv\Scripts\python.exe'
$pythonw = Join-Path $projeto '.venv\Scripts\pythonw.exe'
$lancador = Join-Path $projeto 'executar_agenda.py'
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    throw 'Crie o ambiente .venv antes de configurar a agenda.'
}

if ($Executar) {
    & $python $lancador
    exit $LASTEXITCODE
}

if (-not (Test-Path -LiteralPath $pythonw -PathType Leaf)) {
    throw 'O ambiente .venv precisa incluir pythonw.exe para executar a agenda sem janela.'
}

$saoPaulo = [TimeZoneInfo]::FindSystemTimeZoneById('E. South America Standard Time')
$dia = [TimeZoneInfo]::ConvertTimeFromUtc([datetime]::UtcNow, $saoPaulo).Date
$horaSP = $dia.Add([TimeSpan]::ParseExact($Horario, 'hh\:mm', [Globalization.CultureInfo]::InvariantCulture))
$horaLocal = [TimeZoneInfo]::ConvertTime($horaSP, $saoPaulo, [TimeZoneInfo]::Local)
$horasDesdeReferencia = ((Get-Date) - $horaLocal).TotalHours
$horaLocal = $horaLocal.AddHours([math]::Floor($horasDesdeReferencia) + 1)
$conta = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$acao = New-ScheduledTaskAction -Execute $pythonw -WorkingDirectory $projeto `
    -Argument ('"{0}"' -f $lancador)
$gatilho = New-ScheduledTaskTrigger -Once -At $horaLocal -RepetitionInterval (New-TimeSpan -Hours 1)
$principal = New-ScheduledTaskPrincipal -UserId $conta -LogonType Interactive -RunLevel Limited
$ajustes = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew `
    -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 15)
Register-ScheduledTask -TaskName 'Cadim de Live - Agenda diaria' -Action $acao -Trigger $gatilho `
    -Principal $principal -Settings $ajustes -Force | Out-Null
Write-Output "A fila de publicação será reposta a cada hora com o usuário conectado. Primeiro horário local: $horaLocal."
