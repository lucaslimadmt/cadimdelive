[CmdletBinding()]
param(
    [ValidateRange(0.01, 30)]
    [decimal]$LimiteUsd = 25
)

$ErrorActionPreference = 'Stop'
$resumoJson = modal billing summary --json
if ($LASTEXITCODE -ne 0) {
    throw 'O Modal não retornou o resumo de cobrança. Confira o perfil ativo com modal profile current.'
}

$resumo = $resumoJson | ConvertFrom-Json
$cultura = [System.Globalization.CultureInfo]::InvariantCulture
$estilo = [System.Globalization.NumberStyles]::Float
[decimal]$consumo = 0
[decimal]$cobranca = 0
if (-not [decimal]::TryParse([string]$resumo.metered_cost, $estilo, $cultura, [ref]$consumo) -or
    -not [decimal]::TryParse([string]$resumo.billed_cost, $estilo, $cultura, [ref]$cobranca) -or
    $consumo -lt 0) {
    throw 'O Modal retornou valores de cobrança inesperados. Confira Usage & Billing.'
}

$saldo = [Math]::Max([decimal]0, $LimiteUsd - $consumo)
[pscustomobject]@{
    UsoWorkspaceUsd = $consumo
    LimiteInformadoUsd = $LimiteUsd
    SaldoAteLimiteUsd = $saldo
    PercentualDoLimite = [Math]::Round(100 * $consumo / $LimiteUsd, 1)
    CobrancaLiquidaUsd = $cobranca
    ConsultadoEm = [DateTimeOffset]::Now
}
