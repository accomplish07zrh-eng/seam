# Windows x64. Run in the source checkout with NSH, Node, Bun, Python and PyInstaller installed.
param([switch]$ReuseUI, [string]$WebView2Loader = "$env:ProgramFiles/Microsoft Office/root/Office16/WebView2Loader.dll")
$ErrorActionPreference = 'Stop'
Set-Location (Split-Path $PSScriptRoot)
function Assert-BuildSuccess {
    if ($LASTEXITCODE -ne 0) { throw "Build failed with code $LASTEXITCODE" }
}
if (-not $ReuseUI) {
    Push-Location host-node
    try { bun install --frozen-lockfile; Assert-BuildSuccess } finally { Pop-Location }
    nsh check desktop
    Assert-BuildSuccess
    nsh package desktop --target windows -o desktop/dist
    Assert-BuildSuccess
}
# NSH's prebuilt runner loads this DLL by name and does not ship it. Without it the Pirten page cannot open.
if ((Get-AuthenticodeSignature -LiteralPath $WebView2Loader).SignerCertificate.Subject -notlike 'CN=Microsoft Corporation,*') {
    throw "Pass -WebView2Loader with Microsoft's x64 WebView2Loader.dll (NuGet: Microsoft.Web.WebView2)"
}
Copy-Item -LiteralPath $WebView2Loader -Destination 'desktop/dist/Seam' -Force
$dist = Join-Path $PSScriptRoot 'dist'
$build = Join-Path $PSScriptRoot 'target'
$out = Join-Path $dist 'SeamDesktop'
python -m PyInstaller --noconfirm --log-level WARN --workpath $build --distpath $dist desktop/portable.spec
Assert-BuildSuccess
New-Item -ItemType Directory -Path "$out/desktop/dist","$out/host-node/node_modules/@lydell","$out/host-node/node_modules/@xterm" -Force | Out-Null
Copy-Item -LiteralPath "$dist/Seam" -Destination "$out/desktop/dist" -Recurse -Exclude '*.map','bundle.js'
$node = (Get-Command node.exe).Source
Copy-Item -LiteralPath $node -Destination $out
Copy-Item -LiteralPath (Join-Path (Split-Path $node) 'LICENSE') -Destination "$out/Node-LICENSE.txt"
Copy-Item -LiteralPath host-node/desktop.mjs -Destination "$out/host-node"
foreach ($module in '@lydell/node-pty','@lydell/node-pty-win32-x64','@xterm/headless','@xterm/addon-serialize') {
    Copy-Item -LiteralPath "host-node/node_modules/$module" -Destination "$out/host-node/node_modules/$module" -Recurse -Exclude '*.pdb','*.map'
}
$nshRoot = Split-Path (Split-Path (Get-Command nsh.exe).Source)
Copy-Item -LiteralPath "$nshRoot/LICENSE-APACHE" -Destination "$out/NSH-LICENSE.txt"
Copy-Item -LiteralPath desktop/README.md -Destination "$out/README.md"
Copy-Item -LiteralPath desktop/shared-control.md -Destination "$out/shared-control.md"
Compress-Archive -Path $out -DestinationPath "$dist/SeamDesktop-win-x64.zip" -Force
