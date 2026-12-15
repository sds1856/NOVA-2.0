# Reads the UI Automation tree of every top-level window of one process, the way a
# screen reader such as Narrator sees it, and prints it as JSON (one element per entry).
# Windows PowerShell 5.1 or later on Windows; uses .NET's UIAutomationClient.
# Usage: powershell -NoProfile -ExecutionPolicy Bypass -File uia_dump.ps1 -ProcessId <pid>
param([Parameter(Mandatory = $true)][int]$ProcessId, [int]$MaxElements = 3000)
$ErrorActionPreference = 'Stop'
trap { [Console]::Error.WriteLine("uia_dump failed: $($_.Exception.GetType().FullName): $($_.Exception.Message) at line $($_.InvocationInfo.ScriptLineNumber)"); exit 1 }
Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes
$A = [System.Windows.Automation.AutomationElement]
$condition = New-Object System.Windows.Automation.PropertyCondition($A::ProcessIdProperty, $ProcessId)
$windows = $A::RootElement.FindAll([System.Windows.Automation.TreeScope]::Children, $condition)
$walker = [System.Windows.Automation.TreeWalker]::RawViewWalker
$out = New-Object System.Collections.ArrayList

function Read-Element($element, [int]$depth, [string]$window) {
    if ($out.Count -ge $MaxElements) { return }
    $c = $element.Current
    $patterns = @($element.GetSupportedPatterns() | ForEach-Object { $_.ProgrammaticName -replace 'PatternIdentifiers.Pattern$', '' })
    $toggle = ''
    $selected = ''
    try {
        if ($patterns -contains 'Toggle') {
            $toggle = [string]$element.GetCurrentPattern([System.Windows.Automation.TogglePattern]::Pattern).Current.ToggleState
        }
        if ($patterns -contains 'SelectionItem') {
            $selected = [string]$element.GetCurrentPattern([System.Windows.Automation.SelectionItemPattern]::Pattern).Current.IsSelected
        }
    } catch { }
    [void]$out.Add([ordered]@{
        window = $window
        depth = $depth
        controlType = ($c.ControlType.ProgrammaticName -replace '^ControlType\.', '')
        localizedControlType = $c.LocalizedControlType
        name = $c.Name
        helpText = $c.HelpText
        className = $c.ClassName
        frameworkId = $c.FrameworkId
        focusable = $c.IsKeyboardFocusable
        enabled = $c.IsEnabled
        offscreen = $c.IsOffscreen
        patterns = ($patterns -join ',')
        toggleState = $toggle
        isSelected = $selected
    })
    $child = $walker.GetFirstChild($element)
    while ($child -ne $null -and $out.Count -lt $MaxElements) {
        Read-Element $child ($depth + 1) $window
        $child = $walker.GetNextSibling($child)
    }
}

foreach ($w in $windows) { Read-Element $w 0 $w.Current.Name }
ConvertTo-Json -InputObject @($out) -Depth 3 -Compress
