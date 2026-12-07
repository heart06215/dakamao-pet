# SPDX-License-Identifier: CC-BY-NC-SA-4.0
param(
    [Parameter(Mandatory)][string]$Executable,
    [Parameter(Mandatory)][string]$Pack
)

$ErrorActionPreference = 'Stop'
$exePath = (Resolve-Path -LiteralPath $Executable).Path
$packPath = (Resolve-Path -LiteralPath $Pack).Path
$footer = [Text.Encoding]::ASCII.GetBytes('DKMPEND1')
$inputStream = [IO.File]::OpenRead($packPath)
try {
    $header = [byte[]]::new(8)
    if ($inputStream.Read($header, 0, $header.Length) -ne $header.Length `
        -or [Text.Encoding]::ASCII.GetString($header) -ne 'DKMPAK01') {
        throw 'PetMod.pak 文件头无效。'
    }
    $inputStream.Position = 0
    $outputStream = [IO.File]::Open($exePath, [IO.FileMode]::Open, [IO.FileAccess]::ReadWrite)
    try {
        $outputStream.Position = $outputStream.Length - 16
        if ($outputStream.Read($header, 0, $header.Length) -eq $header.Length `
            -and [Text.Encoding]::ASCII.GetString($header) -eq 'DKMPEND1') {
            throw 'EXE 已包含 PetMod.pak。'
        }
        $outputStream.Position = $outputStream.Length
        $inputStream.CopyTo($outputStream, 1MB)
        $length = [BitConverter]::GetBytes($inputStream.Length)
        $outputStream.Write($footer, 0, $footer.Length)
        $outputStream.Write($length, 0, $length.Length)
    } finally {
        $outputStream.Dispose()
    }
} finally {
    $inputStream.Dispose()
}
