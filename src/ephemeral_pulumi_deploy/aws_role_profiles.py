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


def _user_aws_config(config_file: str | None) -> str:
    if config_file is None:
        default_config_file = Path("~/.aws/config").expanduser()
        if not default_config_file.exists():
            return ""
        return default_config_file.read_text()
    user_config_file = Path(os.path.expandvars(config_file)).expanduser()
    if not user_config_file.exists():
        return ""
    return user_config_file.read_text()


@contextmanager
def aws_role_profiles(profile_role_arns: Mapping[str, str]) -> Generator[None]:
    original_config_file = os.environ.get("AWS_CONFIG_FILE")
    config_file = Path(tempfile.mkdtemp()) / "config"
    _ = config_file.write_text(
        _user_aws_config(original_config_file)
        + "".join(f"[profile {profile}]\nrole_arn = {role_arn}\n" for profile, role_arn in profile_role_arns.items())
    )
    os.environ["AWS_CONFIG_FILE"] = str(config_file)
    try:
        yield
    finally:
        if original_config_file is None:
            del os.environ["AWS_CONFIG_FILE"]
        else:
            os.environ["AWS_CONFIG_FILE"] = original_config_file
