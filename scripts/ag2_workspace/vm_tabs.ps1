# Operate on the Chrome tab strip of the logged-in Windows research account.
# No document input, clicking in web content, authentication or navigation.
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName UIAutomationClient,UIAutomationTypes
Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
public static class TabDesktop {
    [StructLayout(LayoutKind.Sequential)] public struct Point { public int x, y; }
    [StructLayout(LayoutKind.Sequential)] public struct InputInfo { public uint size, time; }
    [DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();
    [DllImport("user32.dll")] static extern bool PostMessage(IntPtr h, int msg, int wp, int lp);
    [DllImport("user32.dll")] static extern bool ScreenToClient(IntPtr h, ref Point p);
    [DllImport("user32.dll")] static extern bool GetLastInputInfo(ref InputInfo e);
    [DllImport("user32.dll")] static extern IntPtr WindowFromPoint(Point p);
    [DllImport("user32.dll")] public static extern bool SetProcessDPIAware();
    public static void Check(IntPtr h) {
        var v = new InputInfo(); v.size = 8;
        if (!GetLastInputInfo(ref v) || unchecked((uint)Environment.TickCount-v.time)<3500 ||
            h!=GetForegroundWindow()) throw new Exception("desktop busy");
    }
    public static void TabMenu(IntPtr h, int x, int y) {
        Check(h);
        var p=new Point {x=x,y=y};
        if(WindowFromPoint(p)!=h || !ScreenToClient(h, ref p)) throw new Exception("covered tab");
        int pos=p.x|(p.y<<16);
        if(!PostMessage(h,516,2,pos) || !PostMessage(h,517,0,pos))
            throw new Exception("could not open tab menu");
    }
}
'@
[void][TabDesktop]::SetProcessDPIAware()
$ae = [Windows.Automation.AutomationElement]
$sc = [Windows.Automation.TreeScope]
function Get-ClassItems($node,$class) {
    $test = New-Object Windows.Automation.PropertyCondition($ae::ClassNameProperty,$class)
    $node.FindAll($sc::Descendants,$test)
}
function Get-Identity($element) { $element.GetRuntimeId() -join '.' }
function Get-StripTabs {
    $bar = @(Get-ClassItems $window 'TabContainer')
    if ($bar.Count -ne 1) {throw 'tab strip unavailable'}
    $test = New-Object Windows.Automation.PropertyCondition($ae::ControlTypeProperty,[Windows.Automation.ControlType]::TabItem)
    $bar[0].FindAll($sc::Children,$test) | Where-Object {$_.Current.ClassName -eq 'Tab'}
}
function Test-Selected($tab) {
    $tab.GetCurrentPropertyValue([Windows.Automation.SelectionItemPattern]::IsSelectedProperty)
}
function Find-Command($pattern) {
    $found = @(Get-ClassItems $window 'MenuItemView' | Where-Object {
        $_.Current.Name -match $pattern -and $_.Current.IsEnabled -and !$_.Current.IsOffscreen
    })
    if ($found.Count -ne 1) {throw 'ambiguous menu'}
    $found[0]
}
function Invoke-CommandItem($pattern) {
    $element = Find-Command $pattern
    $element.GetCurrentPattern([Windows.Automation.InvokePattern]::Pattern).Invoke()
    Start-Sleep -Milliseconds 460
}
function Open-TabMenu($tab) {
    $r=$tab.Current.BoundingRectangle
    if ($r.IsEmpty -or $r.Width -lt 18 -or $r.Height -gt 90 -or $tab.Current.IsOffscreen) {
        throw 'tab is not visible'
    }
    [TabDesktop]::TabMenu($hw,[int]($r.Left+$r.Width/2),[int]($r.Top+$r.Height/2))
    Start-Sleep -Milliseconds 320
}
function Check-GroupName {
    $groups = @(Get-ClassItems $window 'TabGroupHeader' | Where-Object {
        $_.Current.Name -match '^\s*그룹 AG2 사용자 확인 - 탭 '
    })
    if ($groups.Count -gt 1) {throw 'duplicate approval groups'}
    return $groups.Count
}
function Set-GroupLabel($target) {
    $fields = @(Get-ClassItems $window 'TabGroupEditorTitleField')
    if ($fields.Count -eq 0) {
        $groups = @(Get-ClassItems $window 'TabGroupHeader' | Where-Object {
            $_.Current.Name -match '이름이 지정되지 않은 그룹 - 탭 1개'
        })
        if ($groups.Count -ne 1 -or $target.Current.Name -notmatch '이름이 지정되지 않은 그룹에 속함') {
            throw 'ambiguous unnamed group'
        }
        Open-TabMenu $groups[0]
        $fields = @(Get-ClassItems $window 'TabGroupEditorTitleField')
    }
    if ($fields.Count -ne 1 -or !$fields[0].Current.HasKeyboardFocus) {throw 'group title not focused'}
    $field = $fields[0]
    $vp = $field.GetCurrentPattern([Windows.Automation.ValuePattern]::Pattern)
    if ($vp.Current.Value -ne '') {throw 'group already named'}
    $vp.SetValue('AG2 사용자 확인')
    Add-Type -AssemblyName System.Windows.Forms
    # Chrome needs an edit event on the native title field before commit.
    foreach ($key in @('{END} ','{BACKSPACE}','{ENTER}')) {
        if (!$field.Current.HasKeyboardFocus) {throw 'focus moved'}
        if ($key -eq '{ENTER}' -and $vp.Current.Value -ne 'AG2 사용자 확인') {throw 'title changed'}
        [Windows.Forms.SendKeys]::SendWait($key)
        Start-Sleep -Milliseconds 180
    }
    Start-Sleep -Milliseconds 420
}
function Confirm-ActiveTab($tab) {
    $selected = @(Get-StripTabs | Where-Object {Test-Selected $_})
    if ($selected.Count -ne 1 -or (Get-Identity $selected[0]) -ne (Get-Identity $tab)) {
        throw 'wrong tab selected'
    }
    $bar=@(Get-ClassItems $window 'OmniboxViewViews')
    if ($bar.Count -ne 1 -or $bar[0].Current.HasKeyboardFocus) {throw 'address unavailable or editing'}
    $raw=$bar[0].GetCurrentPropertyValue([Windows.Automation.ValuePattern]::ValueProperty)
    if ($raw -notmatch '^\w+://') {$raw='https://'+$raw}
    $uri=[Uri]$raw
    if ($uri.Scheme -ne 'https' -or !$uri.IsDefaultPort -or $uri.Host -ne $request.host -or
        $uri.UserInfo -or $tab.Current.Name -match 'AG2 사용자 확인 안내') {throw 'check site manually'}
}
function Invoke-TabRequest {
    if ((quser.exe 2>$null) -match 'rdp-tcp') {throw 'RDP connected'}
    $hw=[TabDesktop]::GetForegroundWindow()
    $window=$ae::FromHandle($hw)
    $proc=Get-Process -Id $window.Current.ProcessId
    if ($proc.ProcessName -ne 'chrome' -or $window.Current.ClassName -ne 'Chrome_WidgetWin_1') {
        throw 'Chrome must be in foreground'
    }
    $stamp="$($proc.Id)/$($proc.StartTime.Ticks)/$hw"
    $tabs=@(Get-StripTabs)
    if ($tabs.Count -eq 0) {throw 'no visible tab strip'}
    $ids=@($tabs | ForEach-Object {Get-Identity $_})
    if ($request.action -eq 'before') {
        return @{stamp=$stamp; ids=$ids}
    }
    if ($request.stamp -ne $stamp) {throw 'different browser window'}
    if ($request.action -eq 'resolve') {
        $targets = @($tabs | Where-Object {(Get-Identity $_) -eq $request.target})
    } else {
        $targets = @($tabs | Where-Object {(Get-Identity $_) -notin $request.ids})
        if ($ids.Count -ne ($request.ids.Count+1)) {throw 'other tabs changed'}
    }
    if ($targets.Count -ne 1) {throw 'expected one new tab'}
    $target = $targets[0]
    $targetId = Get-Identity $target
    Confirm-ActiveTab $target
    if (@(Get-ClassItems $window 'MenuItemView').Count) {throw 'menu already open'}
    $inGroup = $target.Current.Name -match 'AG2 사용자 확인 그룹에 속함'
    if ($request.action -eq 'wait') {
        if (!$inGroup) {
            if ($target.Current.Name -match '그룹에 속함') {throw 'already in another group'}
            $exists=Check-GroupName
            Open-TabMenu $target
            if ($exists) {
                $menu=Find-Command '^그룹에 탭 추가$'
                $menu.GetCurrentPattern([Windows.Automation.ExpandCollapsePattern]::Pattern).Expand()
                Start-Sleep -Milliseconds 280
                Invoke-CommandItem '^AG2 사용자 확인$'
            } else {
                Invoke-CommandItem '^새 그룹에 탭 추가$'
                Set-GroupLabel $target
            }
        }
        $post = @(Get-StripTabs | Where-Object {(Get-Identity $_) -eq $targetId})
        if ($post.Count -ne 1 -or $post[0].Current.Name -notmatch 'AG2 사용자 확인 그룹에 속함') {
            throw 'group not verified'
        }
        return @{target=$targetId; stamp=$stamp; grouped=$true}
    }
    if ($request.action -notin @('done','resolve') -or $tabs.Count -lt 2) {throw 'no eligible action'}
    if (($request.action -eq 'resolve') -ne $inGroup) {throw 'approval state changed'}
    if (!$inGroup -and $target.Current.Name -match '그룹에 속함') {throw 'unrelated group'}
    Open-TabMenu $target
    Invoke-CommandItem '^닫기 Ctrl\+W$'
    $wanted = @($ids | Where-Object {$_ -ne $targetId})
    $after = @(Get-StripTabs | ForEach-Object {Get-Identity $_})
    if (!$after.Count -or (Compare-Object $wanted $after)) {throw 'close not verified'}
    return @{closed=$true}
}

try {
    $request = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('REQUEST_JSON')) | ConvertFrom-Json
    $result = Invoke-TabRequest
} catch {
    $result = @{error='Browser state changed or not safe to act. Check manually.'; line=$_.InvocationInfo.ScriptLineNumber}
}
[IO.File]::WriteAllText((Join-Path $dir 'tmp'),($result | ConvertTo-Json -Compress),[Text.Encoding]::UTF8)
[IO.File]::Move((Join-Path $dir 'tmp'),(Join-Path $dir 'answer'))
