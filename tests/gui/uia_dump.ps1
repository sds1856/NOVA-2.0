# Reads the UI Automation tree of every top-level window of one process, the way a
# screen reader such as Narrator sees it, and prints it as JSON (one element per entry).
# Windows PowerShell 5.1 or later on Windows; uses .NET's UIAutomationClient.
# Then, like a screen reader's "select", calls SelectionItem.Select on each control named
# in -Select (in order) and reports whether that worked. The tree is read first.
# Usage: powershell -NoProfile -ExecutionPolicy Bypass -File uia_dump.ps1 -ProcessId <pid>
#        [-Select 'Reduce motion: On|Memory']   (names separated by |)
param([Parameter(Mandatory = $true)][int]$ProcessId, [int]$MaxElements = 3000, [string]$Select = '')
$ErrorActionPreference = 'Stop'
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

$selections = New-Object System.Collections.ArrayList
foreach ($name in @($Select -split '\|' | Where-Object { $_ })) {
    $result = 'not found'
    $named = New-Object System.Windows.Automation.AndCondition(
        (New-Object System.Windows.Automation.PropertyCondition($A::NameProperty, $name)),
        (New-Object System.Windows.Automation.PropertyCondition($A::ControlTypeProperty, [System.Windows.Automation.ControlType]::RadioButton)))
    foreach ($w in $windows) {
        $target = $w.FindFirst([System.Windows.Automation.TreeScope]::Descendants, $named)
        if ($target -eq $null) { continue }
        try {
            $target.GetCurrentPattern([System.Windows.Automation.SelectionItemPattern]::Pattern).Select()
            $result = 'selected'
        } catch {
            $result = 'failed: ' + $_.Exception.Message
        }
        break
    }
    [void]$selections.Add([ordered]@{ name = $name; result = $result })
}
ConvertTo-Json -InputObject ([ordered]@{ elements = @($out); selected = @($selections) }) -Depth 4 -Compress
