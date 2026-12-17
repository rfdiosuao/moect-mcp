$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName UIAutomationClient
$windows = @(Get-Process -Name Moect -ErrorAction SilentlyContinue | Where-Object { $_.MainWindowHandle -ne 0 })
if ($windows.Count -ne 1) { exit 11 }
$root = [Windows.Automation.AutomationElement]::FromHandle($windows[0].MainWindowHandle)
$condition = [Windows.Automation.AndCondition]::new(
    [Windows.Automation.PropertyCondition]::new([Windows.Automation.AutomationElement]::NameProperty, '重新连接并整理微信'),
    [Windows.Automation.PropertyCondition]::new([Windows.Automation.AutomationElement]::ControlTypeProperty, [Windows.Automation.ControlType]::Button))
$buttons = $root.FindAll([Windows.Automation.TreeScope]::Descendants, $condition)
if ($buttons.Count -ne 1) { exit 12 }
if (!$buttons[0].Current.IsEnabled) { exit 13 }
$invoke = $buttons[0].GetCurrentPattern([Windows.Automation.InvokePattern]::Pattern)
$invoke.Invoke()
exit 0
