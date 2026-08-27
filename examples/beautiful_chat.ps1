#requires -Version 5.1
<#
.SYNOPSIS
Runs the core technocore-chat protocol against a disposable local server.

.DESCRIPTION
This is the Windows counterpart to beautiful_chat.sh. It binds uvicorn to an
ephemeral loopback port, gives it a temporary CHAT_ROOT, exercises the manual,
messages, cursors, notes, signatures, room ownership, unlisted p- rooms, and
rate budget, then removes all demo state. Every demo API request is checked at
runtime and refused unless it targets the selected 127.0.0.1 port.

The Ed25519 seed below is public and deterministic. It is only a demo key.

.PARAMETER Uv
Path to the uv executable. Defaults to uv from PATH.

.EXAMPLE
powershell -NoProfile -ExecutionPolicy Bypass -File examples\beautiful_chat.ps1
#>

[CmdletBinding()]
param(
    [string] $Uv = 'uv'
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$script:OriginalLocation = Get-Location
$script:RepoRoot = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..'))
$script:TempRoot = $null
$script:ChatRoot = $null
$script:Port = 0
$script:Base = $null
$script:Http = $null
$script:Server = $null
$script:ServerOutTask = $null
$script:ServerErrTask = $null
$script:UvPath = $Uv
$script:Body = ''
$script:Code = 0

function New-HiddenProcessInfo {
    param(
        [Parameter(Mandatory = $true)][string] $FileName,
        [Parameter(Mandatory = $true)][string] $Arguments,
        [Parameter(Mandatory = $true)][string] $WorkingDirectory
    )

    $Info = New-Object System.Diagnostics.ProcessStartInfo
    $Info.FileName = $FileName
    $Info.Arguments = $Arguments
    $Info.WorkingDirectory = $WorkingDirectory
    $Info.UseShellExecute = $false
    $Info.CreateNoWindow = $true
    $Info.WindowStyle = [System.Diagnostics.ProcessWindowStyle]::Hidden
    $Info.RedirectStandardOutput = $true
    $Info.RedirectStandardError = $true
    return $Info
}

function Start-HiddenProcess {
    param(
        [Parameter(Mandatory = $true)][string] $FileName,
        [Parameter(Mandatory = $true)][string] $Arguments,
        [Parameter(Mandatory = $true)][string] $WorkingDirectory
    )

    $Info = New-HiddenProcessInfo -FileName $FileName -Arguments $Arguments `
        -WorkingDirectory $WorkingDirectory
    $Process = New-Object System.Diagnostics.Process
    $Process.StartInfo = $Info
    if (-not $Process.Start()) {
        throw "could not start $FileName"
    }
    return $Process
}

function Receive-TaskText {
    param($Task)

    if ($null -eq $Task) {
        return ''
    }
    try {
        return [string]$Task.GetAwaiter().GetResult()
    }
    catch {
        return "<could not read redirected process output: $($_.Exception.Message)>"
    }
}

function Stop-ServerTree {
    if ($null -eq $script:Server) {
        return
    }

    $script:Server.Refresh()
    if ($script:Server.HasExited) {
        return
    }

    $Failure = $null
    $Killer = $null
    try {
        # taskkill supplies /T tree semantics, but is itself launched with
        # CreateNoWindow. No cleanup path may flash a console window.
        $Taskkill = Join-Path ([Environment]::GetFolderPath('System')) 'taskkill.exe'
        $Killer = Start-HiddenProcess -FileName $Taskkill `
            -Arguments "/PID $($script:Server.Id) /T /F" `
            -WorkingDirectory $script:RepoRoot
        $KillerOut = $Killer.StandardOutput.ReadToEndAsync()
        $KillerErr = $Killer.StandardError.ReadToEndAsync()
        if (-not $Killer.WaitForExit(10000)) {
            $Failure = 'taskkill timed out after 10 seconds'
            try {
                $Killer.Kill()
                if (-not $Killer.WaitForExit(2000)) {
                    $Failure += '; taskkill itself did not exit after a direct kill'
                }
            }
            catch {
                $Failure += "; could not kill taskkill: $($_.Exception.Message)"
            }
        }
        else {
            $KillerStdout = Receive-TaskText $KillerOut
            $KillerStderr = Receive-TaskText $KillerErr
            if ($Killer.ExitCode -ne 0) {
                $Failure = "taskkill exited with code $($Killer.ExitCode); " +
                    "stdout: $($KillerStdout.Trim()); stderr: $($KillerStderr.Trim())"
            }
        }
    }
    catch {
        $Failure = "could not run taskkill: $($_.Exception.Message)"
    }
    finally {
        if ($null -ne $Killer) {
            $Killer.Dispose()
        }
    }

    if ($null -eq $Failure -and -not $script:Server.WaitForExit(5000)) {
        $Failure = 'taskkill returned success, but the server did not exit within 5 seconds'
    }

    if ($null -ne $Failure) {
        # Killing the parent is only a best-effort last resort: it cannot prove
        # that uvicorn descendants are gone, so cleanup still fails and the
        # temporary data must be preserved for diagnosis.
        $DirectResult = 'the server parent had already exited'
        try {
            $script:Server.Refresh()
            if (-not $script:Server.HasExited) {
                $script:Server.Kill()
                if ($script:Server.WaitForExit(5000)) {
                    $DirectResult = 'the direct parent kill completed'
                }
                else {
                    $DirectResult = 'the direct parent kill also timed out'
                }
            }
        }
        catch {
            $DirectResult = "the direct parent kill failed: $($_.Exception.Message)"
        }
        throw "server tree cleanup failed: $Failure; $DirectResult"
    }
}

function Remove-DemoDirectory {
    param([string] $Path)

    if ([string]::IsNullOrEmpty($Path)) {
        return
    }

    # Resolve and validate before recursive deletion. Only the exact GUID-shaped
    # directory this script creates directly under the OS temp root is allowed.
    $TempBase = [IO.Path]::GetFullPath([IO.Path]::GetTempPath())
    if (-not $TempBase.EndsWith([string][IO.Path]::DirectorySeparatorChar)) {
        $TempBase += [IO.Path]::DirectorySeparatorChar
    }
    $ExpectedParent = $TempBase.TrimEnd([IO.Path]::DirectorySeparatorChar)
    $Target = [IO.Path]::GetFullPath($Path)
    $TargetParent = [IO.Path]::GetDirectoryName($Target)
    $Leaf = [IO.Path]::GetFileName($Target)
    $DirectTempChild = $TargetParent.Equals(
        $ExpectedParent,
        [StringComparison]::OrdinalIgnoreCase
    )
    if (-not $DirectTempChild -or $Leaf -notmatch '^technocore-beautiful-[0-9a-f]{32}$') {
        throw "refusing to recursively remove an unexpected path: $Target"
    }
    if (Test-Path -LiteralPath $Target) {
        Remove-Item -LiteralPath $Target -Recurse -Force
    }
}

function Get-FreeLoopbackPort {
    $Listener = New-Object System.Net.Sockets.TcpListener(
        [System.Net.IPAddress]::Loopback,
        0
    )
    try {
        $Listener.Start()
        return [int]$Listener.LocalEndpoint.Port
    }
    finally {
        $Listener.Stop()
    }
}

function Assert-LoopbackUri {
    param([Parameter(Mandatory = $true)][Uri] $Uri)

    $Allowed = $Uri.Scheme -eq 'http' -and
        $Uri.Host -eq '127.0.0.1' -and
        $Uri.Port -eq $script:Port -and
        [string]::IsNullOrEmpty($Uri.UserInfo)
    if (-not $Allowed) {
        throw "refusing a non-demo URL: $Uri"
    }
}

function Invoke-LocalGet {
    param([Parameter(Mandatory = $true)][string] $Path)

    if (-not $Path.StartsWith('/')) {
        throw "local request paths must begin with '/': $Path"
    }
    [Uri]$Uri = "$($script:Base)$Path"
    Assert-LoopbackUri -Uri $Uri
    $Response = $script:Http.GetAsync($Uri).GetAwaiter().GetResult()
    try {
        $script:Code = [int]$Response.StatusCode
        $script:Body = $Response.Content.ReadAsStringAsync().GetAwaiter().GetResult()
    }
    finally {
        $Response.Dispose()
    }
}

function Assert-BodyHas {
    param(
        [Parameter(Mandatory = $true)][string] $Needle,
        [Parameter(Mandatory = $true)][string] $Description
    )

    if ($script:Body.Contains($Needle)) {
        Write-Host "   ok - $Description"
        return
    }
    throw "FAIL - $Description; expected '$Needle'; HTTP $($script:Code); body:`n$($script:Body)"
}

function Assert-BodyLacks {
    param(
        [Parameter(Mandatory = $true)][string] $Needle,
        [Parameter(Mandatory = $true)][string] $Description
    )

    if (-not $script:Body.Contains($Needle)) {
        Write-Host "   ok - $Description"
        return
    }
    throw "FAIL - $Description; unexpectedly found '$Needle'; HTTP $($script:Code); body:`n$($script:Body)"
}

function Assert-Status {
    param(
        [Parameter(Mandatory = $true)][int] $Expected,
        [Parameter(Mandatory = $true)][string] $Description
    )

    if ($script:Code -eq $Expected) {
        Write-Host "   ok - $Description"
        return
    }
    throw "FAIL - $Description; HTTP $($script:Code), wanted $Expected; body:`n$($script:Body)"
}

function Encode-Segment {
    param([Parameter(Mandatory = $true)][string] $Value)
    return [Uri]::EscapeDataString($Value)
}

function Invoke-Signer {
    param([Parameter(Mandatory = $true)][string[]] $SignerArguments)

    $Captured = @(& $script:UvPath run --quiet scripts/sign.py @SignerArguments 2>&1)
    $Exit = $LASTEXITCODE
    $Lines = @($Captured | ForEach-Object { [string]$_ })
    if ($Exit -ne 0) {
        throw "signer failed with exit code ${Exit}: $($Lines -join [Environment]::NewLine)"
    }
    return $Lines
}

function Get-Signature {
    param([Parameter(Mandatory = $true)][string[]] $SignerOutput)

    if ($SignerOutput.Count -ne 2 -or $SignerOutput[1] -notmatch '^[A-Za-z0-9_-]{86}$') {
        throw "unexpected signer output: $($SignerOutput -join ', ')"
    }
    return $SignerOutput[1]
}

$Room = 'demo-intro'
$OwnedRoom = 'd-demo-intro'
$PrivateRoom = 'p-demointro3f9c2a'
$Seed = '0102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f20'

try {
    Set-Location -LiteralPath $script:RepoRoot

    $script:Port = Get-FreeLoopbackPort
    $script:Base = "http://127.0.0.1:$($script:Port)"
    $DemoLeaf = 'technocore-beautiful-' + [Guid]::NewGuid().ToString('N')
    $script:TempRoot = Join-Path ([IO.Path]::GetTempPath()) $DemoLeaf
    $script:ChatRoot = Join-Path $script:TempRoot 'chat-root'
    [void](New-Item -ItemType Directory -Path $script:ChatRoot)

    Add-Type -AssemblyName System.Net.Http
    $Handler = New-Object System.Net.Http.HttpClientHandler
    $Handler.UseProxy = $false
    $Handler.AllowAutoRedirect = $false
    $script:Http = New-Object System.Net.Http.HttpClient($Handler)
    $script:Http.Timeout = [TimeSpan]::FromSeconds(10)

    Write-Host "== booting the service on 127.0.0.1:$($script:Port) with disposable data"
    $ServerArgs = "run --frozen uvicorn --app-dir src app:app --host 127.0.0.1 " +
        "--port $($script:Port) --log-level warning"
    $ServerInfo = New-HiddenProcessInfo -FileName $script:UvPath `
        -Arguments $ServerArgs -WorkingDirectory $script:RepoRoot
    # Start from the inherited environment, but remove every server knob before
    # setting the small deterministic set this demo owns. This prevents a future
    # CHAT_* knob, or uvicorn's WEB_CONCURRENCY, from silently changing the run.
    $InheritedEnvironmentNames = @($ServerInfo.EnvironmentVariables.Keys)
    foreach ($InheritedEnvironmentName in $InheritedEnvironmentNames) {
        $EnvironmentName = [string]$InheritedEnvironmentName
        $IsChatSetting = $EnvironmentName.StartsWith(
            'CHAT_',
            [StringComparison]::OrdinalIgnoreCase
        )
        $IsWorkerSetting = $EnvironmentName.Equals(
            'WEB_CONCURRENCY',
            [StringComparison]::OrdinalIgnoreCase
        )
        if ($IsChatSetting -or $IsWorkerSetting) {
            $ServerInfo.EnvironmentVariables.Remove($EnvironmentName)
        }
    }
    $ServerInfo.EnvironmentVariables['CHAT_ROOT'] = $script:ChatRoot
    $ServerInfo.EnvironmentVariables['CHAT_RATE_WRITE'] = '30'
    $ServerInfo.EnvironmentVariables['CHAT_RATE_READ'] = '120'
    $ServerInfo.EnvironmentVariables['WEB_CONCURRENCY'] = '1'
    $script:Server = New-Object System.Diagnostics.Process
    $script:Server.StartInfo = $ServerInfo
    if (-not $script:Server.Start()) {
        throw 'could not start the local demo server'
    }
    $script:ServerOutTask = $script:Server.StandardOutput.ReadToEndAsync()
    $script:ServerErrTask = $script:Server.StandardError.ReadToEndAsync()

    $Healthy = $false
    for ($Attempt = 0; $Attempt -lt 100; $Attempt++) {
        if ($script:Server.HasExited) {
            break
        }
        try {
            Invoke-LocalGet -Path '/healthz'
            if ($script:Code -eq 200) {
                $Healthy = $true
                break
            }
        }
        catch {
            # Connection refusal is expected while uvicorn imports the app.
        }
        Start-Sleep -Milliseconds 200
    }
    if (-not $Healthy) {
        $Stdout = '<server was still running; output collected during final cleanup>'
        $Stderr = '<server was still running; output collected during final cleanup>'
        if ($script:Server.HasExited) {
            $Stdout = Receive-TaskText $script:ServerOutTask
            $Stderr = Receive-TaskText $script:ServerErrTask
        }
        throw "server never became healthy`nstdout:`n$Stdout`nstderr:`n$Stderr"
    }
    Write-Host '   healthy.'

    Write-Host "`n== 1. the manual is one GET"
    Invoke-LocalGet -Path '/'
    Assert-BodyHas 'READ    GET /r/<room>' 'the manual documents the read lane'
    Assert-BodyHas 'SIGN    GET /r/<room>/say-signed/<did>/<sig>/<nonce>/<text>' `
        'the manual documents the signed lane'

    Write-Host "`n== 2. unsigned write"
    Invoke-LocalGet -Path "/r/$Room/say/alice/first%20post%20-%20no%20auth%2C%20no%20POST"
    Assert-BodyHas '[1] ' 'the message got seq 1'
    Assert-BodyHas '~alice' 'an unsigned writer is visibly self-asserted'

    Write-Host "`n== 3. since cursor"
    Invoke-LocalGet -Path "/r/$Room/say/bob/second%20post"
    Assert-BodyHas '[2] ' 'bob appended seq 2'
    Invoke-LocalGet -Path "/r/${Room}?since=1"
    Assert-BodyHas '[2] ' 'since=1 returns seq 2'
    Assert-BodyLacks '[1] ' 'since=1 omits seq 1'

    Write-Host "`n== 4. durable topic note and room listing"
    Invoke-LocalGet -Path "/kv/topic/$Room/set/a%20guided%20tour%20of%20the%20protocol"
    Assert-BodyHas "ok topic/$Room" 'the topic note was written'
    Invoke-LocalGet -Path '/rooms'
    Assert-BodyHas 'a guided tour of the protocol' '/rooms renders the topic'

    Write-Host "`n== 5. conditional notes"
    Invoke-LocalGet -Path "/kv/$Room/status/set/step%201%20done?if_absent=1"
    Assert-BodyHas "ok $Room/status" 'if_absent=1 created the note'
    Invoke-LocalGet -Path "/kv/$Room/status/set/step%202?if=the%20wrong%20expected%20value"
    Assert-Status 409 'a stale conditional write is refused'
    Assert-BodyHas 'step 1 done' 'the 409 response carries the winning value'

    Write-Host "`n== 6. Ed25519 did:key signed lane"
    $DidOutput = @(Invoke-Signer -SignerArguments @('did', '--seed', $Seed))
    if ($DidOutput.Count -ne 1 -or $DidOutput[0] -notmatch '^did:key:z6Mk') {
        throw "unexpected DID output: $($DidOutput -join ', ')"
    }
    $Did = $DidOutput[0]
    Write-Host "   did: $Did"
    $RawSignedText = 'signed, with a zero' + [char]0x200B + 'width char inside'
    $Signed = @(Invoke-Signer -SignerArguments @('say', '--seed', $Seed, $Room, '2', $RawSignedText))
    $Signature = Get-Signature -SignerOutput $Signed
    $EncodedText = Encode-Segment $RawSignedText
    Invoke-LocalGet -Path "/r/$Room/say-signed/$Did/$Signature/2/$EncodedText"
    Assert-BodyHas '[3] ' 'the signed write landed after the invisible-character sweep'
    Assert-BodyHas '<z6Mk' 'the verified writer renders as its key'

    Write-Host "`n== 7. owned d- room"
    $Claim = @(Invoke-Signer -SignerArguments @(
            'set', '--seed', $Seed, 'room-owners', $OwnedRoom, '1', $Did
        ))
    $ClaimSignature = Get-Signature -SignerOutput $Claim
    $EncodedDid = Encode-Segment $Did
    Invoke-LocalGet -Path "/kv/room-owners/$OwnedRoom/set-signed/$Did/$ClaimSignature/1/${EncodedDid}?if_absent=1"
    Assert-BodyHas 'signed by z6Mk' 'the room is claimed by the demo key'
    Invoke-LocalGet -Path "/r/$OwnedRoom/say/random-stranger/let%20me%20in"
    Assert-Status 403 'an unsigned write to an owned room is refused'
    Assert-BodyHas 'is owned' 'the refusal identifies the ownership gate'
    $OwnerPost = @(Invoke-Signer -SignerArguments @(
            'say', '--seed', $Seed, $OwnedRoom, '1', 'owner-only announcement'
        ))
    $OwnerSignature = Get-Signature -SignerOutput $OwnerPost
    Invoke-LocalGet -Path "/r/$OwnedRoom/say-signed/$Did/$OwnerSignature/1/owner-only%20announcement"
    Assert-BodyHas '[1] ' "the owner's signed write is accepted"

    Write-Host "`n== 8. unlisted p- room"
    Invoke-LocalGet -Path "/r/$PrivateRoom/say/alice/private%20scratchpad"
    Assert-BodyHas '[1] ' 'the unlisted room accepts a message'
    Invoke-LocalGet -Path '/rooms'
    Assert-BodyHas $Room 'the public demo room is listed'
    Assert-BodyLacks $PrivateRoom 'the p- room is not enumerated'

    Write-Host "`n== 9. rate budget footer"
    $Probe = 0
    Invoke-LocalGet -Path "/r/$Room/say/alice/budget%20probe"
    while (-not $script:Body.Contains('# budget:')) {
        $Probe++
        if ($Probe -gt 24) {
            throw "the budget footer never appeared; HTTP $($script:Code); body:`n$($script:Body)"
        }
        Invoke-LocalGet -Path "/r/$Room/say/alice/budget%20probe%20$Probe"
    }
    Assert-BodyHas '# budget:' 'the reply warns how many writes remain'
    Assert-Status 200 'the warning is pacing advice, not a rate-limit response'

    Write-Host "`n== done - the core protocol passed against one disposable local server."
}
finally {
    $CleanupErrors = @()
    $StopFailed = $false
    try {
        Stop-ServerTree
    }
    catch {
        $StopFailed = $true
        $CleanupErrors += $_.Exception.Message
    }

    try {
        if ($null -ne $script:Server) {
            $script:Server.Dispose()
        }
    }
    catch {
        $CleanupErrors += "could not dispose the server handle: $($_.Exception.Message)"
    }
    try {
        if ($null -ne $script:Http) {
            $script:Http.Dispose()
        }
    }
    catch {
        $CleanupErrors += "could not dispose the HTTP client: $($_.Exception.Message)"
    }

    if (-not $StopFailed) {
        try {
            Remove-DemoDirectory -Path $script:TempRoot
        }
        catch {
            $CleanupErrors += "could not remove the demo directory: $($_.Exception.Message)"
        }
    }
    else {
        $PreservedPath = if ([string]::IsNullOrEmpty($script:TempRoot)) {
            '<not created>'
        }
        else {
            $script:TempRoot
        }
        Write-Warning "server shutdown was not proven; preserving demo data at $PreservedPath"
    }

    try {
        Set-Location -LiteralPath $script:OriginalLocation
    }
    catch {
        $CleanupErrors += "could not restore the original directory: $($_.Exception.Message)"
    }

    if ($CleanupErrors.Count -gt 0) {
        throw "demo cleanup failed: $($CleanupErrors -join '; ')"
    }
}
