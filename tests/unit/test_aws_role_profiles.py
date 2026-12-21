import re
from pathlib import Path

import boto3
import pytest
from botocore.credentials import AssumeRoleWithWebIdentityProvider
from botocore.credentials import ContainerProvider
from botocore.credentials import Credentials
from botocore.credentials import EnvProvider
from botocore.credentials import InstanceMetadataProvider
from botocore.exceptions import NoCredentialsError
from faker import Faker
from pytest_mock import MockerFixture

from ephemeral_pulumi_deploy.aws_role_profiles import UnsupportedCallerCredentialsError
from ephemeral_pulumi_deploy.aws_role_profiles import _caller_credentials_setting


class TestCallerCredentialsSetting:
    """Tests for _caller_credentials_setting directly.

    aws_role_profiles, the public context manager that writes this setting into each profile, does not exist yet.
    Once it does, these tests move to it and check the setting in the profiles boto3 sees.
    """

    @pytest.fixture(autouse=True)
    def _setup(self, faker: Faker, mocker: MockerFixture, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        self.faker = faker
        self.mocker = mocker
        self.monkeypatch = monkeypatch
        self.user_config_file = tmp_path / "user-aws-config"
        self.user_config_file.touch()
        monkeypatch.setenv("AWS_CONFIG_FILE", str(self.user_config_file))
        monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "no-credentials-file"))
        monkeypatch.delenv("AWS_ACCESS_KEY_ID", raising=False)
        monkeypatch.delenv("AWS_SECRET_ACCESS_KEY", raising=False)
        monkeypatch.delenv("AWS_SESSION_TOKEN", raising=False)
        monkeypatch.delenv("AWS_PROFILE", raising=False)
        monkeypatch.delenv("AWS_DEFAULT_PROFILE", raising=False)
        monkeypatch.delenv("AWS_WEB_IDENTITY_TOKEN_FILE", raising=False)
        monkeypatch.delenv("AWS_ROLE_ARN", raising=False)
        monkeypatch.delenv("AWS_CONTAINER_CREDENTIALS_RELATIVE_URI", raising=False)
        monkeypatch.delenv("AWS_CONTAINER_CREDENTIALS_FULL_URI", raising=False)
        monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")

    def _sign_in_through_profile(self) -> str:
        profile = self.faker.word()
        _ = self.user_config_file.write_text(
            f"[profile {profile}]\naws_access_key_id = {self.faker.pystr()}\naws_secret_access_key = {self.faker.pystr()}"
        )
        self.monkeypatch.setenv("AWS_PROFILE", profile)
        return profile

    def _sign_in_without_profile(self, *, method: str) -> None:
        _ = self.mocker.patch.object(
            boto3.Session,
            boto3.Session.get_credentials.__name__,
            return_value=Credentials(self.faker.pystr(), self.faker.pystr(), method=method),
        )

    def test_Given_signed_in_through_environment_keys__Then_profile_takes_credentials_from_environment(self) -> None:
        self.monkeypatch.setenv("AWS_ACCESS_KEY_ID", self.faker.pystr())
        self.monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", self.faker.pystr())

        setting = _caller_credentials_setting(boto3.Session())

        assert setting == {"credential_source": EnvProvider.CANONICAL_NAME}

    def test_Given_signed_in_through_named_profile__Then_profile_takes_credentials_from_it(self) -> None:
        user_profile = self._sign_in_through_profile()

        setting = _caller_credentials_setting(boto3.Session())

        assert setting == {"source_profile": user_profile}

    def test_Given_signed_in_without_a_profile_in_a_way_no_profile_can_refer_to__Then_error_names_the_sign_in_method(
        self,
    ) -> None:
        self._sign_in_without_profile(method=AssumeRoleWithWebIdentityProvider.METHOD)

        with pytest.raises(
            UnsupportedCallerCredentialsError, match=re.escape(AssumeRoleWithWebIdentityProvider.METHOD)
        ):
            _ = _caller_credentials_setting(boto3.Session())

    def test_Given_web_identity_in_environment_and_named_profile_with_other_credentials__Then_error_names_the_sign_in_method(
        self,
    ) -> None:
        _ = self._sign_in_through_profile()
        self.monkeypatch.setenv("AWS_WEB_IDENTITY_TOKEN_FILE", self.faker.file_path())
        self.monkeypatch.setenv(
            "AWS_ROLE_ARN", f"arn:aws:iam::{self.faker.numerify('############')}:role/{self.faker.word()}"
        )

        with pytest.raises(
            UnsupportedCallerCredentialsError, match=re.escape(AssumeRoleWithWebIdentityProvider.METHOD)
        ):
            _ = _caller_credentials_setting(boto3.Session())

    def test_Given_signed_in_through_profile_that_configures_web_identity__Then_profile_takes_credentials_from_it(
        self,
    ) -> None:
        user_profile = self._sign_in_through_profile()
        _ = self.user_config_file.write_text(
            f"[profile {user_profile}]\nrole_arn = arn:aws:iam::{self.faker.numerify('############')}:role/{self.faker.word()}\nweb_identity_token_file = {self.faker.file_path()}"
        )

        setting = _caller_credentials_setting(boto3.Session())

        assert setting == {"source_profile": user_profile}

    def test_Given_not_signed_in__Then_error_says_no_credentials_were_found(self) -> None:
        with pytest.raises(NoCredentialsError):  # noqa: PT011 # botocore's message is fixed, so the type is the whole assertion
            _ = _caller_credentials_setting(boto3.Session())

    @pytest.mark.parametrize(
        ("method", "credential_source"),
        [
            pytest.param(
                InstanceMetadataProvider.METHOD, InstanceMetadataProvider.CANONICAL_NAME, id="ec2-instance-role"
            ),
            pytest.param(ContainerProvider.METHOD, ContainerProvider.CANONICAL_NAME, id="container-role"),
        ],
    )
    def test_Given_signed_in_through_role_of_the_machine__Then_profile_takes_credentials_from_that_role(
        self, method: str, credential_source: str
    ) -> None:
        self._sign_in_without_profile(method=method)

        setting = _caller_credentials_setting(boto3.Session())

        assert setting == {"credential_source": credential_source}
