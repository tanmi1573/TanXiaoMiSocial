param([string]$DistPath = 'dist')

$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
$python = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $python)) {
    py -3.12 -m venv .venv
    if ($LASTEXITCODE) { throw 'Could not create the Python virtual environment.' }
}
$product = (& $python -c "from branding import APP_SLUG; print(APP_SLUG)").Trim()
if ($LASTEXITCODE -or -not $product) { throw 'Could not read the executable name.' }
& $python -m pip install -r requirements-build.txt
if ($LASTEXITCODE) { throw 'Could not install the project dependencies.' }
$exeIcon = Join-Path $PSScriptRoot 'assets\app-icon.ico'
$assetsDir = Join-Path $PSScriptRoot 'assets'
& $python -m PyInstaller --noconfirm --windowed --onedir --name $product --specpath build --distpath $DistPath `
    --icon $exeIcon --add-data "${assetsDir}:assets" `
    --collect-submodules winrt `
    --hidden-import comtypes.stream --hidden-import comtypes.persist --hidden-import comtypes.typeinfo `
    --hidden-import pythoncom --hidden-import win32timezone main.py
if ($LASTEXITCODE) { throw 'Could not build the Windows application.' }
$portable = Join-Path $DistPath $product
Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'README.md') -Destination $portable
Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'examples') -Destination $portable -Recurse
$archive = Join-Path $DistPath "$product-portable-x64.zip"
Compress-Archive -LiteralPath $portable -DestinationPath $archive -Force
