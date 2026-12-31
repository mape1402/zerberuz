"""Pack shipping outputs and exercise isolated analyzer and public contracts consumers."""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import xml.etree.ElementTree as ET
import zipfile

from verify import ROOT, version_arguments
from verify_contracts_package import qualify as qualify_contracts


def main():
    version = version_arguments()
    if not version:
        raise ValueError('An explicit verification version is required.')
    output = ROOT / 'artifacts/analyzer-package'
    output.mkdir(parents=True, exist_ok=False)
    feed = output / 'feed'
    feed.mkdir()
    environment = dict(os.environ)

    def run(command, directory, name, expected_failure=False):
        result = subprocess.run(command, cwd=directory, env=environment, capture_output=True, text=True)
        text = result.stdout + result.stderr
        (output / (name + '.log')).write_text(text)
        if not expected_failure:
            result.check_returncode()
        return result, text

    inventory = json.loads((ROOT / 'eng/package-inventory.json').read_text())
    for package in inventory['packages']:
        run(['dotnet', 'pack', package['project'], '--no-build', '--no-restore',
             '-c', 'Release', '--output', str(feed), *version], ROOT, 'pack-' + package['id'])

    archives = [path for path in feed.glob('*.nupkg') if not path.name.endswith('.symbols.nupkg')]
    actual = {}
    for path in archives:
        with zipfile.ZipFile(path) as archive:
            nuspec = [name for name in archive.namelist() if name.endswith('.nuspec')]
            if len(nuspec) != 1:
                raise ValueError('Exactly one package identity is required.')
            metadata = ET.fromstring(archive.read(nuspec[0])).find('{*}metadata')
            identity = metadata.findtext('{*}id')
            if identity in actual:
                raise ValueError('Duplicate package output.')
            actual[identity] = (path, metadata.findtext('{*}version'))
    if set(actual) != {package['id'] for package in inventory['packages']}:
        raise ValueError('Packaged outputs differ from the explicit source inventory.')

    analyzer, package_version = actual['Zerberuz.Analyzers']
    if any(value[1] != package_version for value in actual.values()):
        raise ValueError('All verification packages must share the explicit build version.')
    prefix = 'analyzers/dotnet/cs/'
    required = {prefix + name + '.dll' for name in (
        'Zerberuz.Analyzers', 'Zerberuz.Analyzers.Core', 'Zerberuz.Analyzers.Configuration',
        'Zerberuz.Analyzers.Rules', 'System.Text.Json')}
    with zipfile.ZipFile(analyzer) as archive:
        names = set(archive.namelist())
        if not required <= names or any(name.startswith('lib/') for name in names):
            raise ValueError('The complete analyzer load closure must use the analyzer asset path.')
        if any(Path(name).name.startswith(('Microsoft.CodeAnalysis', 'System.Collections.Immutable',
                                           'System.Reflection.Metadata')) for name in names):
            raise ValueError('Compiler-host assemblies must not be shipped by this analyzer.')
    symbols = feed / f'Zerberuz.Analyzers.{package_version}.snupkg'
    with zipfile.ZipFile(symbols) as archive:
        if prefix + 'Zerberuz.Analyzers.pdb' not in archive.namelist():
            raise ValueError('The existing portable symbol output is required.')

    with tempfile.TemporaryDirectory(prefix='zerberuz-package-consumer-') as temporary:
        consumer = Path(temporary)
        environment['NUGET_PACKAGES'] = str(output / 'packages')
        (consumer / 'Consumer.csproj').write_text(f'''<Project Sdk="Microsoft.NET.Sdk">
  <PropertyGroup><TargetFramework>net8.0</TargetFramework><IsPackable>false</IsPackable>
    <WarningsAsErrors>AD0001;CS8032;CS9057;CS8784;CS8785</WarningsAsErrors>
  </PropertyGroup>
  <ItemGroup><PackageReference Include="Zerberuz.Analyzers" Version="[{package_version}]" />
    <AdditionalFiles Include="rules-cache.json" /></ItemGroup>
</Project>''')
        (consumer / 'NuGet.Config').write_text(f'''<configuration>
  <packageSources><clear/><add key="local" value="{feed.as_posix()}" />
    <add key="nuget" value="https://api.nuget.org/v3/index.json" /></packageSources>
  <packageSourceMapping>
    <packageSource key="local"><package pattern="Zerberuz.Analyzers" /></packageSource>
    <packageSource key="nuget"><package pattern="*" /></packageSource>
  </packageSourceMapping>
  <auditSources><clear/><add key="nuget" value="https://api.nuget.org/v3/index.json" /></auditSources>
</configuration>''')
        (consumer / '.editorconfig').write_text('root = true\n[*.cs]\ndotnet_diagnostic.ZBZ001.severity = error\n')
        (consumer / 'rules-cache.json').write_text(json.dumps({
            'schemaVersion': '1.0', 'rulesVersion': '2026.08.11', 'profile': 'backend',
            'rules': [{'id': 'ZBZ001', 'type': 'naming', 'title': 'Interfaces start with I',
                       'severity': 'warning', 'target': {'symbolKind': 'interface'},
                       'condition': {'mustStartWith': 'I', 'mustMatch': '^I[A-Z].*'},
                       'message': "Interface '{symbolName}' must start with 'I'."}],
            'help': [{'diagnosticId': 'ZBZ001', 'title': 'Interfaces start with I'}]}))
        source = consumer / 'Contract.cs'
        source.write_text('public interface Repository { }\n')
        audit = ['-p:NuGetAudit=true', '-p:NuGetAuditMode=all', '-p:NuGetAuditLevel=low',
                 '-warnaserror:NU1900,NU1901,NU1902,NU1903,NU1904,NU1905']
        run(['dotnet', 'restore', '--use-lock-file', *audit], consumer, 'consumer-restore')
        run(['dotnet', 'restore', '--locked-mode', *audit], consumer, 'consumer-locked-restore')
        build = ['dotnet', 'build', '--no-restore', '--no-incremental', '-c', 'Release']
        result, text = run(build, consumer, 'consumer-invalid', expected_failure=True)
        errors = set(re.findall(r'\berror ([A-Z]+\d+):', text))
        if result.returncode == 0 or errors != {'ZBZ001'}:
            raise ValueError('The installed analyzer must reject only the known naming violation.')
        source.write_text('public interface IRepository { }\n')
        run(build, consumer, 'consumer-valid')
        retained = output / 'consumer'
        retained.mkdir()
        for name in ('Consumer.csproj', 'Contract.cs', '.editorconfig', 'rules-cache.json',
                     'NuGet.Config', 'packages.lock.json'):
            shutil.copyfile(consumer / name, retained / name)
        shutil.copyfile(consumer / 'obj/project.assets.json', retained / 'project.assets.json')

    contracts = qualify_contracts(feed, package_version, output / 'contracts-consumers')
    summary = {'packageVersion': package_version, 'packages': sorted(actual),
               'consumerFrameworks': ['net8.0'], 'expectedDiagnostic': 'ZBZ001',
               'validConsumerBuild': True, 'lockedRestore': True,
               'analyzerSha256': hashlib.sha256(analyzer.read_bytes()).hexdigest(),
               'requiredAnalyzerAssets': sorted(required), 'symbols': symbols.name,
               'contractsConsumers': contracts}
    (output / 'summary.json').write_text(json.dumps(summary, indent=2) + '\n')
    print(json.dumps(summary))


if __name__ == '__main__':
    main()
