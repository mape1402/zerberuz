"""Exercise public Rules-bearing contracts from the actual shipping NuGet archives."""
import base64
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import xml.etree.ElementTree as ET
import zipfile


def qualify(feed, version, output):
    """Retain fresh Contracts/Server runtime and locked-restore evidence on net8/net10."""
    feed = Path(feed).resolve()
    output = Path(output).resolve()
    output.mkdir(parents=True, exist_ok=False)
    contracts = feed / f'Zerberuz.Server.Contracts.{version}.nupkg'
    with zipfile.ZipFile(contracts) as archive:
        required = 'lib/netstandard2.0/Zerberuz.Analyzers.Rules.dll'
        if required not in archive.namelist() or not archive.read(required).startswith(b'MZ'):
            raise ValueError('Contracts must carry the actual non-shipping Rules assembly.')
        metadata = ET.fromstring(archive.read(next(n for n in archive.namelist() if n.endswith('.nuspec'))))
        dependencies = metadata.findall('.//{*}dependency')
        if any(p.attrib['id'].casefold() == 'zerberuz.analyzers.rules' for p in dependencies):
            raise ValueError('Contracts cannot depend on the nonexistent Rules NuGet package.')
        rules_digest = hashlib.sha256(archive.read(required)).hexdigest()

    program = '''using Zerberuz.Analyzers.Rules;
using Zerberuz.Server.Contracts;
var profile = new RuleProfileResponse { RuleSet = new RuleSetDefinition {
    Profile = "package-consumer", Rules = new List<RuleDefinition> {
        new RuleDefinition { Id = "ZBZ001", Title = "Public packaged rule" } } } };
var help = new DiagnosticHelpResponse { Help = new DiagnosticHelpDefinition {
    DiagnosticId = profile.RuleSet.Rules.Single().Id, Markdown = "Packaged help" } };
if (help.Help.DiagnosticId != "ZBZ001" || profile.RuleSet.Profile != "package-consumer")
    throw new InvalidOperationException("Rules-bearing contract round-trip failed.");
Console.WriteLine("contracts-ok");
'''
    server_program = '''var store = new Zerberuz.Server.Profiles.InMemoryProfileRuleStore();
var profiles = await store.GetProfilesAsync();
var name = profiles.First();
var versions = await store.GetVersionsAsync(name);
var rules = await store.GetRuleSetAsync(name, versions.First());
if (rules is null || rules.Rules.Count == 0 || rules.Profile != name)
    throw new InvalidOperationException("Packaged server Rules graph failed.");
Console.WriteLine("server-ok");
'''
    outcomes = []
    for framework in ('net8.0', 'net10.0'):
        for label, identity in (('contracts', 'Zerberuz.Server.Contracts'), ('server', 'Zerberuz.Server')):
            retained = output / framework / label
            retained.mkdir(parents=True)
            with tempfile.TemporaryDirectory(prefix='zerberuz-contracts-consumer-') as temporary:
                consumer = Path(temporary)
                env = {k: v for k, v in os.environ.items()
                       if k not in ('GH_TOKEN', 'GITHUB_TOKEN', 'NUGET_API_KEY', 'PACKAGE_READ_TOKEN')
                       and not k.casefold().startswith('nugetpackagesourcecredentials_')}
                env.update(NUGET_PACKAGES=str(consumer / 'packages'), DOTNET_CLI_HOME=str(consumer / 'home'))
                project = ET.Element('Project', Sdk='Microsoft.NET.Sdk')
                props = ET.SubElement(project, 'PropertyGroup')
                for key, value in (('TargetFramework', framework), ('OutputType', 'Exe'),
                                   ('ImplicitUsings', 'enable'), ('Nullable', 'enable')):
                    ET.SubElement(props, key).text = value
                group = ET.SubElement(project, 'ItemGroup')
                ET.SubElement(group, 'PackageReference', Include=identity, Version=f'[{version}]')
                if label == 'server':
                    ET.SubElement(group, 'FrameworkReference', Include='Microsoft.AspNetCore.App')
                ET.ElementTree(project).write(consumer / 'Consumer.csproj', encoding='utf-8', xml_declaration=True)
                (consumer / 'Program.cs').write_text(program + (server_program if label == 'server' else ''))
                config = ET.Element('configuration')
                sources = ET.SubElement(config, 'packageSources')
                ET.SubElement(sources, 'clear')
                ET.SubElement(sources, 'add', key='qualified', value=str(feed))
                ET.SubElement(sources, 'add', key='nuget', value='https://api.nuget.org/v3/index.json')
                mapping = ET.SubElement(config, 'packageSourceMapping')
                ET.SubElement(ET.SubElement(mapping, 'packageSource', key='qualified'), 'package', pattern='Zerberuz.*')
                ET.SubElement(ET.SubElement(mapping, 'packageSource', key='nuget'), 'package', pattern='*')
                ET.ElementTree(config).write(consumer / 'NuGet.Config', encoding='utf-8', xml_declaration=True)
                audit = ['-p:NuGetAudit=true', '-p:NuGetAuditMode=all', '-p:NuGetAuditLevel=low',
                         '-warnaserror:NU1900,NU1901,NU1902,NU1903,NU1904,NU1905']
                commands = (
                    ('restore', ['dotnet', 'restore', '--use-lock-file', '--no-http-cache', *audit]),
                    ('build', ['dotnet', 'build', '--no-restore', '-c', 'Release', '--warnaserror']),
                    ('run', ['dotnet', 'run', '--no-build', '--no-restore', '-c', 'Release']),
                    ('locked-restore', ['dotnet', 'restore', '--locked-mode', '--no-http-cache', *audit]),
                )
                for stage, command in commands:
                    result = subprocess.run(command, cwd=consumer, env=env, capture_output=True, text=True)
                    text = result.stdout + result.stderr
                    (retained / f'{stage}.log').write_text(text)
                    result.check_returncode()
                    if stage == 'run' and (f'{label}-ok' not in text or 'contracts-ok' not in text):
                        raise ValueError('Packaged public contract runtime checks did not execute.')
                lock = json.loads((consumer / 'packages.lock.json').read_text())
                libraries = lock['dependencies'][framework]
                if any(name.casefold() == 'zerberuz.analyzers.rules' for name in libraries):
                    raise ValueError('The consumer resolved a Rules package instead of the bundled assembly.')
                owned = [name for name in libraries if name.casefold().startswith('zerberuz.')]
                expected = {'Zerberuz.Server.Contracts'} | ({'Zerberuz.Server'} if label == 'server' else set())
                if set(owned) != expected:
                    raise ValueError('The consumer resolved an unexpected owned package graph.')
                for name in owned:
                    package = feed / f'{name}.{version}.nupkg'
                    record = libraries[name]
                    if record['resolved'] != version or record['contentHash'] != base64.b64encode(hashlib.sha512(package.read_bytes()).digest()).decode():
                        raise ValueError('Consumer lock does not match the exact packed archive bytes.')
                for name in ('Consumer.csproj', 'Program.cs', 'NuGet.Config', 'packages.lock.json'):
                    shutil.copyfile(consumer / name, retained / name)
                shutil.copyfile(consumer / 'obj/project.assets.json', retained / 'project.assets.json')
                outcomes.append({'framework': framework, 'consumer': label, 'packages': sorted(owned),
                                 'runtimePassed': True, 'lockedRestore': True})
    summary = {'packageVersion': version, 'bundledRulesSha256': rules_digest, 'consumers': outcomes,
               'newShippingPackageIds': [], 'nonexistentRulesDependency': False}
    (output / 'summary.json').write_text(json.dumps(summary, indent=2) + '\n')
    return summary
