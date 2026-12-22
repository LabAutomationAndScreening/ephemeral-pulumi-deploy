import configparser
import os
import re
import tempfile
from collections.abc import Generator
from collections.abc import Iterable
from collections.abc import Mapping
from contextlib import contextmanager
from enum import StrEnum
from functools import partial
from pathlib import Path
from typing import Self

import boto3
from botocore.credentials import AssumeRoleWithWebIdentityProvider
from botocore.credentials import ContainerProvider
from botocore.credentials import EnvProvider
from botocore.credentials import InstanceMetadataProvider
from botocore.exceptions import NoCredentialsError


class AwsRoleKind(StrEnum):
    PREVIEW = "preview"
    DEPLOY = "deploy"


# Exported because role trust policies outside this repo can require it (sts:RoleSessionName), so changing it can lock callers out.
ROLE_SESSION_NAME = "pulumi"


class UnsupportedCallerCredentialsError(Exception):
    def __init__(self, *, method: str):
        super().__init__(
            f"The AWS credentials in use come from '{method}', which a generated role profile can't refer to. Sign in through a named AWS profile (with AWS_WEB_IDENTITY_TOKEN_FILE unset) or the AWS_ACCESS_KEY_ID environment variables instead."
        )
        self.method = method

    # Unpickling calls the class with positional arguments, which the constructor refuses. In a worker process, that would
    # hang a multiprocessing.Pool, or terminate the other workers of a ProcessPoolExecutor, instead of raising this error.
    def __reduce__(self) -> tuple[partial[Self], tuple[()]]:
        return partial(type(self), method=self.method), ()


class UnusableRoleProfileNameError(Exception):
    def __init__(self, *, profile: str, reason: str):
        super().__init__(f"A role profile can't be named '{profile}': {reason}")
        self.profile = profile
        self.reason = reason

    # needed for the same reason as in UnsupportedCallerCredentialsError
    def __reduce__(self) -> tuple[partial[Self], tuple[()]]:
        return partial(type(self), profile=self.profile, reason=self.reason), ()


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
    # TODO: consider refusing a caller signed in with `aws login`. The AWS SDK for Go rejects a source profile that holds only a login_session, so the stack loads but every AWS provider fails to configure. Until then, export keys with `aws configure export-credentials --format env`.
    # TODO: consider refusing a caller profile that assumes a role but also holds static keys, such as leftovers in ~/.aws/credentials. As a source profile, AWS SDKs sign with those keys instead of going through that profile's own source.
    return {"source_profile": session.profile_name}


def _read_aws_file(file: str | None, *, default: str) -> configparser.RawConfigParser:
    if file is None:
        file = default
    # TODO: consider os.path.expanduser, as botocore uses. It leaves a ~ that it can't expand alone, where pathlib raises RuntimeError.
    parser = configparser.RawConfigParser()
    _ = parser.read(Path(os.path.expandvars(file)).expanduser())
    return parser


def _reject_unusable_names(profile_names: Iterable[str], *, profile_in_use: str) -> None:
    credentials = _read_aws_file(os.environ.get("AWS_SHARED_CREDENTIALS_FILE"), default="~/.aws/credentials")
    # stripped because the AWS SDK for Go, which the Pulumi AWS providers use, reads [ name ] as [name]
    names_in_credentials_file = {section.strip() for section in credentials.sections()}
    # configparser leaves a [DEFAULT] section out of sections(), but AWS SDKs can read it as a profile named DEFAULT
    if len(credentials.defaults()) > 0:
        names_in_credentials_file.add(credentials.default_section)
    for profile in profile_names:
        # The AWS SDK for Go cuts a section header at # or ; and gives that profile's role to the section before it.
        # A space can't be allowed either: botocore then needs the name in quotes, which Go reads as part of the name.
        if re.fullmatch(r"[A-Za-z0-9._-]+", profile) is None:
            raise UnusableRoleProfileNameError(
                profile=profile,
                reason="a name can have only ASCII letters, digits, '-', '_' and '.', because AWS SDKs disagree on how to read others.",
            )
        if profile == profile_in_use:
            raise UnusableRoleProfileNameError(
                profile=profile,
                reason="it is the AWS profile in use ('default' when none is selected), so anything that doesn't name a profile of its own, such as loading the stack, would silently assume this role. Choose another name.",
            )
        if profile in names_in_credentials_file:
            raise UnusableRoleProfileNameError(
                profile=profile,
                reason="the shared AWS credentials file has a section of that name, whose settings would override the generated profile's. Rename or remove that section, or choose another name.",
            )


def _write_config(config: configparser.RawConfigParser, *, directory: Path) -> Path:
    config_file = directory / "config"
    with config_file.open("w") as file:
        config.write(file)
    return config_file


def _config_with_role_profiles(
    profile_role_arns: Mapping[str, str], *, user_config_file: str | None
) -> configparser.RawConfigParser:
    session = boto3.Session()
    _reject_unusable_names(profile_role_arns, profile_in_use=session.profile_name)
    credentials_setting = _caller_credentials_setting(session)
    config = _read_aws_file(user_config_file, default="~/.aws/config")
    # TODO: copy the caller profile's other settings, such as region, ca_bundle, endpoint_url and use_fips_endpoint. AWS SDKs take only the credentials from a source_profile, so none of these apply to a generated profile. Until then, set the environment variable for the setting instead (AWS_REGION, AWS_CA_BUNDLE, AWS_ENDPOINT_URL, AWS_USE_FIPS_ENDPOINT), or region on the provider.
    # TODO: consider rejecting a profile name found in the source_profile chain of the caller's own profile. Replacing it drops the credentials that chain ends in, so botocore then fails with InfiniteLoopConfigError.
    # TODO: consider also removing a user section whose header differs from the generated one only in spaces, such as [profile  name]. The AWS SDK for Go merges the two, so leftover settings such as static keys or mfa_serial would apply to the generated profile.
    for profile, role_arn in profile_role_arns.items():
        config[f"profile {profile}"] = {
            "role_arn": role_arn,
            "role_session_name": ROLE_SESSION_NAME,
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
    The shared credentials file (AWS_SHARED_CREDENTIALS_FILE, else ~/.aws/credentials) stays in use as it is.

    Only the caller's credentials carry over to these profiles, not the other settings of the caller's own profile. A
    provider that took its region from there needs AWS_REGION or a region of its own.

    AWS_CONFIG_FILE is shared by the whole process, so never let two of these contexts overlap, whether in threads or in
    asyncio tasks: the code in one could silently run with the roles of the other. Use separate processes instead.

    Raises UnsupportedCallerCredentialsError when the caller's credentials come from somewhere a profile can't
    refer to, and botocore's NoCredentialsError when there are none.

    Raises UnusableRoleProfileNameError when one of the profiles is named after the profile in use, because code that
    names no profile would then assume the role too, or after a section of the shared credentials file, because AWS
    SDKs would let that section override the generated profile, role included. A name with anything but ASCII letters,
    digits, '-', '_' and '.' raises it too.
    """
    original_config_file = os.environ.get("AWS_CONFIG_FILE")
    config = _config_with_role_profiles(profile_role_arns, user_config_file=original_config_file)
    with tempfile.TemporaryDirectory() as config_dir:
        _set_aws_config_file(str(_write_config(config, directory=Path(config_dir))))
        try:
            yield
        finally:
            _set_aws_config_file(original_config_file)
