# Run in a Python 3.13 environment with PyInstaller installed.
$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
$build = New-Item -ItemType Directory -Path 'build' -Force
$env:TEMP = $env:TMP = $env:PYINSTALLER_CONFIG_DIR = $build.FullName
$env:PYTHONPATH = (Resolve-Path -LiteralPath 'Save Backups').Path
$version = python -B -c "import ark_runtime; print(ark_runtime.VERSION)"
if (!$version) { throw 'Cannot determine version' }
$common = @('--noconfirm','--clean','--windowed','--noupx','--specpath','build','--log-level','WARN')
python -m PyInstaller @common --onedir --name ARKSaveManager --workpath build\work --distpath build\dist 'Save Backups\ark_save_gui.pyw'
if ($LASTEXITCODE -ne 0) { throw 'Portable build failed' }
$out = 'build\dist\ARKSaveManager'
Copy-Item -LiteralPath README.md -Destination $out
$base = python -B -c "import sys;print(sys.base_prefix)"
Copy-Item -LiteralPath (Join-Path $base 'LICENSE.txt') -Destination "$out\PYTHON-LICENSE.txt"
$license = python -B -c "import importlib.metadata as m; d=m.distribution('pyinstaller'); print(next(d.locate_file(f) for f in d.files if f.name=='COPYING.txt'))"
Copy-Item -LiteralPath $license -Destination "$out\PYINSTALLER-COPYING.txt"
python -B -c "import shutil;shutil.make_archive('build/portable','zip','build/dist','ARKSaveManager')"
if ($LASTEXITCODE -ne 0) { throw 'Archive failed' }
Copy-Item -LiteralPath 'build\portable.zip' -Destination "build\ARKSaveManager-v$version-Windows-x64.zip" -Force
$zip = (Resolve-Path -LiteralPath 'build\portable.zip').Path
python -m PyInstaller @common --onefile --name "ARKSaveManager-Setup-v$version" --workpath build\setup-work --distpath build --add-data "$zip;." 'Save Backups\ark_setup.pyw'
if ($LASTEXITCODE -ne 0) { throw 'Setup build failed' }
