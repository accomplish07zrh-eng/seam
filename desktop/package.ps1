# Windows x64. Run in the source checkout with NSH, Node, Bun, Python and PyInstaller installed.
param([switch]$ReuseUI)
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
$dist = Join-Path $PSScriptRoot 'dist'
$build = Join-Path $PSScriptRoot 'target'
$out = Join-Path $dist 'SeamDesktop'
python -m PyInstaller --noconfirm --onedir --windowed --exclude-module numpy --exclude-module PIL --exclude-module pydantic --exclude-module matplotlib --exclude-module IPython --exclude-module scipy --name SeamDesktop --paths . --log-level WARN --workpath $build --specpath $build --distpath $dist --icon "$dist/Seam/nsh/icon.ico" desktop/launcher.py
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
Compress-Archive -Path $out -DestinationPath "$dist/SeamDesktop-win-x64.zip" -Force
