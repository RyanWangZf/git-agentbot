[CmdletBinding()]
param(
    [Parameter(Mandatory)]
    [ValidatePattern('^[A-Za-z0-9-]+/[A-Za-z0-9_.-]+$')]
    [string] $Repository,

    [Parameter(Mandatory)]
    [ValidatePattern('^[A-Za-z0-9-]+$')]
    [string[]] $AllowedUser,

    [ValidatePattern('^@[A-Za-z0-9_-]+$')]
    [string] $Mention = '@agentbot',

    [string] $TokenFile,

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
$tokenPath = Join-Path $installDir 'github-token'
$statePath = Join-Path $installDir 'jobs.db'
$logPath = Join-Path $installDir 'agentbot.log'
$taskName = 'GitAgentbot'
$owner = [Security.Principal.WindowsIdentity]::GetCurrent()

$gh = $null
if (-not $TokenFile) {
    $ghCommand = Get-Command gh.exe -CommandType Application -ErrorAction SilentlyContinue
    if (-not $ghCommand) {
        throw 'Install GitHub CLI and run gh auth login as this Windows user, or pass -TokenFile.'
    }
    $gh = $ghCommand.Source
}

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

function Write-AgentbotConfig([string] $Path, [string] $CredentialFile) {
    $authSetting = if ($CredentialFile) {
        'token_file = ' + (ConvertTo-Json -InputObject $CredentialFile -Compress)
    } else {
        'gh_path = ' + (ConvertTo-Json -InputObject $gh -Compress)
    }
    $config = @"
[github]
$authSetting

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

if (-not $Check -and (Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue)) {
    throw "Task $taskName already exists. To change repository settings, edit $configPath."
}

$pythonw = Join-Path (Split-Path -Parent $python) 'pythonw.exe'
if (-not $Check -and -not (Test-Path -LiteralPath $pythonw -PathType Leaf)) {
    throw 'pythonw.exe is required to run Agentbot as a hidden scheduled task.'
}

$directory = New-Item -Path $installDir -ItemType Directory -Force
$acl = [Security.AccessControl.DirectorySecurity]::new()
$acl.SetAccessRuleProtection($true, $false)
$systemSid = [Security.Principal.SecurityIdentifier]::new('S-1-5-18')
foreach ($sid in @($owner.User, $systemSid)) {
    $rule = [Security.AccessControl.FileSystemAccessRule]::new(
        $sid, 'FullControl', 'ContainerInherit, ObjectInherit', 'None', 'Allow'
    )
    $acl.SetAccessRule($rule)
}
if ($PSVersionTable.PSEdition -eq 'Desktop') {
    $directory.SetAccessControl($acl)
} else {
    [IO.FileSystemAclExtensions]::SetAccessControl($directory, $acl)
}

$stagingId = [Guid]::NewGuid().ToString('N')
$tempConfig = Join-Path $installDir "config-$stagingId.toml"
$tempToken = Join-Path $installDir "github-$stagingId-token"
try {
    $checkToken = $null
    if ($TokenFile) {
        $resolvedToken = (Resolve-Path -LiteralPath $TokenFile).ProviderPath
        Copy-Item -LiteralPath $resolvedToken -Destination $tempToken
        $checkToken = $tempToken
    }
    Write-AgentbotConfig $tempConfig $checkToken
    Test-AgentbotConfig $tempConfig
    if ($Check) {
        return
    }
    Copy-Item -LiteralPath $source -Destination $appPath -Force
    $installedToken = $null
    if ($TokenFile) {
        Copy-Item -LiteralPath $tempToken -Destination $tokenPath -Force
        $installedToken = 'github-token'
    }
    Write-AgentbotConfig $configPath $installedToken
} finally {
    foreach ($path in @($tempConfig, $tempToken)) {
        if (Test-Path -LiteralPath $path) {
            Remove-Item -LiteralPath $path
        }
    }
}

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
