import configparser
import os
import tempfile
from collections.abc import Generator
from collections.abc import Mapping
from contextlib import contextmanager
from enum import StrEnum
from pathlib import Path

import boto3
from botocore.credentials import AssumeRoleWithWebIdentityProvider
from botocore.credentials import ContainerProvider
from botocore.credentials import EnvProvider
from botocore.credentials import InstanceMetadataProvider
from botocore.exceptions import NoCredentialsError


class AwsRoleKind(StrEnum):
    PREVIEW = "preview"
    DEPLOY = "deploy"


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
    # TODO: copy the caller profile's connection settings (ca_bundle, endpoint_url, services), which the AWS SDK doesn't read through source_profile. Until then, set AWS_CA_BUNDLE, AWS_ENDPOINT_URL or AWS_ENDPOINT_URL_<SERVICE> instead.
    # TODO: consider rejecting (or preserving under an internal name) a profile name that matches the caller's own profile or one in its source_profile chain. Replacing it drops credentials kept in the AWS config file, so botocore then fails with InfiniteLoopConfigError.
    # TODO: consider quoting profile names in section headers (e.g. [profile "my profile"]). botocore ignores an unquoted header with a space in the name, so such a profile isn't found.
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
    """Make named AWS profiles that assume the given roles available to every process started in this context.

    Pulumi saves a provider's inputs in the stack's state and reports an update when they change. When previews
    and deploys need different roles, a provider that names only a profile keeps the same inputs, and the role
    behind that profile is chosen here instead. Wrap the whole Pulumi command, not just the program, because a
    destroy does not run the program.

    Each profile assumes its role from the caller's own credentials, with the session named pulumi. The user's
    AWS config (AWS_CONFIG_FILE, else ~/.aws/config) stays available, except that a profile of the same name is
    replaced. AWS_CONFIG_FILE points at a temporary copy until the context ends, then goes back to what it was.

    Raises UnsupportedCallerCredentialsError when the caller's credentials come from somewhere a profile can't
    refer to, and botocore's NoCredentialsError when there are none.
    """
    original_config_file = os.environ.get("AWS_CONFIG_FILE")
    config = _config_with_role_profiles(profile_role_arns, user_config_file=original_config_file)
    with tempfile.TemporaryDirectory() as config_dir:
        _set_aws_config_file(str(_write_config(config, directory=Path(config_dir))))
        try:
            yield
        finally:
            _set_aws_config_file(original_config_file)
