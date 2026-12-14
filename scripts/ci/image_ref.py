#!/usr/bin/env python3
"""Read a literal immutable installer image pin or source revision without importing the installer."""
import argparse
import ast
from pathlib import Path
import re

CONSTANTS = ('PRAXIS_IMAGE', 'PUBLISHED_MAAS_IMAGE', 'PUBLISHED_METERING_IMAGE')
REVISIONS = ('MAAS_COMMIT', 'METERING_COMMIT', 'SOURCE_METERING_COMMIT')
INSTALLER = Path(__file__).resolve().parents[1] / 'pricetag/install.py'


def literal_assignment(path, name):
    try:
        tree = ast.parse(path.read_text(), filename=str(path))
    except SyntaxError as error:
        raise ValueError('invalid installer source') from error
    values = []
    for node in tree.body:
        targets = node.targets if isinstance(node, ast.Assign) else [node.target] if isinstance(node, ast.AnnAssign) else []
        if any(isinstance(target, ast.Name) and target.id == name for target in targets):
            values.append(node.value)
    if len(values) != 1 or not isinstance(values[0], ast.Constant) or not isinstance(values[0].value, str):
        raise ValueError(name + ' must have one literal string assignment')
    return values[0].value


def read_image(path, name):
    if name not in CONSTANTS:
        raise ValueError('unsupported image constant: ' + name)
    image = literal_assignment(path, name)
    if not re.fullmatch(r'[a-z0-9][a-z0-9.:-]*/[a-z0-9_./-]+@sha256:[0-9a-f]{64}', image):
        raise ValueError(name + ' must be an immutable image digest reference')
    return image


def read_revision(path, name):
    if name not in REVISIONS:
        raise ValueError('unsupported revision constant: ' + name)
    revision = literal_assignment(path, name)
    if not re.fullmatch(r'[0-9a-f]{40}', revision):
        raise ValueError(name + ' must be a full lowercase Git commit SHA')
    return revision


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('name', choices=CONSTANTS + REVISIONS)
    args = parser.parse_args()
    try:
        if args.name in REVISIONS:
            print(read_revision(INSTALLER, args.name))
        else:
            print(read_image(INSTALLER, args.name))
    except (OSError, ValueError) as error:
        parser.error(str(error))


if __name__ == '__main__':
    main()
