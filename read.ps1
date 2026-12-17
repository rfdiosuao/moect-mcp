$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
Add-Type -AssemblyName UIAutomationClient
$ids = @(Get-Process Weixin -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Id)
function Get-Elements($element,$scope) {
    $element.FindAll($scope,[Windows.Automation.Condition]::TrueCondition)
}
$windows = foreach($window in (Get-Elements ([Windows.Automation.AutomationElement]::RootElement) Children)){
    $wc = $window.Current
    if ($wc.ProcessId -notin $ids -or $wc.ClassName -notin 'mmui::MainWindow','mmui::ChatSingleWindow'){continue}
    $title = $null
    $list = $null
    $sessions = @()
    $single = $false
    foreach($el in (Get-Elements $window Descendants)){
        $c = $el.Current
        if ($c.AutomationId -like '*.current_chat_name_label') {$title=$el}
        if ($c.ClassName -eq 'mmui::ChatTitleBarChatSingleView') {$single=$true}
        if ($c.AutomationId -eq 'chat_message_list') {$list=$el}
        if ($c.ClassName -eq 'mmui::ChatSessionCell' -and !$c.IsOffscreen){
            $name = $c.AutomationId -replace '^session_item_', ''
            if (!$name -or $name -eq $c.AutomationId){$name=$c.Name.Split([char]10)[0]}
            if ($name){$sessions += @{name=$name;summary=$c.Name}}
        }
    }
    $name=$null
    $items=@()
    if ($title -and $list){
        $name=$title.Current.Name
        foreach($el in (Get-Elements $list Descendants)){
            $c=$el.Current
            if ($c.ClassName -match '^mmui::Chat(.*)ItemView$' -and !$c.IsOffscreen){
                $items+=@{kind=$c.ClassName.Substring(6);text=$c.Name}
            }
        }
        if ($title.Current.Name -ne $name){throw 'Chat changed during capture. Retry.'}
    }
    @{name=$name;single=$single;items=$items;sessions=$sessions;window=$wc.ClassName}
}
if (!$windows){throw 'No accessible Weixin window'}
ConvertTo-Json -InputObject @($windows) -Depth 8 -Compress
