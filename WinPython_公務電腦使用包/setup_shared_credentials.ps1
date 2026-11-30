#Requires -Version 5.1
#Requires -PSEdition Desktop
#Requires -RunAsAdministrator
$ErrorActionPreference = 'Stop'
$folder = Join-Path (Split-Path -Parent $PSScriptRoot) 'local_data\DutyAutomation'
$folder = [IO.Path]::GetFullPath($folder)
$drive = [IO.DriveInfo]::new([IO.Path]::GetPathRoot($folder))
if ($drive.DriveType -ne [IO.DriveType]::Fixed -or $drive.DriveFormat -ne 'NTFS') {
    throw 'Shared credentials require a local fixed NTFS drive.'
}

$parent = [IO.DirectoryInfo]::new($folder)
while ($null -ne $parent) {
    if ($parent.Exists -and ($parent.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        throw 'The credential directory cannot be under a junction or symbolic link.'
    }
    $parent = $parent.Parent
}

$interactive = [Security.Principal.SecurityIdentifier]::new('S-1-5-4')
$admins = [Security.Principal.SecurityIdentifier]::new('S-1-5-32-544')
$system = [Security.Principal.SecurityIdentifier]::new('S-1-5-18')
$inherit = [Security.AccessControl.InheritanceFlags]'ContainerInherit, ObjectInherit'
$allow = [Security.AccessControl.AccessControlType]::Allow
$propagation = [Security.AccessControl.PropagationFlags]::None

$acl = [Security.AccessControl.DirectorySecurity]::new()
$acl.SetAccessRuleProtection($true, $false)
$acl.SetOwner($admins)
foreach ($sid in @($admins, $system)) {
    $acl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new(
        $sid, [Security.AccessControl.FileSystemRights]::FullControl, $inherit, $propagation, $allow))
}
$acl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new(
    $interactive, [Security.AccessControl.FileSystemRights]::Modify, $inherit,
    [Security.AccessControl.PropagationFlags]::InheritOnly, $allow))
$acl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new(
    $interactive, [Security.AccessControl.FileSystemRights]'ReadAndExecute, Write',
    [Security.AccessControl.InheritanceFlags]::None, $propagation, $allow))

if (![IO.Directory]::Exists($folder)) {
    [IO.Directory]::CreateDirectory((Split-Path -Parent $folder)) | Out-Null
    [IO.Directory]::CreateDirectory($folder, $acl) | Out-Null
}
$actual = Get-Acl -LiteralPath $folder
$sections = [Security.AccessControl.AccessControlSections]'Access, Owner'
if ($actual.GetSecurityDescriptorSddlForm($sections) -ne $acl.GetSecurityDescriptorSddlForm($sections)) {
    throw 'The existing shared folder has different permissions. Review them before granting access.'
}

Write-Output "Shared credentials directory: $folder"
