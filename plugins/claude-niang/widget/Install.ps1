param([switch]$CheckOnly)
# Claude 娘安装：在当前文件夹登记挂件（不需要管理员权限）。
# 每次运行都会把过程写进同一文件夹的 install-log.txt，方便排查。
$ErrorActionPreference='Stop'
$appDir=$PSScriptRoot
$script:installLog=New-Object 'System.Collections.Generic.List[string]'
function Say([string]$Text,[string]$Color='Gray'){Write-Host $Text -ForegroundColor $Color;$script:installLog.Add($Text)}
function Note([string]$Text){$script:installLog.Add($Text)}
function Save-InstallLog {
  try{[IO.File]::WriteAllText((Join-Path $appDir 'install-log.txt'),($script:installLog-join "`r`n"),[Text.UTF8Encoding]::new($true))}catch{}
}
$exitCode=0
try{
  Note ('时间：'+[DateTime]::Now.ToString('yyyy-MM-dd HH:mm:ss zzz',[Globalization.CultureInfo]::InvariantCulture))
  try{
    $identity=[Security.Principal.WindowsIdentity]::GetCurrent()
    Note ('账户：'+$identity.Name+'  SID：'+$identity.User.Value+'  USERDOMAIN='+$env:USERDOMAIN+'  USERNAME='+$env:USERNAME)
    $identity.Dispose()
  }catch{Note ('账户信息读取失败：'+$_.Exception.Message)}
  Note ('系统：'+[Environment]::OSVersion.VersionString+'  PowerShell '+$PSVersionTable.PSVersion+'  .NET '+[Environment]::Version)
  # Files extracted from a ZIP downloaded from the internet carry a "from the
  # internet" mark. Clear the mark on this package's own files only.
  $packageRoot=Split-Path $appDir -Parent
  $packaged=@(Get-ChildItem -LiteralPath $appDir -Recurse -File -ErrorAction SilentlyContinue)+@(Get-ChildItem -LiteralPath $packageRoot -Filter '*.cmd' -File -ErrorAction SilentlyContinue)
  foreach($file in $packaged){try{Unblock-File -LiteralPath $file.FullName -ErrorAction Stop}catch{}}
  . (Join-Path $appDir 'runtime\common.ps1')
  . (Join-Path $appDir 'runtime\supervisor-task.ps1')
  . (Join-Path $appDir 'runtime\install-preflight.ps1')
  Say '== Claude 娘挂件 安装 ==' 'Yellow'
  $config=Get-WidgetInstallPreflight -SourceDir $appDir -AppDir $appDir
  Say ('程序位置：'+$config.appDir)
  Say ('数据位置：'+(Split-Path $config.dataDir -Parent))
  Say ('Node.js：'+$config.nodeVersion+'  '+$config.nodePath)
  $claude=@(Find-WidgetClaudeDesktop)
  if($claude.Count){Say ('Claude 桌面端：已找到')}else{Say 'Claude 桌面端：暂未找到（装好或打开 Claude 后挂件会自动出现）' 'DarkYellow'}
  Note ('Claude 路径：'+($claude-join '; '))
  if($CheckOnly){[pscustomobject]@{ok=$true;appDir=$appDir;dataDir=$config.dataDir;node=$config.nodePath;claude=$claude}|ConvertTo-Json;return}

  $null=New-Item -ItemType Directory -Path $config.dataDir -Force
  Stop-WidgetSupervisorTask -AppDir $appDir -Configuration ([pscustomobject]$config)
  Stop-WidgetGui -AppDir $appDir -DataDir $config.dataDir
  Write-WidgetSupervisorJson (Join-Path $appDir 'installation.json') $config
  Set-WidgetStartupShortcut $config.startupShortcut $appDir
  Note ('启动文件夹快捷方式：'+$config.startupShortcut)
  $task=Register-WidgetSupervisorTask -AppDir $appDir
  $launch=Resolve-WidgetSupervisorLaunch $appDir
  Note ('启动方式：'+$launch.Kind+'  '+$launch.Execute)
  if($launch.Kind-eq 'headless'){Say '系统不允许运行本地编译的启动程序，已改用 Windows 自带的 conhost 隐藏启动（不影响使用）。' 'DarkYellow';Note ('原因：'+$launch.Reason)}
  foreach($line in @($task.TaskErrors)){Note ('计划任务尝试：'+$line)}
  if($task.TaskRegistered){
    Say ('已登记开机自动启动：'+$task.TaskName) 'Green'
    Note ('计划任务方式：'+$task.TaskMethod)
  }else{
    Say '计划任务登记没有成功，已改用「启动」文件夹开机自启（不影响使用）。' 'DarkYellow'
    Say ('原因：'+@($task.TaskErrors)[0]) 'DarkGray'
  }
  Say ''
  Say '安装完成！打开 Claude 桌面端主窗口，右下角就会出现 Claude 娘。' 'Green'
  Say '· 点角色看一句台词，再点收起；右键角色打开设置。'
  Say '· 换成你自己的形象：右键角色 → 更换形象 → 添加形象。'
  Say ''
  Save-InstallLog
}catch{
  Say ''
  Say ('安装没有完成：'+$_.Exception.Message) 'Red'
  Note ('详细错误：'+$_.Exception.ToString())
  Note ('位置：'+$_.InvocationInfo.PositionMessage)
  Say ('详细记录已保存到：'+(Join-Path $appDir 'install-log.txt')) 'DarkGray'
  $exitCode=1
}finally{
  Save-InstallLog
}
exit $exitCode
