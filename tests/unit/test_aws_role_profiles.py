import os
import re
from pathlib import Path

import boto3
import botocore.session
import pytest
from botocore.credentials import AssumeRoleWithWebIdentityProvider
from botocore.credentials import ContainerProvider
from botocore.credentials import Credentials
from botocore.credentials import EnvProvider
from botocore.credentials import InstanceMetadataProvider
from botocore.exceptions import NoCredentialsError
from faker import Faker
from pytest_mock import MockerFixture

from ephemeral_pulumi_deploy.aws_role_profiles import _ROLE_SESSION_NAME
from ephemeral_pulumi_deploy.aws_role_profiles import UnsupportedCallerCredentialsError
from ephemeral_pulumi_deploy.aws_role_profiles import aws_role_profiles


@pytest.fixture(autouse=True)
def user_config_file_with_no_other_sign_in(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    config_file = tmp_path / "user-aws-config"
    config_file.touch()
    monkeypatch.setenv("AWS_CONFIG_FILE", str(config_file))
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
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    return config_file


def _random_role_arn(faker: Faker) -> str:
    return f"arn:aws:iam::{faker.numerify('############')}:role/{faker.word()}"


class AwsRoleProfilesTests:
    @pytest.fixture(autouse=True)
    def _setup(
        self,
        faker: Faker,
        mocker: MockerFixture,
        monkeypatch: pytest.MonkeyPatch,
        user_config_file_with_no_other_sign_in: Path,
    ) -> None:
        self.faker = faker
        self.mocker = mocker
        self.monkeypatch = monkeypatch
        self.user_config_file = user_config_file_with_no_other_sign_in
        monkeypatch.setenv("AWS_ACCESS_KEY_ID", faker.pystr())
        monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", faker.pystr())

    def _any_profile_role_arns(self) -> dict[str, str]:
        return {self.faker.unique.word(): _random_role_arn(self.faker)}

    def _write_config_with_a_profile(self, config_file: Path) -> str:
        profile = str(self.faker.unique.word())
        config_file.parent.mkdir(parents=True, exist_ok=True)
        _ = config_file.write_text(f"[profile {profile}]\nregion = {self.faker.word()}\n")
        return profile

    def _sign_in_through_profile(self) -> str:
        self.monkeypatch.delenv("AWS_ACCESS_KEY_ID")
        self.monkeypatch.delenv("AWS_SECRET_ACCESS_KEY")
        profile = str(self.faker.unique.word())
        _ = self.user_config_file.write_text(
            f"[profile {profile}]\naws_access_key_id = {self.faker.pystr()}\naws_secret_access_key = {self.faker.pystr()}"
        )
        self.monkeypatch.setenv("AWS_PROFILE", profile)
        return profile

    def _sign_in_without_profile(self, *, method: str) -> None:
        self.monkeypatch.delenv("AWS_ACCESS_KEY_ID")
        self.monkeypatch.delenv("AWS_SECRET_ACCESS_KEY")
        _ = self.mocker.patch.object(
            boto3.Session,
            boto3.Session.get_credentials.__name__,
            return_value=Credentials(self.faker.pystr(), self.faker.pystr(), method=method),
        )

    def _scoped_config_of(self, profile: str) -> dict[str, str]:
        return botocore.session.Session(profile=profile).get_scoped_config()

    def _credential_setting_of(self, profile: str) -> dict[str, str]:
        scoped_config = self._scoped_config_of(profile)
        return {key: scoped_config[key] for key in ("credential_source", "source_profile") if key in scoped_config}

    def _enter_with_any_profiles(self) -> None:
        with aws_role_profiles(self._any_profile_role_arns()):
            pass


class TestWhenWrappedCodeRuns(AwsRoleProfilesTests):
    def test_Given_a_profile_name_and_role__Then_boto3_sees_that_profile_set_up_to_assume_the_role_with_the_caller_credentials(
        self,
    ) -> None:
        profile = self.faker.word()
        role_arn = _random_role_arn(self.faker)

        with aws_role_profiles({profile: role_arn}):
            available_profiles = boto3.Session().available_profiles
            assert profile in available_profiles
            scoped_config = self._scoped_config_of(profile)
            credential_setting = self._credential_setting_of(profile)

        assert scoped_config["role_arn"] == role_arn
        assert scoped_config["role_session_name"] == _ROLE_SESSION_NAME
        assert credential_setting == {"credential_source": EnvProvider.CANONICAL_NAME}

    def test_Given_user_aws_config_has_a_profile__Then_boto3_still_sees_it(
        self, user_config_file_with_no_other_sign_in: Path
    ) -> None:
        user_profile = self._write_config_with_a_profile(user_config_file_with_no_other_sign_in)

        with aws_role_profiles(self._any_profile_role_arns()):
            available_profiles = boto3.Session().available_profiles

        assert user_profile in available_profiles

    def test_Given_aws_config_file_not_set_and_profile_in_default_config__Then_boto3_still_sees_it(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        user_profile = self._write_config_with_a_profile(Path("~/.aws/config").expanduser())
        monkeypatch.delenv("AWS_CONFIG_FILE")

        with aws_role_profiles(self._any_profile_role_arns()):
            available_profiles = boto3.Session().available_profiles

        assert user_profile in available_profiles

    def test_Given_aws_config_file_set_to_a_path_under_home_written_with_tilde__Then_boto3_still_sees_its_profiles(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        config_file_name = self.faker.word()
        user_profile = self._write_config_with_a_profile(Path("~").expanduser() / config_file_name)
        monkeypatch.setenv("AWS_CONFIG_FILE", f"~/{config_file_name}")

        with aws_role_profiles(self._any_profile_role_arns()):
            available_profiles = boto3.Session().available_profiles

        assert user_profile in available_profiles

    def test_Given_aws_config_file_set_to_a_path_containing_an_environment_variable__Then_boto3_still_sees_its_profiles(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        variable_name = f"CONFIG_DIR_{self.faker.pystr(min_chars=8, max_chars=8).upper()}"
        config_file_name = self.faker.word()
        user_profile = self._write_config_with_a_profile(tmp_path / config_file_name)
        monkeypatch.setenv(variable_name, str(tmp_path))
        monkeypatch.setenv("AWS_CONFIG_FILE", f"${variable_name}/{config_file_name}")

        with aws_role_profiles(self._any_profile_role_arns()):
            available_profiles = boto3.Session().available_profiles

        assert user_profile in available_profiles

    def test_Given_aws_config_file_set_to_a_missing_file__Then_boto3_sees_the_generated_profile(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        profile = self.faker.word()
        monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / self.faker.word()))

        with aws_role_profiles({profile: _random_role_arn(self.faker)}):
            available_profiles = boto3.Session().available_profiles

        assert profile in available_profiles

    def test_Given_user_aws_config_has_a_profile_of_the_same_name__Then_boto3_sees_the_given_role(
        self, user_config_file_with_no_other_sign_in: Path
    ) -> None:
        profile = self.faker.word()
        role_arn = _random_role_arn(self.faker)
        _ = user_config_file_with_no_other_sign_in.write_text(
            f"[profile {profile}]\nrole_arn = {_random_role_arn(self.faker)}\n"
        )

        with aws_role_profiles({profile: role_arn}):
            scoped_config = self._scoped_config_of(profile)

        assert scoped_config["role_arn"] == role_arn

    def test_Given_signed_in_through_named_profile__Then_generated_profile_takes_credentials_from_it(self) -> None:
        user_profile = self._sign_in_through_profile()
        profile = self.faker.unique.word()

        with aws_role_profiles({profile: _random_role_arn(self.faker)}):
            credential_setting = self._credential_setting_of(profile)

        assert credential_setting == {"source_profile": user_profile}

    def test_Given_signed_in_through_profile_that_configures_web_identity__Then_generated_profile_takes_credentials_from_it(
        self,
    ) -> None:
        user_profile = self._sign_in_through_profile()
        _ = self.user_config_file.write_text(
            f"[profile {user_profile}]\nrole_arn = {_random_role_arn(self.faker)}\nweb_identity_token_file = {self.faker.file_path()}"
        )
        profile = self.faker.unique.word()

        with aws_role_profiles({profile: _random_role_arn(self.faker)}):
            credential_setting = self._credential_setting_of(profile)

        assert credential_setting == {"source_profile": user_profile}

    @pytest.mark.parametrize(
        ("method", "credential_source"),
        [
            pytest.param(
                InstanceMetadataProvider.METHOD, InstanceMetadataProvider.CANONICAL_NAME, id="ec2-instance-role"
            ),
            pytest.param(ContainerProvider.METHOD, ContainerProvider.CANONICAL_NAME, id="container-role"),
        ],
    )
    def test_Given_signed_in_through_role_of_the_machine__Then_generated_profile_takes_credentials_from_that_role(
        self, method: str, credential_source: str
    ) -> None:
        self._sign_in_without_profile(method=method)
        profile = self.faker.unique.word()

        with aws_role_profiles({profile: _random_role_arn(self.faker)}):
            credential_setting = self._credential_setting_of(profile)

        assert credential_setting == {"credential_source": credential_source}

    def test_Given_two_profiles__Then_boto3_sees_each_assuming_its_own_role(self) -> None:
        first_profile, second_profile = self.faker.unique.word(), self.faker.unique.word()
        first_role_arn, second_role_arn = _random_role_arn(self.faker), _random_role_arn(self.faker)

        with aws_role_profiles({first_profile: first_role_arn, second_profile: second_role_arn}):
            first_config = self._scoped_config_of(first_profile)
            second_config = self._scoped_config_of(second_profile)

        assert first_config["role_arn"] == first_role_arn
        assert second_config["role_arn"] == second_role_arn

    def test_Given_no_profiles__Then_boto3_sees_only_the_user_profiles(self) -> None:
        user_profile = self._write_config_with_a_profile(self.user_config_file)

        with aws_role_profiles({}):
            available_profiles = boto3.Session().available_profiles

        assert available_profiles == [user_profile]


class TestWhenWrappedCodeFinishes(AwsRoleProfilesTests):
    def test_Given_aws_config_file_was_set__Then_it_is_set_back(
        self, user_config_file_with_no_other_sign_in: Path
    ) -> None:
        with aws_role_profiles(self._any_profile_role_arns()):
            config_file_inside = os.environ["AWS_CONFIG_FILE"]
            assert config_file_inside != str(user_config_file_with_no_other_sign_in)

        assert os.environ["AWS_CONFIG_FILE"] == str(user_config_file_with_no_other_sign_in)

    def test_Given_aws_config_file_was_not_set__Then_it_is_unset_again(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("AWS_CONFIG_FILE")

        with aws_role_profiles(self._any_profile_role_arns()):
            assert "AWS_CONFIG_FILE" in os.environ

        assert "AWS_CONFIG_FILE" not in os.environ

    def test_Then_generated_config_file_is_deleted(self) -> None:
        with aws_role_profiles(self._any_profile_role_arns()):
            generated_config_file = Path(os.environ["AWS_CONFIG_FILE"])
            assert generated_config_file.exists()

        assert not generated_config_file.exists()


class TestWhenWrappedCodeRaises(AwsRoleProfilesTests):
    def test_Given_aws_config_file_was_set__Then_it_is_set_back(
        self, user_config_file_with_no_other_sign_in: Path
    ) -> None:
        class ArbitraryError(Exception):
            pass

        config_file_inside = ""

        def raise_from_wrapped_code() -> None:
            nonlocal config_file_inside
            with aws_role_profiles(self._any_profile_role_arns()):
                config_file_inside = os.environ["AWS_CONFIG_FILE"]
                raise ArbitraryError

        with pytest.raises(ArbitraryError):  # noqa: PT011 # defined only for this test, so its type is the whole assertion
            raise_from_wrapped_code()

        assert config_file_inside != str(user_config_file_with_no_other_sign_in)
        assert os.environ["AWS_CONFIG_FILE"] == str(user_config_file_with_no_other_sign_in)


class TestWhenEntering(AwsRoleProfilesTests):
    def test_Given_signed_in_without_a_profile_in_a_way_no_profile_can_refer_to__Then_error_names_the_sign_in_method(
        self,
    ) -> None:
        self._sign_in_without_profile(method=AssumeRoleWithWebIdentityProvider.METHOD)

        with pytest.raises(
            UnsupportedCallerCredentialsError, match=re.escape(AssumeRoleWithWebIdentityProvider.METHOD)
        ):
            self._enter_with_any_profiles()

    def test_Given_web_identity_in_environment_and_named_profile_with_other_credentials__Then_error_names_the_sign_in_method(
        self,
    ) -> None:
        _ = self._sign_in_through_profile()
        self.monkeypatch.setenv("AWS_WEB_IDENTITY_TOKEN_FILE", self.faker.file_path())
        self.monkeypatch.setenv("AWS_ROLE_ARN", _random_role_arn(self.faker))

        with pytest.raises(
            UnsupportedCallerCredentialsError, match=re.escape(AssumeRoleWithWebIdentityProvider.METHOD)
        ):
            self._enter_with_any_profiles()

    def test_Given_not_signed_in__Then_error_says_no_credentials_were_found(self) -> None:
        self.monkeypatch.delenv("AWS_ACCESS_KEY_ID")
        self.monkeypatch.delenv("AWS_SECRET_ACCESS_KEY")

        with pytest.raises(NoCredentialsError):  # noqa: PT011 # botocore's message is fixed, so the type is the whole assertion
            self._enter_with_any_profiles()
