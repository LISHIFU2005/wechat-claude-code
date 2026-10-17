# =============================================================================
# Keep-Awake: Prevent Windows sleep/hibernate/display-off while daemon runs
# Uses SetThreadExecutionState API to tell Windows the app needs the system awake
# =============================================================================

param(
    [int]$ParentPid = 0
)

Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;

public class PowerState {
    [DllImport("kernel32.dll", SetLastError = true)]
    public static extern uint SetThreadExecutionState(uint esFlags);

    public const uint ES_CONTINUOUS        = 0x80000000;
    public const uint ES_SYSTEM_REQUIRED   = 0x00000001;
    public const uint ES_DISPLAY_REQUIRED  = 0x00000002;
}
'@

# Apply keep-awake: prevent sleep AND display-off
$flags = [PowerState]::ES_CONTINUOUS -bor [PowerState]::ES_SYSTEM_REQUIRED -bor [PowerState]::ES_DISPLAY_REQUIRED
[PowerState]::SetThreadExecutionState($flags) | Out-Null

Write-Output "Keep-awake activated (PID: $PID, watching parent PID: $ParentPid)"

# Loop: re-assert every 60 seconds, exit if parent process dies
while ($true) {
    Start-Sleep -Seconds 60

    # Check if parent process is still alive
    if ($ParentPid -gt 0) {
        $parent = Get-Process -Id $ParentPid -ErrorAction SilentlyContinue
        if (-not $parent) {
            Write-Output "Parent process ($ParentPid) exited, releasing keep-awake"
            # Release hold on sleep/display
            [PowerState]::SetThreadExecutionState([PowerState]::ES_CONTINUOUS) | Out-Null
            break
        }
    }

    # Re-assert keep-awake (must be called periodically)
    [PowerState]::SetThreadExecutionState($flags) | Out-Null
}
