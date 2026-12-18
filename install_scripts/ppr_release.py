#!/usr/bin/env python3

#####################################################################
# Description:  ppr_release.py
#
#               This file, 'ppr_release.py', implements building of DIST
#               image used for distribution of PathPilot Robot software
#               to Beta group customers and querying of Changelog file
#               for version data
#
# Copyright (C) 2020    Jakub Fišer  <jakub DOT fiser AT eryaf DOT com>
#
# License: BSD-3-Clause
#
######################################################################

import datetime
import subprocess
import sys
import yaml
import argparse
import types
import io
import re
import pathlib
import semver

_docker_tag_regex_string = r'^([^-]+)-(dist)-([^-]+)-([0-9]+)\.([0-9a-f]+)$'


class Version:
    changelog_path: pathlib.Path = pathlib.Path(__file__).parent.joinpath(
        'changelog'
    )

    @classmethod
    def _changelog_exists(cls) -> bool:
        return cls.changelog_path.exists()

    def __init__(self, changelog: str = None):
        if changelog is not None:
            self._changelog_path = pathlib.Path(changelog)
        if not self._changelog_exists():
            raise FileNotFoundError(
                f'File {self.changelog_path} does not exists!'
            )
        with open(self.changelog_path) as ch_f:
            self._changelog_raw: dict = yaml.safe_load(ch_f)

        versions = self._changelog_raw.get('PathPilotRobot').get('Versions')

        def _type_helper(
            attribute: str, py_type: type, py_object: object
        ) -> object:
            value = py_object.get(attribute)
            if isinstance(value, py_type):
                return value
            else:
                raise ValueError(
                    f'Changelog file {self.changelog_path} is not valid!. Attribute {attribute} is not {str(py_type)} but {type(value)}!',
                    f'{py_object}',
                )

        self._changelog: dict = {
            semver.VersionInfo.parse(_type_helper('Version', str, item)): dict(
                codename=_type_helper('Codename', str, item),
                description=_type_helper('Description', str, item),
                created_at=_type_helper('CreatedAt', datetime.datetime, item),
                changelog=_type_helper('Changelog', str, item),
                eula=_type_helper('EULA', str, item),
            )
            for item in versions
        }
        # Some version key may have been overwritten
        if len(self._changelog) != len(versions):
            raise ValueError(
                f'Changelog file {self.changelog_path} is not valid!'
            )

    def _latest_version(self) -> semver.VersionInfo:
        return max(self._changelog.keys())

    def get_version(self, version: str) -> str:
        if semver.VersionInfo.parse(version) in self._changelog.keys():
            return version
        raise ValueError(
            f'Version {version} does not exist in file {self.changelog_path}!'
        )

    @property
    def latest_version(self) -> str:
        return str(self._latest_version())

    def _get_attribute(
        self, version: semver.VersionInfo, attribute: str
    ) -> object:
        if version is None:
            raise ValueError('Version parameter cannot be None')
        if attribute is None:
            raise ValueError('Attribute parameter cannot be None')
        attributes: dict = self._changelog.get(version)
        if attribute not in attributes:
            raise ValueError(
                f'{attribute.capitalize()} for version {version} not found!'
            )
        return attributes.get(attribute)

    def _get_codename(self, version: semver.VersionInfo) -> str:
        return self._get_attribute(version, 'codename')

    def get_codename(self, version: str) -> str:
        return self._get_codename(semver.VersionInfo.parse(version))

    @property
    def latest_codename(self) -> str:
        return self._get_codename(self._latest_version())

    def _get_description(self, version: semver.VersionInfo) -> str:
        return self._get_attribute(version, 'description')

    def get_description(self, version: str) -> str:
        return self._get_description(semver.VersionInfo.parse(version))

    @property
    def latest_description(self) -> str:
        return self._get_description(self._latest_version())

    def _get_changelog(self, version: semver.VersionInfo) -> str:
        return self._get_attribute(version, 'changelog')

    def get_changelog(self, version: str) -> str:
        return self._get_changelog(semver.VersionInfo.parse(version))

    @property
    def latest_changelog(self) -> str:
        return self._get_changelog(self._latest_version())

    def _get_eula(self, version: semver.VersionInfo) -> str:
        return self._get_attribute(version, 'eula')

    def get_eula(self, version: str) -> str:
        return self._get_eula(semver.VersionInfo.parse(version))

    @property
    def latest_eula(self) -> str:
        return self._get_eula(self._latest_version())

    def _get_created_at(self, version: semver.VersionInfo) -> datetime.datetime:
        return self._get_attribute(version, 'created_at')

    def get_created_at(self, version: str) -> str:
        return self._get_created_at(
            semver.VersionInfo.parse(version)
        ).isoformat()

    @property
    def latest_created_at(self) -> str:
        return self._get_created_at(self._latest_version()).isoformat()


class Builder:
    _docker = None  # Make flake8 happy

    @property
    def _docker_client(cls):
        try:
            import importlib

            cls._docker = importlib.import_module('docker')
        except Exception:
            subprocess.check_call(
                [sys.executable, '-m', 'pip', 'install', 'docker'],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.STDOUT,
            )
            cls._docker = importlib.import_module('docker')
        if getattr(cls, '_DOC_CLI', None) is None:
            setattr(cls, '_docker_client_raw', cls._docker.from_env())
        return getattr(cls, '_docker_client_raw')

    def __init__(
        self,
        input_repository: str,
        output_repository: str,
        image_tag: str,
        version: Version = None,
        force: bool = False,
    ):
        self._input_repository = input_repository
        self._output_repository = output_repository
        self._image_tag = image_tag
        self._version = Version() if version is None else version
        self._force = force

        try:
            self._docker_client.images.get(
                f'{self._input_repository}:{self._image_tag}'
            )
        except self._docker.errors.ImageNotFound as e:
            raise ValueError(
                f'Image {self._input_repository}:{self._image_tag} does not exist!',
                e.args,
            )

    def _prepare_latest_labels(self) -> dict:
        labels: dict = {
            'com.tormach.pathpilot.robot.codename': self._version.latest_codename,
            'com.tormach.pathpilot.robot.description': self._version.latest_description,
            'com.tormach.pathpilot.robot.createdAt': self._version.latest_created_at,
            'com.tormach.pathpilot.robot.changelog': self._version.latest_changelog,
            'com.tormach.pathpilot.robot.eula': self._version.latest_eula,
        }
        if self._force:
            labels.update(
                {
                    'com.tormach.pathpilot.robot.version': self._version.latest_version,
                }
            )
        return labels

    def _prepare_dockerfile(self) -> str:
        additions: str = ""
        if self._force:
            additions = f'ENV RELEASE_VERSION="{self._version.latest_version}"'
        return (
            f'FROM {self._input_repository}:{self._image_tag}\n'
            f'ENV RELEASE_CODENAME="{self._version.latest_codename}"\n'
            f'{additions}'
        )

    def build_latest_dist_image(self) -> None:
        dockerfile: io.BytesIO = io.BytesIO(
            bytes(self._prepare_dockerfile(), 'utf-8')
        )
        labels: dict = self._prepare_latest_labels()

        self._docker_client.images.build(
            fileobj=dockerfile,
            pull=False,
            labels=labels,
            tag=f'{self._output_repository}:{self._image_tag}',
        )

        print(
            f'Docker image {self._output_repository}:{self._image_tag} successfully build!'
        )


def main(args):
    """Main entry point of the app"""

    try:
        if args.subparser_used is None:
            print('No command given')
            parser.print_help()
            sys.exit(-1)

        version: Version = Version(args.changelog_path)
        if args.subparser_used == 'build':
            _builder: Builder = Builder(
                args.origin_registry,
                args.destination_registry,
                args.tag,
                version,
                args.force_rewrite,
            )
            _builder.build_latest_dist_image()
        elif args.subparser_used == 'get':
            if args.latest_attribute:
                _property: str = getattr(
                    version,
                    f'latest_{attribute_functions.get(args.attribute)}',
                )
                print(_property)
            elif args.wanted_version:
                _function: types.MethodType = getattr(
                    version,
                    f'get_{attribute_functions.get(args.attribute)}',
                )
                print(_function(args.wanted_version))
    except ValueError as e:
        print(e)
        sys.exit(1)


def _docker_tag_type(arg_value):
    if not re.search(_docker_tag_regex_string, arg_value):
        raise argparse.ArgumentTypeError(
            f'Docker tag has to satisfy {_docker_tag_regex_string}!'
        )
    return arg_value


attribute_functions: dict = {
    'VERSION': 'version',
    'V': 'version',
    'CODENAME': 'codename',
    'C': 'codename',
    'DESCRIPTION': 'description',
    'D': 'description',
    'CREATED': 'created_at',
    'CREATED_AT': 'created_at',
    'CA': 'created_at',
    'CHANGELOG': 'changelog',
    'CH': 'changelog',
    'EULA': 'eula',
    'E': 'eula',
}

if __name__ == "__main__":
    """This is executed when run from the command line"""
    parser = argparse.ArgumentParser(
        description="Build PathPilot Robot Docker Image used for distribution to customers."
    )
    subparsers = parser.add_subparsers(
        help='Required sub-commands for version operations',
        dest='subparser_used',
    )

    parser.add_argument(
        "-c",
        "--changelog",
        action="store",
        dest="changelog_path",
        default=None,
        help="Path to PathPilot Robot Changelog file",
    )
    parser_build = subparsers.add_parser(
        'build', help='Building distribution image'
    )
    parser_build.add_argument(
        "-o",
        "--origin",
        action="store",
        dest="origin_registry",
        default="tormach/ros",
        type=str.lower,  # Uppercase letters are not supported by container registries
        help="Original registry name from which the distribution image should be created",
    )
    parser_build.add_argument(
        "-d",
        "--destination",
        action="store",
        dest="destination_registry",
        default="docker.pathpilot.com/ros_public",
        type=str.lower,  # Uppercase letters are not supported by container registries
        help="Destination registry for the distribution image",
    )
    parser_build.add_argument(
        "-f",
        "--force",
        action="store_true",
        dest="force_rewrite",
        default=False,
        help="Force rewriting for all values",
    )
    parser_build.add_argument(
        "tag",
        action="store",
        type=_docker_tag_type,
        help="Docker tag of image from which should the distribution image be created",
    )
    parser_get = subparsers.add_parser(
        'get', help='Query changelog file entry attributes'
    )
    version_group = parser_get.add_mutually_exclusive_group(required=True)
    version_group.add_argument(
        "-l",
        "--latest",
        action="store_true",
        dest="latest_attribute",
        help="Get attribute from latest version",
    )
    version_group.add_argument(
        "-v",
        "--version",
        action="store",
        type=str,
        dest="wanted_version",
        help="Specify from which version the attribute should be",
    )
    parser_get.add_argument(
        "attribute",
        action="store",
        choices=attribute_functions.keys(),
        type=str.upper,
        help="Which attribute to return",
    )
    args = parser.parse_args()

    main(args)
