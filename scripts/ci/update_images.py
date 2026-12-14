#!/usr/bin/env python3
"""Plan or apply main-channel Quay digest updates to tracked repository assets."""
import argparse
import json
from pathlib import Path
import re
import subprocess
import sys

import yaml

DIGEST = r'sha256:[0-9a-f]{64}'
SOURCES = {
    'praxis': 'https://github.com/redhat-et/praxis-ai',
    'maasApi': 'https://github.com/redhat-et/maas-api',
    'metering': 'https://github.com/redhat-et/pricetag-metering',
}
COMPANIONS = {
    'PRAXIS_IMAGE': 'PRAXIS_REVISION',
    'PUBLISHED_MAAS_IMAGE': 'MAAS_COMMIT',
    'PUBLISHED_METERING_IMAGE': 'METERING_COMMIT',
}


def discover(catalog):
    """Use Helm's default image repositories; other registries are out of scope."""
    try:
        data = yaml.safe_load(catalog)
    except yaml.YAMLError as error:
        raise ValueError('invalid Helm image catalog') from error
    if not isinstance(data, dict):
        raise ValueError('Helm catalog must be a mapping')
    images = {}
    for component, settings in data.items():
        image = settings.get('image', {}) if isinstance(settings, dict) else {}
        repo = image.get('repository', '') if isinstance(image, dict) else ''
        if isinstance(repo, str) and repo.startswith('quay.io/'):
            if not re.fullmatch(r'quay\.io/[a-z0-9_-]+/[a-z0-9_.-]+', repo):
                raise ValueError('unsupported Quay repository: ' + repo)
            images[component] = repo
    if not images:
        raise ValueError('no Quay images in Helm catalog')
    return images


def inspect(reference):
    result = subprocess.run(
        ['skopeo', 'inspect', '--no-creds', '--override-os', 'linux',
         '--override-arch', 'amd64', 'docker://' + reference],
        check=True, capture_output=True, text=True, timeout=120)
    return json.loads(result.stdout)


def resolve(repository):
    # Resolve the moving tag once, then read provenance at the immutable digest.
    digest = inspect(repository + ':main')['Digest']
    if not re.fullmatch(DIGEST, digest):
        raise ValueError('registry returned an invalid digest for ' + repository)
    metadata = inspect(repository + '@' + digest)
    if metadata.get('Digest') != digest:
        raise ValueError('immutable image digest mismatch for ' + repository)
    if metadata.get('Os') != 'linux' or metadata.get('Architecture') != 'amd64':
        raise ValueError('image must support linux/amd64: ' + repository)
    labels = metadata.get('Labels') or {}
    return {'digest': digest,
            'revision': labels.get('org.opencontainers.image.revision', ''),
            'source': labels.get('org.opencontainers.image.source', '')}


def yaml_pins(text, repository, digest, observed):
    """Replace scalar spans rather than reserializing YAML/comments/expressions."""
    try:
        documents = list(yaml.compose_all(text))
        anchors = [t for t in yaml.scan(text) if isinstance(t, yaml.tokens.AnchorToken)]
    except yaml.YAMLError:
        return text
    edits = []
    visited = set()

    def visit(node):
        if node is None or id(node) in visited:
            return
        visited.add(id(node))
        if isinstance(node, yaml.MappingNode):
            entries = {k.value: v for k, v in node.value if isinstance(k, yaml.ScalarNode)}
            repo = entries.get('repository')
            pin = entries.get('digest')
            if isinstance(repo, yaml.ScalarNode) and repo.value == repository and pin is None:
                observed.append('')
                if node.flow_style:
                    position = node.value[0][0].start_mark.index
                    replacement = 'digest: ' + json.dumps(digest) + ', '
                else:
                    key = next(k for k, _ in node.value if k.value == 'repository')
                    end = text.find('\n', repo.end_mark.index)
                    position = end + 1 if end != -1 else len(text)
                    prefix = '' if end != -1 else '\n'
                    replacement = prefix + ' ' * key.start_mark.column + 'digest: ' + json.dumps(digest) + '\n'
                edits.append((position, position, replacement))
            if (isinstance(repo, yaml.ScalarNode) and repo.value == repository
                    and isinstance(pin, yaml.ScalarNode)):
                if any(pin.start_mark.index <= token.start_mark.index < pin.end_mark.index for token in anchors):
                    raise ValueError('YAML anchor on image digest requires explicit independent pins: ' + repository)
                if pin.value and not re.fullmatch(DIGEST, pin.value):
                    raise ValueError('invalid existing digest for ' + repository)
                observed.append(pin.value)
                if pin.value != digest:
                    edits.append((pin.start_mark.index, pin.end_mark.index, json.dumps(digest)))
            for _, value in node.value:
                visit(value)
        elif isinstance(node, yaml.SequenceNode):
            for value in node.value:
                visit(value)
    for document in documents:
        visit(document)
    for start, end, replacement in sorted(edits, reverse=True):
        text = text[:start] + replacement + text[end:]
    try:
        list(yaml.compose_all(text))
    except yaml.YAMLError as error:
        raise ValueError('image update would produce invalid YAML') from error
    return text


def plan(root, catalog, resolver=resolve):
    repositories = discover(catalog)
    candidates = {}
    # Complete all external lookups before planning any filesystem writes.
    for component, repository in repositories.items():
        candidate = resolver(repository)
        if not re.fullmatch(DIGEST, candidate.get('digest', '')):
            raise ValueError('invalid candidate digest for ' + repository)
        if not re.fullmatch(r'[0-9a-f]{40}', candidate.get('revision', '')):
            raise ValueError('invalid candidate revision for ' + repository)
        source = candidate.get('source', '').removesuffix('.git').rstrip('/')
        if component in SOURCES and source != SOURCES[component]:
            raise ValueError('unexpected OCI source for ' + repository + ': ' + source)
        candidates[component] = candidate

    tracked = subprocess.check_output(['git', '-C', str(root), 'ls-files', '-z']).decode().split('\0')
    originals = {}
    for name in filter(None, tracked):
        if name.startswith('.github/workflows/'):
            continue  # Image updates must never modify workflow definitions.
        path = root / name
        if path.is_symlink() or not path.is_file():
            continue
        try:
            originals[name] = path.read_bytes().decode('utf-8')
        except UnicodeDecodeError:
            continue
    updated = originals.copy()
    changes, skipped = [], []
    for component, repository in repositories.items():
        candidate = candidates[component]
        digest = candidate['digest']
        # Exact repository boundaries avoid accidentally editing sibling names.
        ref = re.compile(r'(?<![\w./:@-])(?:docker://)?' + re.escape(repository) + r'(?::[\w][\w.-]*)?(?:@' + DIGEST + r')?(?![\w./:@-])')
        affected = []
        old_digests = set()
        found = False
        for name, text in list(updated.items()):
            before = text
            def replace(match):
                nonlocal found
                value = match.group()
                if '@' not in value and ':' not in value.split('/')[-1]:
                    return value  # A repository name alone is not a runtime pin.
                found = True
                if '@' in value:
                    old_digests.add(value.split('@')[1])
                return value.split('@')[0] + '@' + digest
            text = ref.sub(replace, text)
            # Helm stores repository and digest as separate YAML scalars.
            if name.endswith(('.yaml', '.yml')) and repository in text:
                observed = []
                text = yaml_pins(text, repository, digest, observed)
                if observed:
                    found = True
                    old_digests.update(pin for pin in observed if pin)
            # Inventory tables keep the digest in the cell after its repository.
            if name.endswith('.md'):
                row_pin = re.compile(r'(\|[ \t]*`?' + re.escape(repository)
                                     + r'`?[ \t]*\|[ \t]*`?)(' + DIGEST + r')')
                def replace_row(match):
                    nonlocal found
                    found = True
                    old_digests.add(match[2])
                    return match[1] + digest
                text = row_pin.sub(replace_row, text)
            if name == 'scripts/pricetag/install.py':
                for image_constant, revision_constant in COMPANIONS.items():
                    image = re.search(r'^' + image_constant + r'\s*=\s*[\'"]([^\'"\n]+)', text, re.M)
                    if image and image.group(1).split('@')[0].split(':')[0] == repository:
                        pattern = re.compile(r'(^' + revision_constant + r'\s*=\s*)([\'"])[0-9a-f]{40}\2', re.M)
                        text, count = pattern.subn(lambda m: m[1] + m[2] + candidate['revision'] + m[2], text)
                        if count != 1:
                            raise ValueError('missing or ambiguous companion ' + revision_constant)
            if text != before:
                affected.append(name)
                updated[name] = text
        if not found:
            skipped.append({'component': component, 'repository': repository,
                            'reason': 'No matching runtime definition; repository migration requires separate validation.'})
        elif affected:
            changes.append({'component': component, 'repository': repository, **candidate,
                            'previous': sorted(old_digests - {digest}), 'files': affected})
    return {name: text for name, text in updated.items() if text != originals[name]}, changes, skipped


def report(changes, skipped, base, catalog_revision):
    lines = ['## Quay image digest refresh', '',
             'Tracks the `main` tag; deployed images remain immutable digest pins.', '',
             f'- Target main commit: `{base}`',
             f'- Helm catalog commit: `{catalog_revision}`', '',
             '### Changes', '']
    for change in changes:
        lines += [f"- **{change['component']}**: `{change['repository']}`",
                  '  - Previous digests: ' + (', '.join('`' + d + '`' for d in change['previous']) or '(tag-only or revision-only update)'),
                  f"  - New digest: `{change['digest']}`",
                  f"  - Source revision: `{change['revision']}` ({change['source']})",
                  '  - Files: ' + ', '.join('`' + name + '`' for name in change['files'])]
    if not changes:
        lines += ['No matching image updates.']
    lines += ['', '### Skipped components', '']
    lines += [f"- `{s['component']}` / `{s['repository']}`: {s['reason']}" for s in skipped] or ['None.']
    lines += ['', 'Registry inspection verifies linux/amd64 availability and OCI source/revision labels. '
              'It does not establish runtime compatibility. Run the repository CI and deployment '
              'qualification before merging; no automatic merge is configured.', '']
    return '\n'.join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--catalog', required=True, type=Path)
    parser.add_argument('--catalog-revision', required=True)
    parser.add_argument('--report', required=True, type=Path)
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    root = Path(subprocess.check_output(['git', 'rev-parse', '--show-toplevel'], text=True).strip())
    if subprocess.check_output(['git', 'status', '--porcelain', '--untracked-files=no'], cwd=root):
        parser.error('tracked working tree must be clean; commit or stash tracked changes first')
    base = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=root, text=True).strip()
    files, changes, skipped = plan(root, args.catalog.read_text())
    args.report.write_text(report(changes, skipped, base, args.catalog_revision))
    if args.apply:
        for name, content in files.items():
            (root / name).write_bytes(content.encode('utf-8'))
    print(f"{'Applied' if args.apply else 'Planned'} {len(changes)} image updates in {len(files)} files; {len(skipped)} components skipped.")
    print(args.report.read_text())


if __name__ == '__main__':
    try:
        main()
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        raise SystemExit('Image refresh failed: ' + str(error)) from error
