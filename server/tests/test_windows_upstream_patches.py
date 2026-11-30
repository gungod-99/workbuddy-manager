"""Exercise the Windows installer's real patch step without compiling an installer."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]
BUILD = ROOT / 'windows/launcher/build.ps1'
POWERSHELL = shutil.which('powershell.exe') if os.name == 'nt' else None


def test_patch_step_precedes_binary_cache_and_packaging():
    source = BUILD.read_text(encoding='utf-8-sig')
    prepare = source.index('    Prepare-WbUpstreamSource $upstreamDir $pyRoot')
    assert source.index('$runtimeOk = $false') < prepare
    assert prepare < source.index('$upstreamSourceHash = Get-TreeHash')
    assert prepare < source.index('& $goExe build')
    assert "Copy-Item -LiteralPath (Join-Path $repoRoot 'dev\\apply_upstream_patches.py')" in source
    assert "Copy-Tree (Join-Path $repoRoot 'dev\\upstream-patches')" in source


@pytest.fixture
def windows_patch_step(tmp_path):
    if not POWERSHELL:
        pytest.skip('Requires Windows PowerShell to execute the installer build helper')
    repository = tmp_path / 'fork with spaces'
    for relative in ('dev/apply_upstream_patches.py', 'deploy/wb/prepare_source.py'):
        target = repository / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / relative, target)
    patches = repository / 'dev/upstream-patches'
    patches.mkdir()
    patch = patches / '0072-wb-logical-account-groups.patch'
    patch.write_text('diff --git a/feature.txt b/feature.txt\n'
                     '--- a/feature.txt\n+++ b/feature.txt\n'
                     '@@ -1 +1 @@\n-before\n+signed WB groups\n', encoding='utf-8', newline='\n')
    upstream = tmp_path / 'source with spaces'
    upstream.mkdir()
    (upstream / 'go.mod').write_text('module test\n', encoding='utf-8', newline='\n')
    (upstream / 'docker-compose.yml').write_text('services: {}\n', encoding='utf-8', newline='\n')
    (upstream / 'feature.txt').write_text('before\n', encoding='utf-8', newline='\n')
    (upstream / '.upstream-id').write_text('old\n', encoding='utf-8', newline='\n')
    driver = tmp_path / 'invoke-build-helper.ps1'
    driver.write_text("""param($BuildFile, $Repository, $Source, $PythonRoot)
$ErrorActionPreference = 'Stop'
$tokens = $null; $errors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile($BuildFile, [ref]$tokens, [ref]$errors)
if ($errors.Count) { throw ('PowerShell parse failed: ' + ($errors | Out-String)) }
$repoRoot = $Repository
$runtimeCachePython = Join-Path $Repository 'absent-runtime-cache'
function Find-LocalUvPython { return $null }
$helpers = $ast.FindAll({param($node) $node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -in @('Find-BuildPython', 'Prepare-WbUpstreamSource')}, $true)
if ($helpers.Count -ne 2) { throw 'Installer source patch helpers are missing' }
foreach ($helper in $helpers) { Invoke-Expression $helper.Extent.Text }
Prepare-WbUpstreamSource $Source $PythonRoot
""", encoding='utf-8-sig', newline='\r\n')

    def run():
        return subprocess.run([POWERSHELL, '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass',
                               '-File', str(driver), str(BUILD), str(repository), str(upstream),
                               str(Path(sys.executable).parent)], capture_output=True, timeout=60)

    return upstream, run


def test_windows_real_patch_step_updates_source_and_is_idempotent(windows_patch_step):
    upstream, run = windows_patch_step
    first = run()
    assert first.returncode == 0, first.stdout + first.stderr
    assert (upstream / 'feature.txt').read_text() == 'signed WB groups\n'
    manifest = json.loads((upstream / '.wb2a-patches.json').read_text())
    assert list(manifest) == ['0072-wb-logical-account-groups.patch']
    identifier = (upstream / '.upstream-id').read_text().strip()
    assert len(identifier) == 64 and identifier != 'old'
    second = run()
    assert second.returncode == 0, second.stdout + second.stderr
    assert (upstream / '.upstream-id').read_text().strip() == identifier


def test_windows_real_patch_failure_stops_before_source_identifier(windows_patch_step):
    upstream, run = windows_patch_step
    (upstream / 'feature.txt').write_text('incompatible upstream\n', encoding='utf-8')
    result = run()
    assert result.returncode != 0, result.stdout
    assert (upstream / '.upstream-id').read_text().strip() == 'old'
    assert not (upstream / '.wb2a-patches.json').exists()
