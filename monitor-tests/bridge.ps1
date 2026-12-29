function Get-LabValue($Object, [string]$Name, $Default = $null) {
    $property = $Object.PSObject.Properties[$Name]
    if ($property) { return $property.Value }
    $Default
}

function ConvertTo-LabRelease($Release) {
    if ($null -eq $Release) { return '' }
    ConvertTo-Json $Release -Depth 6 -Compress
}

$labOptions = ConvertFrom-Json $(if ($env:MONITOR_OPTIONS) { $env:MONITOR_OPTIONS } else { '{}' })
$script:Lab = @{
    Rpc      = Join-Path $env:MONITOR_LAB 'rpc'
    Next     = 1
    Busy     = $false
    Folder   = ''
    Opened   = New-Object System.Collections.ArrayList
    External = New-Object System.Collections.ArrayList
    Free     = Get-LabValue $labOptions 'free'
    Release  = ConvertTo-LabRelease (Get-LabValue $labOptions 'release')
    Disk     = ${function:Get-DiskFreeBytes}
}
Add-Type -Namespace MonitorLab -Name Native -MemberDefinition '[DllImport("user32.dll")] public static extern System.IntPtr SendMessage(System.IntPtr window, uint message, System.IntPtr w, System.IntPtr l);'

function Get-ProbeHosts { @('127.0.0.1') }

function Get-DiskFreeBytes([string]$Path) {
    if ($null -ne $script:Lab.Free) { return [long]$script:Lab.Free }
    & $script:Lab.Disk $Path
}

function Start-Process {
    param([Parameter(Position = 0)][string]$FilePath, [Parameter(Position = 1)]$ArgumentList, $WindowStyle, [switch]$PassThru)
    if ([System.IO.Path]::GetFileName($FilePath) -in @('explorer.exe', 'notepad.exe')) {
        [void]$script:Lab.Opened.Add(([string]$ArgumentList).Trim('"'))
        return
    }
    if ($FilePath -match '^(https?|mailto):') {
        [void]$script:Lab.External.Add($FilePath)
        return
    }
    throw "The test does not start $FilePath"
}

function Show-Message([string]$Text, [string]$Buttons = 'OK', [string]$Icon = 'Information') {
    $owner = if ($script:Panel -and $script:Panel.Visible) { $script:Panel } else { $null }
    $form = New-Object System.Windows.Forms.Form
    $form.Name = 'LabMessage'
    $form.Text = 'Scrcpy Monitor'
    $form.AutoSize = $true
    $form.StartPosition = [System.Windows.Forms.FormStartPosition]::CenterScreen
    $layout = New-Object System.Windows.Forms.FlowLayoutPanel
    $layout.AutoSize = $true
    $layout.FlowDirection = [System.Windows.Forms.FlowDirection]::TopDown
    $label = New-Object System.Windows.Forms.Label
    $label.AutoSize = $true
    $label.MaximumSize = New-Object System.Drawing.Size(480, 0)
    $label.Text = $Text
    $layout.Controls.Add($label)
    foreach ($match in [regex]::Matches($Buttons, 'OK|Yes|No|Cancel|Retry|Abort|Ignore')) {
        $button = New-Object System.Windows.Forms.Button
        $button.Text = $match.Value
        $button.DialogResult = [System.Windows.Forms.DialogResult]$match.Value
        $layout.Controls.Add($button)
    }
    $form.Controls.Add($layout)
    $script:Prompts++
    try {
        if ($owner) { return $form.ShowDialog($owner) }
        $form.ShowDialog()
    } finally {
        $script:Prompts--
        $form.Dispose()
    }
}

function Show-Error([string]$Message) {
    Write-Log "ERROR: $Message"
    [void](Show-Message $Message 'OK' 'Error')
}

function New-LabFolderDialog {
    $dialog = [pscustomobject]@{ Description = ''; SelectedPath = ''; ShowNewFolderButton = $true }
    $dialog | Add-Member ScriptMethod ShowDialog {
        if (-not $script:Lab.Folder) { return [System.Windows.Forms.DialogResult]::Cancel }
        $this.SelectedPath = $script:Lab.Folder
        [System.Windows.Forms.DialogResult]::OK
    }
    $dialog | Add-Member ScriptMethod Dispose { }
    $dialog
}

function Start-UpdateCheck([bool]$Manual) {
    if (-not $script:UpdateConfig -or $script:Updating) { return }
    if ($script:UpdateCheck) {
        if ($Manual) {
            $script:UpdateCheck.Manual = $true
            $script:UpdateStatus = 'Checking for updates...'
        }
        return
    }
    $shell = [PowerShell]::Create()
    [void]$shell.AddScript({
        param($Json)
        $ErrorActionPreference = 'Stop'
        if (-not $Json) { return }
        $value = ConvertFrom-Json $Json
        if ($value.PSObject.Properties['error']) { throw [string]$value.error }
        $value
    }).AddArgument($script:Lab.Release)
    $script:UpdateCheck = @{ Shell = $shell; Handle = $shell.BeginInvoke(); Manual = $Manual }
    if ($Manual) { $script:UpdateStatus = 'Checking for updates...' }
}

function Invoke-LabLater([scriptblock]$Action, $Argument = $null) {
    $timer = New-Object System.Windows.Forms.Timer
    $timer.Interval = 1
    $timer.Tag = @{ Action = $Action; Argument = $Argument }
    $timer.add_Tick({
        param($sender, $e)
        $job = $sender.Tag
        $sender.Stop()
        $sender.Dispose()
        Invoke-Safely { & $job.Action $job.Argument }
    })
    $timer.Start()
}

function Invoke-LabPress($Item, [string]$Name) {
    if ($null -eq $Item) { throw "'$Name' was not found" }
    if (-not $Item.Enabled) { throw "'$Name' is disabled" }
    Invoke-LabLater { param($target) $target.PerformClick() } $Item
}

function Get-LabPlain([string]$Text) { $Text.Replace('&', '') }

function Get-LabControls($Control) {
    foreach ($child in $Control.Controls) {
        $child
        Get-LabControls $child
    }
}

function Get-LabItems($Items) {
    foreach ($item in @($Items)) { if ($item -is [System.Windows.Forms.ToolStripMenuItem]) { $item } }
}

function Get-LabMenu($Items, $Found) {
    foreach ($item in @(Get-LabItems $Items)) {
        $text = Get-LabPlain $item.Text
        if (-not $Found.Contains($text)) { $Found[$text] = $item }
        Get-LabMenu $item.DropDownItems $Found
    }
}

function Get-LabPanelMenu {
    $found = New-Object System.Collections.Specialized.OrderedDictionary
    Get-LabMenu $script:Panel.MainMenuStrip.Items $found
    , $found
}

function Get-LabTray($Items) {
    foreach ($item in @(Get-LabItems $Items)) {
        $entry = @{ text = Get-LabPlain $item.Text; enabled = $item.Enabled; checked = $item.Checked }
        if ($item.DropDownItems.Count) { $entry.items = @(Get-LabTray $item.DropDownItems) }
        $entry
    }
}

function Get-LabButtons {
    $connect = Get-LabControls $script:Panel | Where-Object { $_ -is [System.Windows.Forms.Button] -and $_.Text -like 'Connect Wi-Fi*' } | Select-Object -First 1
    @{ toggle = $script:PanelToggle; combine = $script:PanelCombine; logs = $script:PanelLogs; open = $script:PanelOpen
       close = $script:PanelClose; disconnect = $script:PanelDisconnect; switch = $script:PanelSwitch
       refresh = $script:PanelScanNow; connect = $connect }
}

function Get-LabForm {
    @([System.Windows.Forms.Application]::OpenForms) | Where-Object { $_.Visible -and $_.Modal } | Select-Object -Last 1
}

function Get-LabGuideForm {
    @([System.Windows.Forms.Application]::OpenForms) | Where-Object { $_.Visible -and $_.Text -eq 'Scrcpy Monitor user guide' } | Select-Object -First 1
}

function Get-LabDialog {
    $form = Get-LabForm
    if (-not $form) { return $null }
    $controls = @(Get-LabControls $form)
    $dialog = @{ kind = 'form'; title = $form.Text; text = ''
        buttons = @($controls | Where-Object { $_ -is [System.Windows.Forms.Button] } | ForEach-Object { Get-LabPlain $_.Text }) }
    if ($form.Name -eq 'LabMessage') {
        $dialog.kind = 'message'
        $dialog.text = ($controls | Where-Object { $_ -is [System.Windows.Forms.Label] } | Select-Object -First 1).Text
    } elseif ($form.Text -eq 'Connect Wi-Fi device') {
        $dialog.kind = 'connect'
        $dialog.text = ($controls | Where-Object { $_ -is [System.Windows.Forms.TextBox] } | Select-Object -First 1).Text
        $dialog.port = ($controls | Where-Object { $_ -is [System.Windows.Forms.ComboBox] } | Select-Object -First 1).Text
    } elseif ($form.Text -eq 'Apps for per-app logs') {
        $dialog.kind = 'apps'
        $list = $controls | Where-Object { $_ -is [System.Windows.Forms.CheckedListBox] } | Select-Object -First 1
        $dialog.items = @(for ($i = 0; $i -lt $list.Items.Count; $i++) {
            $text = [string]$list.Items[$i]
            @{ package = ($text -split ' ')[0]; text = $text; checked = $list.GetItemChecked($i) }
        })
    }
    $dialog
}

function Get-LabGuide {
    $form = Get-LabGuideForm
    if (-not $form) { return $null }
    $browser = $form.Controls[0]
    if ($browser.ReadyState -ne [System.Windows.Forms.WebBrowserReadyState]::Complete -or -not $browser.Document.Body) { return $null }
    $page = $browser.Document.GetElementsByTagName('html')[0]
    $count = @([System.Windows.Forms.Application]::OpenForms | Where-Object { $_.Visible -and $_.Text -eq $form.Text }).Count
    @{ count = $count; title = $form.Text; file = [System.IO.Path]::GetFileName($browser.Url.LocalPath); scroll = $page.ScrollTop
       limit = [Math]::Max(0, $page.ScrollRectangle.Height - $browser.ClientSize.Height); length = ([string]$browser.Document.Body.InnerText).Length }
}

function Get-LabAbout {
    $form = $script:About
    if (-not $form -or $form.IsDisposed -or -not $form.Visible) { return $null }
    $texts = @(Get-LabControls $form | Where-Object { $_ -is [System.Windows.Forms.Label] } | ForEach-Object { $_.Text })
    @{ title = $form.Text; text = $texts -join "`n" }
}

function Get-LabRows {
    foreach ($item in @($script:PanelList.Items)) {
        @{ title = $item.SubItems[0].Text; connection = $item.SubItems[1].Text; status = $item.SubItems[2].Text
           recording = $item.SubItems[3].Text; logs = $item.SubItems[4].Text; serial = $item.Name; selected = $item.Selected }
    }
}

function Get-LabSessions {
    foreach ($session in @($script:Sessions.Values)) {
        $log = if ($session.LogCapture) { [string]$session.LogCapture.Path } else { '' }
        @{ serial = $session.Serial; title = $session.Title; connection = $session.Connection; status = Get-SessionStatus $session
           recording = [bool]$session.Recording; logging = [bool]$session.LogCapture; log = $log; shown = [bool]$session.WindowShown
           closed = [bool]$session.UserClosed; standby = $script:Standby.ContainsKey($session.Serial); stopping = [bool]$session.Stopping }
    }
}

function Get-LabState {
    $area = [System.Windows.Forms.Screen]::PrimaryScreen.WorkingArea
    $state = @{
        pid = $PID; exiting = [bool]($script:ExitRequested -or $script:Exiting); panel = $null; rows = @(); columns = @(); buttons = @{}
        menu = @{}; status_bar = ''; scan = ''; sort = $null; tray = $null; sessions = @(Get-LabSessions)
        busy = $script:Labels.Count + $script:Merges.Count + $script:Combines.Count; record_dir = [string]$script:RecordDir
        log_dir = [string]$script:DeviceLogDir; dialog = Get-LabDialog; guide = Get-LabGuide; about = Get-LabAbout
        opened = @($script:Lab.Opened.ToArray()); external = @($script:Lab.External.ToArray())
        screen = @($area.X, $area.Y, $area.Width, $area.Height)
    }
    if ($script:Panel -and -not $script:Panel.IsDisposed) {
        $panel = $script:Panel
        $state.panel = @{ visible = $panel.Visible; title = $panel.Text; geometry = @($panel.Left, $panel.Top, $panel.Width, $panel.Height) }
        $state.columns = @($script:PanelList.Columns | ForEach-Object { [string]$_.Tag })
        $sorter = $script:PanelList.ListViewItemSorter
        $state.sort = @($sorter.Column, $sorter.Descending)
        $state.rows = @(Get-LabRows)
        $state.status_bar = $script:PanelStatus.Text
        $state.scan = $script:PanelScan.Text
        foreach ($entry in (Get-LabButtons).GetEnumerator()) {
            $state.buttons[$entry.Key] = @{ text = Get-LabPlain $entry.Value.Text; enabled = $entry.Value.Enabled }
        }
        foreach ($entry in (Get-LabPanelMenu).GetEnumerator()) {
            $state.menu[$entry.Key] = @{ enabled = $entry.Value.Enabled; checked = $entry.Value.Checked }
        }
    }
    if ($script:Tray) {
        $items = Open-LabTray
        $state.tray = @{ visible = $script:Tray.Visible; text = $script:Tray.Text; items = @(if ($items) { Get-LabTray $items }) }
    }
    $state
}

function Select-LabRows($Serials) {
    foreach ($item in @($script:PanelList.Items)) { $item.Selected = $item.Name -in @($Serials) }
    Update-PanelButtons
}

function Invoke-LabProtected($Target, [string]$Name, [object[]]$Arguments) {
    $method = $Target.GetType().GetMethod($Name, [System.Reflection.BindingFlags]'Instance, NonPublic')
    [void]$method.Invoke($Target, [object[]]@($Arguments | ForEach-Object { $_.PSObject.BaseObject }))
}

function Set-LabAnswer($Request) {
    $form = Get-LabForm
    if (-not $form) { throw 'No dialog is open' }
    $controls = @(Get-LabControls $form)
    if ($Request.PSObject.Properties['address']) {
        ($controls | Where-Object { $_ -is [System.Windows.Forms.TextBox] } | Select-Object -First 1).Text = [string]$Request.address
    }
    if ($Request.PSObject.Properties['port']) {
        ($controls | Where-Object { $_ -is [System.Windows.Forms.ComboBox] } | Select-Object -First 1).Text = [string]$Request.port
    }
    if ($Request.PSObject.Properties['apps']) {
        $list = $controls | Where-Object { $_ -is [System.Windows.Forms.CheckedListBox] } | Select-Object -First 1
        for ($i = 0; $i -lt $list.Items.Count; $i++) {
            $list.SetItemChecked($i, ((([string]$list.Items[$i]) -split ' ')[0] -in @($Request.apps)))
        }
    }
    $button = $controls | Where-Object { $_ -is [System.Windows.Forms.Button] -and (Get-LabPlain $_.Text) -eq $Request.button } | Select-Object -First 1
    Invoke-LabPress $button $Request.button
}

function Get-LabHref($Link) {
    $href = [string]$Link.GetAttribute('href')
    if ($href -match '^(file|about):' -and $href.Contains('#')) { return $href.Substring($href.IndexOf('#')) }
    $href
}

function Get-LabAnchor($Document, [string]$Id) {
    $element = $Document.GetElementById($Id)
    if ($element) { return $element }
    foreach ($anchor in $Document.GetElementsByTagName('a')) { if ($anchor.GetAttribute('name') -eq $Id) { return $anchor } }
}

function Get-LabLinks {
    $document = (Get-LabGuideForm).Controls[0].Document
    foreach ($link in $document.Links) {
        $href = Get-LabHref $link
        $target = if ($href.StartsWith('#')) { [bool](Get-LabAnchor $document $href.Substring(1)) } else { $true }
        @{ href = $href; text = [string]$link.InnerText; target = $target }
    }
}

function Wait-LabEvents([int]$Milliseconds) {
    $watch = [System.Diagnostics.Stopwatch]::StartNew()
    while ($watch.ElapsedMilliseconds -lt $Milliseconds) {
        [System.Windows.Forms.Application]::DoEvents()
        Start-Sleep -Milliseconds 10
    }
}

function Invoke-LabLink([int]$Index) {
    $document = (Get-LabGuideForm).Controls[0].Document
    $page = $document.GetElementsByTagName('html')[0]
    $link = $document.Links[$Index]
    $href = Get-LabHref $link
    $link.ScrollIntoView($true)
    $before = $page.ScrollTop
    [void]$link.InvokeMember('click')
    Wait-LabEvents 300
    $near = $false
    if ($href.StartsWith('#')) {
        $after = $page.ScrollTop
        (Get-LabAnchor $document $href.Substring(1)).ScrollIntoView($true)
        $near = [Math]::Abs($page.ScrollTop - $after) -le 60 -and $after -ne $before
    }
    @{ near = $near; external = @($script:Lab.External.ToArray()) }
}

function Invoke-LabScreen($Request) {
    switch ($Request.action) {
        'menu' {
            $root = New-Object System.Windows.Forms.ToolStripMenuItem
            Update-ScreenRecordMenu $root
            $names = @(Get-LabItems $root.DropDownItems | ForEach-Object { Get-LabPlain $_.Text })
            return , $names
        }
        'displays' {
            Initialize-ScreenRecorder
            $numbers = @([ScrcpyMonitor.ScreenNative]::Displays() | ForEach-Object { [string]$_.Number })
            return , $numbers
        }
        'status' {
            $recorder = $script:ScreenRec
            if (-not $recorder) { return @{ recording = $false; paused = $false; open = $false; mode = ''; label = '' } }
            return @{ recording = [bool]$recorder.Recording; paused = [bool]$recorder.Paused; open = $null -ne $recorder.Frame
                mode = [string]$recorder.Mode; label = [string]$recorder.Label }
        }
        'open' {
            Invoke-LabLater { param($open) Open-ScreenRecorder $open.Mode $open.Target $open.Label } @{
                Mode = [string]$Request.mode; Target = [string](Get-LabValue $Request 'target' ''); Label = [string](Get-LabValue $Request 'label' '') }
        }
        default { Invoke-LabLater { param($name) Invoke-ScreenCommand $name } ([string]$Request.action) }
    }
}

function Open-LabTray {
    $opening = New-Object System.ComponentModel.CancelEventArgs
    Invoke-LabProtected $script:Tray.ContextMenuStrip 'OnOpening' @($opening)
    if (-not $opening.Cancel) { return ,$script:Tray.ContextMenuStrip.Items }
}

function Invoke-LabTray($Request) {
    if (-not (Open-LabTray)) { throw 'The tray menu does not open' }
    $items = @(Get-LabItems $script:Tray.ContextMenuStrip.Items)
    $device = Get-LabValue $Request 'device'
    if ($device) {
        $parent = $items | Where-Object { $_.DropDownItems.Count -and (Get-LabPlain $_.Text).StartsWith($device) } | Select-Object -First 1
        if (-not $parent) { throw "$device is not in the tray menu" }
        $items = @(Get-LabItems $parent.DropDownItems)
    }
    Invoke-LabPress ($items | Where-Object { (Get-LabPlain $_.Text) -eq $Request.item } | Select-Object -First 1) $Request.item
}

function Invoke-LabOperation($Request) {
    switch ($Request.op) {
        'state' { return Get-LabState }
        'select' { Select-LabRows $Request.serials; return }
        'click' { Invoke-LabPress (Get-LabButtons)[[string]$Request.button] $Request.button; return }
        'menu' { Invoke-LabPress (Get-LabPanelMenu)[[string]$Request.item] $Request.item; return }
        'tray' { Invoke-LabTray $Request; return }
        'tray_double_click' {
            Invoke-LabLater { Invoke-LabProtected $script:Tray 'OnDoubleClick' @([EventArgs]::Empty) }
            return
        }
        'double_click' {
            Select-LabRows @($Request.serial)
            Invoke-LabLater { Invoke-LabProtected $script:PanelList 'OnDoubleClick' @([EventArgs]::Empty) }
            return
        }
        'sort' {
            Invoke-LabProtected $script:PanelList 'OnColumnClick' @((New-Object System.Windows.Forms.ColumnClickEventArgs ([int]$Request.column)))
            return
        }
        'answer' { Set-LabAnswer $Request; return }
        'folder' { $script:Lab.Folder = [string]$Request.path; return }
        'free' { $script:Lab.Free = $Request.bytes; $script:DiskNextCheck = [datetime]::MinValue; return }
        'update' { $script:Lab.Release = ConvertTo-LabRelease $Request.release; return }
        'close_panel' { Invoke-LabLater { $script:Panel.Close() }; return }
        'hide_panel' { $script:Panel.Hide(); return }
        'show_panel' { Invoke-LabLater { Show-Panel }; return }
        'close_dialogs' {
            foreach ($form in @([System.Windows.Forms.Application]::OpenForms)) {
                if ($form.Visible -and -not $form.Modal -and $form.Text -in @('Scrcpy Monitor user guide', 'About Scrcpy Monitor')) { $form.Close() }
            }
            return
        }
        'links' { $links = @(Get-LabLinks); return , $links }
        'link' { return Invoke-LabLink ([int]$Request.index) }
        'end_session' {
            Invoke-LabLater {
                $handle = $script:Panel.Handle
                [void][MonitorLab.Native]::SendMessage($handle, 0x11, [IntPtr]::Zero, [IntPtr]::Zero)
                [void][MonitorLab.Native]::SendMessage($handle, 0x16, [IntPtr]1, [IntPtr]::Zero)
            }
            return
        }
        'screen' { return Invoke-LabScreen $Request }
        'block' { Invoke-LabLater { param($seconds) Start-Sleep -Milliseconds ([int]($seconds * 1000)) } ([double]$Request.seconds); return }
        'panel_handle' { return $script:Panel.Handle.ToInt64() }
    }
    throw "Unknown request $($Request.op)"
}

function Invoke-LabRequest {
    if ($script:Lab.Busy) { return }
    $path = Join-Path $script:Lab.Rpc "req-$($script:Lab.Next).json"
    if (-not [System.IO.File]::Exists($path)) { return }
    $script:Lab.Busy = $true
    try {
        $response = Join-Path $script:Lab.Rpc "res-$($script:Lab.Next)"
        try { $text = [System.IO.File]::ReadAllText($path) } catch { return }
        $request = ConvertFrom-Json $text
        $script:Lab.Next++
        try {
            $value = Invoke-LabOperation $request
            $reply = @{ ok = $true; value = $value }
        } catch {
            $reply = @{ ok = $false; error = "$_"; trace = [string]$_.ScriptStackTrace }
        }
        [System.IO.File]::WriteAllText("$response.tmp", (ConvertTo-Json $reply -Depth 9 -Compress))
        for ($i = 0; -not [System.IO.File]::Exists("$response.json"); $i++) {
            try { [System.IO.File]::Move("$response.tmp", "$response.json") } catch { if ($i -ge 20) { throw }; Start-Sleep -Milliseconds 50 }
        }
    } finally {
        $script:Lab.Busy = $false
    }
}

$script:LabTimer = New-Object System.Windows.Forms.Timer
$script:LabTimer.Interval = 40
$script:LabTimer.add_Tick({ Invoke-Safely { Invoke-LabRequest } })
$script:LabTimer.Start()
