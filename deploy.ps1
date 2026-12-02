[CmdletBinding()]
param(
    [Parameter(Mandatory)]
    [ValidatePattern('^[0-9]+$')]
    [string] $AppId,

    [Parameter(Mandatory)]
    [string] $PrivateKey,

    [Parameter(Mandatory)]
    [ValidatePattern('^[A-Za-z0-9-]+/[A-Za-z0-9_.-]+$')]
    [string] $Repository,

    [Parameter(Mandatory)]
    [ValidatePattern('^[A-Za-z0-9-]+$')]
    [string[]] $AllowedUser,

    [ValidatePattern('^@[A-Za-z0-9_-]+$')]
    [string] $Mention = '@agentbot',

    [string] $OpenSsl,

    [switch] $Check
)

$ErrorActionPreference = 'Stop'

if ($Repository.EndsWith('/.') -or $Repository.EndsWith('/..')) {
    throw 'Provide a GitHub repository as OWNER/REPO.'
}

$source = Join-Path $PSScriptRoot 'agentbot.py'
$installDir = Join-Path $env:LOCALAPPDATA 'GitAgentbot'
$appPath = Join-Path $installDir 'agentbot.py'
$configPath = Join-Path $installDir 'config.toml'
$keyPath = Join-Path $installDir 'github-app.pem'
$statePath = Join-Path $installDir 'jobs.db'
$logPath = Join-Path $installDir 'agentbot.log'
$taskName = 'GitAgentbot'
$owner = [Security.Principal.WindowsIdentity]::GetCurrent()

if (-not $OpenSsl) {
    $opensslCommand = Get-Command openssl.exe -ErrorAction SilentlyContinue
    if ($opensslCommand) {
        $OpenSsl = $opensslCommand.Source
    } else {
        $gitCommand = Get-Command git.exe -ErrorAction SilentlyContinue
        if ($gitCommand) {
            $gitBin = Split-Path -Parent $gitCommand.Source
            $OpenSsl = Join-Path (Split-Path -Parent $gitBin) 'usr\bin\openssl.exe'
        }
    }
}
if (-not $OpenSsl -or -not (Test-Path -LiteralPath $OpenSsl -PathType Leaf)) {
    throw 'Pass -OpenSsl with the path to openssl.exe.'
}
$OpenSsl = (Resolve-Path -LiteralPath $OpenSsl).ProviderPath
$privateKeySource = (Resolve-Path -LiteralPath $PrivateKey).ProviderPath

$pythonLauncher = Get-Command py.exe -ErrorAction SilentlyContinue
$probe = 'import sys; sys.exit(1) if sys.version_info < (3, 11) else print(sys.executable)'
if ($pythonLauncher) {
    $python = & $pythonLauncher.Source -3 -c $probe
} else {
    $pythonCommand = Get-Command python.exe
    $python = & $pythonCommand.Source -c $probe
}
if ($LASTEXITCODE -ne 0 -or -not $python) {
    throw 'Python 3.11 or newer is required.'
}

function Write-AgentbotConfig([string] $Path, [string] $KeyFile) {
    $config = @"
[github]
app_id = "$AppId"
private_key = $(ConvertTo-Json -InputObject $KeyFile -Compress)
openssl = $(ConvertTo-Json -InputObject $OpenSsl -Compress)

[worker]
mention = "$Mention"
poll_seconds = 60

[repositories.$(ConvertTo-Json -InputObject $Repository -Compress)]
allow_users = $(ConvertTo-Json -InputObject $AllowedUser -Compress)
"@
    [IO.File]::WriteAllText($Path, $config)
}

function Test-AgentbotConfig([string] $Path) {
    & $python $source --config $Path --check
    if ($LASTEXITCODE -ne 0) {
        throw "Agentbot could not authenticate or read $Repository."
    }
}

if ($Check) {
    $tempConfig = [IO.Path]::GetTempFileName()
    try {
        Write-AgentbotConfig $tempConfig $privateKeySource
        Test-AgentbotConfig $tempConfig
    } finally {
        Remove-Item -LiteralPath $tempConfig
    }
    return
}

if (Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue) {
    throw "Task $taskName already exists. To change repository settings, edit $configPath."
}

$pythonw = Join-Path (Split-Path -Parent $python) 'pythonw.exe'
if (-not (Test-Path -LiteralPath $pythonw -PathType Leaf)) {
    throw 'pythonw.exe is required to run Agentbot as a hidden scheduled task.'
}

New-Item -Path $installDir -ItemType Directory -Force | Out-Null
$acl = Get-Acl -LiteralPath $installDir
$acl.SetAccessRuleProtection($true, $false)
$systemSid = [Security.Principal.SecurityIdentifier]::new('S-1-5-18')
foreach ($sid in @($owner.User, $systemSid)) {
    $rule = [Security.AccessControl.FileSystemAccessRule]::new(
        $sid, 'FullControl', 'ContainerInherit, ObjectInherit', 'None', 'Allow'
    )
    $acl.SetAccessRule($rule)
}
Set-Acl -LiteralPath $installDir -AclObject $acl

$tempConfig = Join-Path $installDir 'config.check.toml'
try {
    Write-AgentbotConfig $tempConfig $privateKeySource
    Test-AgentbotConfig $tempConfig
} finally {
    if (Test-Path -LiteralPath $tempConfig) {
        Remove-Item -LiteralPath $tempConfig
    }
}

Copy-Item -LiteralPath $source -Destination $appPath -Force
if ($privateKeySource -ne $keyPath) {
    Copy-Item -LiteralPath $privateKeySource -Destination $keyPath -Force
}
Write-AgentbotConfig $configPath $keyPath

$arguments = '"{0}" --config "{1}" --state "{2}" --log "{3}"' -f $appPath, $configPath, $statePath, $logPath
$action = New-ScheduledTaskAction -Execute $pythonw -Argument $arguments -WorkingDirectory $installDir
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $owner.Name
$principal = New-ScheduledTaskPrincipal -UserId $owner.Name -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew `
    -StartWhenAvailable -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Principal $principal -Settings $settings | Out-Null
Start-ScheduledTask -TaskName $taskName

Write-Output "Started $taskName. Log: $logPath"
