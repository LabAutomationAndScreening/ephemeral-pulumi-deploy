import configparser
import os
import tempfile
from collections.abc import Generator
from collections.abc import Mapping
from contextlib import contextmanager
from pathlib import Path

import boto3
from botocore.credentials import AssumeRoleWithWebIdentityProvider
from botocore.credentials import ContainerProvider
from botocore.credentials import EnvProvider
from botocore.credentials import InstanceMetadataProvider
from botocore.exceptions import NoCredentialsError

_ROLE_SESSION_NAME = "pulumi"


class UnsupportedCallerCredentialsError(Exception):
    def __init__(self, *, method: str):
        super().__init__(
            f"The AWS credentials in use come from '{method}', which a generated role profile can't refer to. Sign in through a named AWS profile or the AWS_ACCESS_KEY_ID environment variables instead."
        )


def _caller_credentials_setting(session: boto3.Session) -> dict[str, str]:
    credentials = session.get_credentials()
    if credentials is None:
        raise NoCredentialsError
    if credentials.method == EnvProvider.METHOD:
        return {"credential_source": EnvProvider.CANONICAL_NAME}
    if credentials.method == InstanceMetadataProvider.METHOD:
        return {"credential_source": InstanceMetadataProvider.CANONICAL_NAME}
    if credentials.method == ContainerProvider.METHOD:
        return {"credential_source": ContainerProvider.CANONICAL_NAME}
    if credentials.method == AssumeRoleWithWebIdentityProvider.METHOD:
        # boto3 prefers this variable to the profile's settings, so the profile may hold another identity or none
        if "AWS_WEB_IDENTITY_TOKEN_FILE" in os.environ:
            raise UnsupportedCallerCredentialsError(method=credentials.method)
    if session.profile_name not in session.available_profiles:
        raise UnsupportedCallerCredentialsError(method=credentials.method)
    return {"source_profile": session.profile_name}


def _user_aws_config(config_file: str | None) -> configparser.RawConfigParser:
    if config_file is None:
        config_file = "~/.aws/config"
    config = configparser.RawConfigParser()
    _ = config.read(Path(os.path.expandvars(config_file)).expanduser())
    return config


def _write_config(config: configparser.RawConfigParser, *, directory: Path) -> Path:
    config_file = directory / "config"
    with config_file.open("w") as file:
        config.write(file)
    return config_file


def _config_with_role_profiles(
    profile_role_arns: Mapping[str, str], *, user_config_file: str | None
) -> configparser.RawConfigParser:
    credentials_setting = _caller_credentials_setting(boto3.Session())
    config = _user_aws_config(user_config_file)
    for profile, role_arn in profile_role_arns.items():
        config[f"profile {profile}"] = {
            "role_arn": role_arn,
            "role_session_name": _ROLE_SESSION_NAME,
            **credentials_setting,
        }
    return config


def _set_aws_config_file(config_file: str | None) -> None:
    if config_file is None:
        del os.environ["AWS_CONFIG_FILE"]
    else:
        os.environ["AWS_CONFIG_FILE"] = config_file


@contextmanager
def aws_role_profiles(profile_role_arns: Mapping[str, str]) -> Generator[None]:
    original_config_file = os.environ.get("AWS_CONFIG_FILE")
    config = _config_with_role_profiles(profile_role_arns, user_config_file=original_config_file)
    with tempfile.TemporaryDirectory() as config_dir:
        _set_aws_config_file(str(_write_config(config, directory=Path(config_dir))))
        try:
            yield
        finally:
            _set_aws_config_file(original_config_file)
