import json
import logging
import sys
from collections.abc import Callable
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import ANY
from unittest.mock import DEFAULT
from unittest.mock import MagicMock
from uuid import uuid4

import boto3
import pytest
from faker import Faker
from moto import mock_aws
from pulumi.automation import CommandResult
from pulumi.automation import LocalWorkspace
from pulumi.automation import OutputValue
from pulumi.automation import Stack
from pulumi.automation import StackNotFoundError
from pytest_mock import MockerFixture

import ephemeral_pulumi_deploy.cli as cli_module
import ephemeral_pulumi_deploy.utils as utils_module
from ephemeral_pulumi_deploy import AwsRoleKind
from ephemeral_pulumi_deploy import run_cli
from tests.unit.aws_helpers import isolate_aws_sign_in
from tests.unit.aws_helpers import random_role_arn

arbitrary_stack_name = str(uuid4())
ARGPARSE_USAGE_ERROR_EXIT_CODE = 2
# Retyped rather than imported from utils: infrastructure outside this repo provisions these SSM parameters, so an accidental rename in utils must fail these tests instead of silently changing both sides.
ORG_MANAGED_STATE_BUCKET_PARAMETER = "/org-managed/infra-state-bucket-name"
ORG_MANAGED_STATE_KMS_KEY_PARAMETER = "/org-managed/infra-state-kms-key-arn"


def _select_stack(mocker: MockerFixture) -> Stack:
    return Stack.select(arbitrary_stack_name, mocker.create_autospec(LocalWorkspace, instance=True))


def _patch_stack_with_outputs(mocker: MockerFixture, outputs: dict[str, OutputValue]) -> None:
    stack = _select_stack(mocker)
    _ = mocker.patch.object(Stack, Stack.outputs.__name__, autospec=True, return_value=outputs)
    _ = mocker.patch.object(cli_module, cli_module.get_stack.__name__, autospec=True, return_value=stack)


def test_cancel_calls_stack_cancel_and_exits_zero(mocker: MockerFixture):
    stack = _select_stack(mocker)
    cancel_spy = mocker.patch.object(Stack, Stack.cancel.__name__, autospec=True)
    _ = mocker.patch.object(cli_module, cli_module.get_stack.__name__, autospec=True, return_value=stack)
    _ = mocker.patch.object(sys, "argv", new=["cli", "--stack", arbitrary_stack_name, "--cancel"])

    with pytest.raises(SystemExit, match="0") as exc_info:
        run_cli(stack_config={}, pulumi_program=MagicMock())

    assert exc_info.value.code == 0
    cancel_spy.assert_called_once_with(stack)


def test_up_without_refresh_passes_refresh_false_to_up(mocker: MockerFixture):
    stack = _select_stack(mocker)
    up_spy = mocker.patch.object(Stack, Stack.up.__name__, autospec=True)
    _ = mocker.patch.object(cli_module, cli_module.get_stack.__name__, autospec=True, return_value=stack)
    _ = mocker.patch.object(sys, "argv", new=["cli", "--stack", arbitrary_stack_name, "--up"])

    run_cli(stack_config={}, pulumi_program=MagicMock())

    up_spy.assert_called_once_with(stack, diff=True, on_output=print, refresh=False)


def test_up_with_refresh_passes_refresh_true_to_up(mocker: MockerFixture):
    stack = _select_stack(mocker)
    up_spy = mocker.patch.object(Stack, Stack.up.__name__, autospec=True)
    refresh_spy = mocker.patch.object(Stack, Stack.refresh.__name__, autospec=True)
    _ = mocker.patch.object(cli_module, cli_module.get_stack.__name__, autospec=True, return_value=stack)
    _ = mocker.patch.object(sys, "argv", new=["cli", "--stack", arbitrary_stack_name, "--up", "--refresh"])

    run_cli(stack_config={}, pulumi_program=MagicMock())

    up_spy.assert_called_once_with(stack, diff=True, on_output=print, refresh=True)
    refresh_spy.assert_not_called()


def test_refresh_standalone_calls_stack_refresh(mocker: MockerFixture):
    stack = _select_stack(mocker)
    refresh_spy = mocker.patch.object(Stack, Stack.refresh.__name__, autospec=True)
    up_spy = mocker.patch.object(Stack, Stack.up.__name__, autospec=True)
    preview_spy = mocker.patch.object(Stack, Stack.preview.__name__, autospec=True)
    _ = mocker.patch.object(cli_module, cli_module.get_stack.__name__, autospec=True, return_value=stack)
    _ = mocker.patch.object(sys, "argv", new=["cli", "--stack", arbitrary_stack_name, "--refresh"])

    run_cli(stack_config={}, pulumi_program=MagicMock())

    refresh_spy.assert_called_once_with(stack, on_output=print)
    up_spy.assert_not_called()
    preview_spy.assert_not_called()


def test_preview_with_refresh_passes_refresh_true_to_preview(mocker: MockerFixture):
    stack = _select_stack(mocker)
    preview_spy = mocker.patch.object(Stack, Stack.preview.__name__, autospec=True)
    refresh_spy = mocker.patch.object(Stack, Stack.refresh.__name__, autospec=True)
    up_spy = mocker.patch.object(Stack, Stack.up.__name__, autospec=True)
    _ = mocker.patch.object(cli_module, cli_module.get_stack.__name__, autospec=True, return_value=stack)
    _ = mocker.patch.object(sys, "argv", new=["cli", "--stack", arbitrary_stack_name, "--preview", "--refresh"])

    run_cli(stack_config={}, pulumi_program=MagicMock())

    preview_spy.assert_called_once_with(stack, diff=True, on_output=print, refresh=True)
    refresh_spy.assert_not_called()
    up_spy.assert_not_called()


def test_default_no_flags_calls_preview_with_refresh_false(mocker: MockerFixture):
    stack = _select_stack(mocker)
    preview_spy = mocker.patch.object(Stack, Stack.preview.__name__, autospec=True)
    up_spy = mocker.patch.object(Stack, Stack.up.__name__, autospec=True)
    refresh_spy = mocker.patch.object(Stack, Stack.refresh.__name__, autospec=True)
    _ = mocker.patch.object(cli_module, cli_module.get_stack.__name__, autospec=True, return_value=stack)
    _ = mocker.patch.object(sys, "argv", new=["cli", "--stack", arbitrary_stack_name])

    run_cli(stack_config={}, pulumi_program=MagicMock())

    preview_spy.assert_called_once_with(stack, diff=True, on_output=print, refresh=False)
    up_spy.assert_not_called()
    refresh_spy.assert_not_called()


@pytest.mark.parametrize(
    "extra_flags",
    [
        pytest.param([], id="plain-destroy"),
        pytest.param(["--ignore-missing-stack"], id="ignore-missing-stack-only-matters-when-stack-is-absent"),
    ],
)
def test_destroy_on_non_protected_stack_destroys_and_removes(mocker: MockerFixture, extra_flags: list[str]):
    workspace = mocker.create_autospec(LocalWorkspace, instance=True)
    remove_stack_spy = mocker.patch.object(workspace, LocalWorkspace.remove_stack.__name__)
    stack = Stack.select(arbitrary_stack_name, workspace)
    destroy_spy = mocker.patch.object(Stack, Stack.destroy.__name__, autospec=True)
    _ = mocker.patch.object(cli_module, cli_module.get_stack.__name__, autospec=True, return_value=stack)
    _ = mocker.patch.object(sys, "argv", new=["cli", "--stack", arbitrary_stack_name, "--destroy", *extra_flags])

    with pytest.raises(SystemExit, match="0") as exc_info:
        run_cli(stack_config={}, pulumi_program=MagicMock())

    assert exc_info.value.code == 0
    destroy_spy.assert_called_once_with(stack, on_output=print)
    remove_stack_spy.assert_called_once_with(arbitrary_stack_name)


def test_destroy_protected_stack_without_force_exits_one(mocker: MockerFixture):
    mock_get_stack = mocker.patch.object(cli_module, cli_module.get_stack.__name__)
    _ = mocker.patch.object(sys, "argv", new=["cli", "--stack", "prod-stack", "--destroy"])

    with pytest.raises(SystemExit, match="1") as exc_info:
        run_cli(stack_config={}, pulumi_program=MagicMock())

    assert exc_info.value.code == 1
    mock_get_stack.assert_not_called()


def test_destroy_protected_stack_with_force_destroy_proceeds(mocker: MockerFixture):
    stack = _select_stack(mocker)
    destroy_spy = mocker.patch.object(Stack, Stack.destroy.__name__, autospec=True)
    _ = mocker.patch.object(cli_module, cli_module.get_stack.__name__, autospec=True, return_value=stack)
    _ = mocker.patch.object(sys, "argv", new=["cli", "--stack", "prod-stack", "--destroy", "--force-destroy"])

    with pytest.raises(SystemExit, match="0"):
        run_cli(stack_config={}, pulumi_program=MagicMock())

    destroy_spy.assert_called_once_with(stack, on_output=print)


def test_custom_exit_code_env_var_causes_exit_with_that_code(mocker: MockerFixture):
    custom_exit_code = 42
    stack = _select_stack(mocker)
    _ = mocker.patch.object(Stack, Stack.preview.__name__, autospec=True)
    _ = mocker.patch.object(cli_module, cli_module.get_stack.__name__, autospec=True, return_value=stack)
    _ = mocker.patch.object(sys, "argv", new=["cli", "--stack", "test-stack"])
    _ = mocker.patch.dict(cli_module.os.environ, {"CUSTOM_PULUMI_OPERATION_EXIT_CODE": str(custom_exit_code)})

    with pytest.raises(SystemExit, match=str(custom_exit_code)) as exc_info:
        run_cli(stack_config={}, pulumi_program=MagicMock())

    assert exc_info.value.code == custom_exit_code


def test_custom_exit_code_non_numeric_raises(mocker: MockerFixture):
    stack = _select_stack(mocker)
    _ = mocker.patch.object(Stack, Stack.preview.__name__, autospec=True)
    _ = mocker.patch.object(cli_module, cli_module.get_stack.__name__, autospec=True, return_value=stack)
    _ = mocker.patch.object(sys, "argv", new=["cli", "--stack", "test-stack"])
    _ = mocker.patch.dict(cli_module.os.environ, {"CUSTOM_PULUMI_OPERATION_EXIT_CODE": "bad"})

    with pytest.raises(NotImplementedError, match="bad"):
        run_cli(stack_config={}, pulumi_program=MagicMock())


def test_slash_in_stack_name_is_replaced_with_dash(mocker: MockerFixture):
    mock_get_stack = mocker.patch.object(cli_module, cli_module.get_stack.__name__, return_value=MagicMock())
    _ = mocker.patch.object(sys, "argv", new=["cli", "--stack", "feature/my-branch"])

    run_cli(stack_config={}, pulumi_program=MagicMock())

    actual_stack_name = mock_get_stack.call_args.kwargs["stack_name"]
    assert actual_stack_name == "feature-my-branch"


@pytest.mark.parametrize(
    ("modifier_flag", "required_action_flag"),
    [
        pytest.param("--json", "--outputs", id="json-requires-outputs"),
        pytest.param("--ignore-missing-stack", "--destroy", id="ignore-missing-stack-requires-destroy"),
    ],
)
def test_When_modifier_flag_passed_without_its_action__Then_usage_error_names_both_flags_before_stack_is_loaded(
    mocker: MockerFixture, capsys: pytest.CaptureFixture[str], modifier_flag: str, required_action_flag: str
):
    get_stack_spy = mocker.patch.object(cli_module, cli_module.get_stack.__name__, autospec=True)
    _ = mocker.patch.object(sys, "argv", new=["cli", "--stack", arbitrary_stack_name, modifier_flag])

    with pytest.raises(SystemExit, match=str(ARGPARSE_USAGE_ERROR_EXIT_CODE)) as exc_info:
        run_cli(stack_config={}, pulumi_program=MagicMock())

    error_line = capsys.readouterr().err.strip().splitlines()[-1]

    assert exc_info.value.code == ARGPARSE_USAGE_ERROR_EXIT_CODE
    assert modifier_flag in error_line
    assert required_action_flag in error_line
    get_stack_spy.assert_not_called()


class TestGivenStackWithPlainAndSecretOutputs:
    @pytest.fixture(autouse=True)
    def _setup(self, mocker: MockerFixture, capsys: pytest.CaptureFixture[str], faker: Faker):
        self.mocker = mocker
        self.capsys = capsys
        self.plain_key = faker.unique.pystr()
        self.plain_value = faker.sentence()
        self.secret_key = faker.unique.pystr()
        self.secret_value = faker.password()
        _patch_stack_with_outputs(
            mocker,
            {
                self.plain_key: OutputValue(value=self.plain_value, secret=False),
                self.secret_key: OutputValue(value=self.secret_value, secret=True),
            },
        )

    def test_When_outputs__Then_prints_one_line_per_output_with_secrets_masked_without_stack_operations(self):
        up_spy = self.mocker.patch.object(Stack, Stack.up.__name__, autospec=True)
        preview_spy = self.mocker.patch.object(Stack, Stack.preview.__name__, autospec=True)
        refresh_spy = self.mocker.patch.object(Stack, Stack.refresh.__name__, autospec=True)
        destroy_spy = self.mocker.patch.object(Stack, Stack.destroy.__name__, autospec=True)
        _ = self.mocker.patch.object(sys, "argv", new=["cli", "--stack", arbitrary_stack_name, "--outputs"])

        with pytest.raises(SystemExit, match="0") as exc_info:
            run_cli(stack_config={}, pulumi_program=MagicMock())

        stdout = self.capsys.readouterr().out

        assert exc_info.value.code == 0
        assert stdout == f"{self.plain_key}: {self.plain_value}\n{self.secret_key}: [secret]\n"
        up_spy.assert_not_called()
        preview_spy.assert_not_called()
        refresh_spy.assert_not_called()
        destroy_spy.assert_not_called()

    def test_When_outputs_with_show_secrets__Then_secret_values_are_revealed(self):
        _ = self.mocker.patch.object(
            sys, "argv", new=["cli", "--stack", arbitrary_stack_name, "--outputs", "--show-secrets"]
        )

        with pytest.raises(SystemExit, match="0"):
            run_cli(stack_config={}, pulumi_program=MagicMock())

        stdout = self.capsys.readouterr().out

        assert stdout == f"{self.plain_key}: {self.plain_value}\n{self.secret_key}: {self.secret_value}\n"

    def test_When_outputs_with_json__Then_prints_single_line_json_object_with_secrets_masked_without_stack_operations(
        self,
    ):
        up_spy = self.mocker.patch.object(Stack, Stack.up.__name__, autospec=True)
        preview_spy = self.mocker.patch.object(Stack, Stack.preview.__name__, autospec=True)
        refresh_spy = self.mocker.patch.object(Stack, Stack.refresh.__name__, autospec=True)
        destroy_spy = self.mocker.patch.object(Stack, Stack.destroy.__name__, autospec=True)
        _ = self.mocker.patch.object(sys, "argv", new=["cli", "--stack", arbitrary_stack_name, "--outputs", "--json"])

        with pytest.raises(SystemExit, match="0") as exc_info:
            run_cli(stack_config={}, pulumi_program=MagicMock())

        stdout = self.capsys.readouterr().out

        assert exc_info.value.code == 0
        assert len(stdout.splitlines()) == 1
        assert json.loads(stdout) == {self.plain_key: self.plain_value, self.secret_key: "[secret]"}
        assert self.secret_value not in stdout
        up_spy.assert_not_called()
        preview_spy.assert_not_called()
        refresh_spy.assert_not_called()
        destroy_spy.assert_not_called()

    def test_When_outputs_with_json_and_show_secrets__Then_secret_values_are_revealed(self):
        _ = self.mocker.patch.object(
            sys, "argv", new=["cli", "--stack", arbitrary_stack_name, "--outputs", "--json", "--show-secrets"]
        )

        with pytest.raises(SystemExit, match="0"):
            run_cli(stack_config={}, pulumi_program=MagicMock())

        stdout = self.capsys.readouterr().out

        assert json.loads(stdout) == {self.plain_key: self.plain_value, self.secret_key: self.secret_value}


def test_Given_dict_and_list_output_values__When_outputs_with_json__Then_values_stay_native_json_structures(
    mocker: MockerFixture, capsys: pytest.CaptureFixture[str], faker: Faker
):
    dict_key = faker.unique.pystr()
    dict_value = {faker.unique.pystr(): [faker.word(), faker.pyint()], faker.unique.pystr(): faker.pybool()}
    list_key = faker.unique.pystr()
    list_value = [faker.word(), {faker.unique.pystr(): faker.pyint()}]
    _patch_stack_with_outputs(
        mocker,
        {
            dict_key: OutputValue(value=dict_value, secret=False),
            list_key: OutputValue(value=list_value, secret=False),
        },
    )
    _ = mocker.patch.object(sys, "argv", new=["cli", "--stack", arbitrary_stack_name, "--outputs", "--json"])

    with pytest.raises(SystemExit, match="0"):
        run_cli(stack_config={}, pulumi_program=MagicMock())

    stdout = capsys.readouterr().out

    assert json.loads(stdout) == {dict_key: dict_value, list_key: list_value}


def test_Given_stack_without_outputs__When_outputs_with_json__Then_prints_empty_json_object(
    mocker: MockerFixture, capsys: pytest.CaptureFixture[str]
):
    _patch_stack_with_outputs(mocker, {})
    _ = mocker.patch.object(sys, "argv", new=["cli", "--stack", arbitrary_stack_name, "--outputs", "--json"])

    with pytest.raises(SystemExit, match="0"):
        run_cli(stack_config={}, pulumi_program=MagicMock())

    stdout = capsys.readouterr().out

    assert stdout == "{}\n"


class TestGivenNoStackWithRequestedName:
    @pytest.fixture(autouse=True)
    def _fake_org_managed_aws_account(self, monkeypatch: pytest.MonkeyPatch, faker: Faker) -> Iterator[None]:
        monkeypatch.delenv("AWS_PROFILE", raising=False)
        monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
        monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
        monkeypatch.setenv("AWS_SESSION_TOKEN", "testing")
        monkeypatch.setenv("AWS_DEFAULT_REGION", utils_module.DEFAULT_AWS_HOME_REGION)
        with mock_aws():
            ssm_client = boto3.client("ssm", region_name=utils_module.DEFAULT_AWS_HOME_REGION)
            _ = ssm_client.put_parameter(Name=ORG_MANAGED_STATE_BUCKET_PARAMETER, Value=faker.slug(), Type="String")
            _ = ssm_client.put_parameter(Name=ORG_MANAGED_STATE_KMS_KEY_PARAMETER, Value=faker.pystr(), Type="String")
            yield

    @staticmethod
    def _cli_log_messages(caplog: pytest.LogCaptureFixture, level: int) -> list[str]:
        return [
            record.getMessage()
            for record in caplog.records
            if record.name == cli_module.logger.name and record.levelno == level
        ]

    @pytest.fixture(autouse=True)
    def _setup(self, mocker: MockerFixture, faker: Faker):
        self.mocker = mocker
        self.stack_config = {
            "proj:pulumi_project_name": faker.slug(),
            "proj:github_repo_name": faker.slug(),
        }
        self.select_stack_spy = mocker.patch.object(
            utils_module,
            utils_module.select_stack.__name__,
            autospec=True,
            side_effect=StackNotFoundError(
                CommandResult(stdout=faker.sentence(), stderr=faker.sentence(), code=faker.pyint(min_value=1))
            ),
        )
        self.create_or_select_stack_spy = mocker.patch.object(
            utils_module, utils_module.create_or_select_stack.__name__, autospec=True
        )

    @pytest.mark.parametrize(
        "action_flags",
        [
            pytest.param(["--outputs"], id="outputs-human-readable-listing"),
            pytest.param(["--outputs", "--json"], id="outputs-json-so-callers-never-parse-an-empty-object"),
            pytest.param(["--cancel"], id="cancel"),
            pytest.param(["--destroy"], id="destroy"),
        ],
    )
    def test_When_action_requiring_prior_deploy__Then_exits_one_logging_error_naming_stack_without_printing_or_creating_it(
        self, action_flags: list[str], capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
    ):
        _ = self.mocker.patch.object(sys, "argv", new=["cli", "--stack", arbitrary_stack_name, *action_flags])

        with pytest.raises(SystemExit, match="1") as exc_info:
            run_cli(stack_config=self.stack_config, pulumi_program=MagicMock())

        stdout = capsys.readouterr().out
        error_messages = self._cli_log_messages(caplog, logging.ERROR)

        assert exc_info.value.code == 1
        assert len(error_messages) == 1
        assert arbitrary_stack_name in error_messages[0]
        assert stdout == ""
        self.create_or_select_stack_spy.assert_not_called()

    @pytest.mark.parametrize(
        "action_flags",
        [
            pytest.param(["--up"], id="up"),
            pytest.param(["--preview"], id="preview"),
            pytest.param(["--refresh"], id="standalone-refresh"),
            pytest.param([], id="no-action-flag-defaults-to-preview"),
        ],
    )
    def test_When_action_valid_before_first_deploy__Then_stack_is_created(self, action_flags: list[str]):
        pulumi_program = MagicMock()
        _ = self.mocker.patch.object(sys, "argv", new=["cli", "--stack", arbitrary_stack_name, *action_flags])

        run_cli(stack_config=self.stack_config, pulumi_program=pulumi_program)

        self.create_or_select_stack_spy.assert_called_once_with(
            arbitrary_stack_name,
            project_name=self.stack_config["proj:pulumi_project_name"],
            program=pulumi_program,
            opts=ANY,
        )
        self.select_stack_spy.assert_not_called()

    def test_When_destroy_with_ignore_missing_stack__Then_exits_zero_logging_info_naming_stack_without_creating_it(
        self, caplog: pytest.LogCaptureFixture
    ):
        _ = self.mocker.patch.object(
            sys, "argv", new=["cli", "--stack", arbitrary_stack_name, "--destroy", "--ignore-missing-stack"]
        )

        with pytest.raises(SystemExit, match="0") as exc_info:
            run_cli(stack_config=self.stack_config, pulumi_program=MagicMock())

        info_messages = self._cli_log_messages(caplog, logging.INFO)

        assert exc_info.value.code == 0
        assert len(info_messages) == 1
        assert arbitrary_stack_name in info_messages[0]
        self.create_or_select_stack_spy.assert_not_called()


class TestGivenAwsProfileRoles:
    @pytest.fixture(autouse=True)
    def _setup(self, faker: Faker, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        self.faker = faker
        _ = isolate_aws_sign_in(monkeypatch, tmp_path)
        monkeypatch.setenv("AWS_ACCESS_KEY_ID", faker.pystr())
        monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", faker.pystr())
        self.profiles_seen_while_loading_stack: list[list[str]] = []

    def _record_profiles_seen_by(self, mocker: MockerFixture, stack_method: str) -> list[list[str]]:
        profiles_seen: list[list[str]] = []

        def record_profiles(*_: object, **__: object) -> object:
            profiles_seen.append(boto3.Session().available_profiles)
            return DEFAULT

        _ = mocker.patch.object(Stack, stack_method, autospec=True, side_effect=record_profiles)
        return profiles_seen

    def _load(self, stack: Stack) -> Callable[..., Stack]:
        def load(**_: object) -> Stack:
            self.profiles_seen_while_loading_stack.append(boto3.Session().available_profiles)
            return stack

        return load

    @pytest.mark.parametrize(
        ("action_flags", "stack_method", "role_kind"),
        [
            pytest.param(["--up"], Stack.up.__name__, AwsRoleKind.DEPLOY, id="up-changes-resources"),
            pytest.param([], Stack.preview.__name__, AwsRoleKind.PREVIEW, id="preview-only-reads"),
            pytest.param(
                ["--refresh"], Stack.refresh.__name__, AwsRoleKind.DEPLOY, id="refresh-without-preview-rewrites-state"
            ),
            pytest.param(
                ["--preview", "--refresh"],
                Stack.preview.__name__,
                AwsRoleKind.PREVIEW,
                id="preview-with-refresh-only-reads",
            ),
        ],
    )
    def test_When_action_runs__Then_stack_loading_and_its_pulumi_command_run_inside_the_role_profiles_for_that_action(
        self, mocker: MockerFixture, action_flags: list[str], stack_method: str, role_kind: AwsRoleKind
    ):
        profile = self.faker.word()
        stack = _select_stack(mocker)
        profiles_seen_by_pulumi = self._record_profiles_seen_by(mocker, stack_method)
        _ = mocker.patch.object(cli_module, cli_module.get_stack.__name__, autospec=True, side_effect=self._load(stack))
        _ = mocker.patch.object(sys, "argv", new=["cli", "--stack", arbitrary_stack_name, *action_flags])
        aws_profile_roles = MagicMock(return_value={profile: random_role_arn(self.faker)})

        run_cli(stack_config={}, pulumi_program=MagicMock(), aws_profile_roles=aws_profile_roles)

        aws_profile_roles.assert_called_once_with(role_kind)
        assert profiles_seen_by_pulumi == [[profile]]
        assert self.profiles_seen_while_loading_stack == [[profile]]

    @pytest.mark.parametrize(
        "action_flags",
        [
            pytest.param(["--destroy"], id="destroy-alone"),
            pytest.param(["--destroy", "--outputs"], id="destroy-with-outputs-still-destroys-before-printing"),
        ],
    )
    def test_When_destroy__Then_stack_loading_and_destroy_run_inside_the_deploy_role_profiles(
        self, mocker: MockerFixture, action_flags: list[str]
    ):
        profile = self.faker.word()
        stack = _select_stack(mocker)
        profiles_seen_by_destroy = self._record_profiles_seen_by(mocker, Stack.destroy.__name__)
        _ = mocker.patch.object(cli_module, cli_module.get_stack.__name__, autospec=True, side_effect=self._load(stack))
        _ = mocker.patch.object(sys, "argv", new=["cli", "--stack", arbitrary_stack_name, *action_flags])
        aws_profile_roles = MagicMock(return_value={profile: random_role_arn(self.faker)})

        with pytest.raises(SystemExit, match="0") as exc_info:
            run_cli(stack_config={}, pulumi_program=MagicMock(), aws_profile_roles=aws_profile_roles)

        assert exc_info.value.code == 0
        aws_profile_roles.assert_called_once_with(AwsRoleKind.DEPLOY)
        assert profiles_seen_by_destroy == [[profile]]
        assert self.profiles_seen_while_loading_stack == [[profile]]

    @pytest.mark.parametrize(
        ("action_flag", "stack_method"),
        [
            pytest.param("--cancel", Stack.cancel.__name__, id="cancel-only-unlocks-the-stack"),
            pytest.param("--outputs", Stack.outputs.__name__, id="outputs-only-read-saved-state"),
        ],
    )
    def test_When_action_starts_no_provider__Then_role_profiles_are_never_requested(
        self, mocker: MockerFixture, action_flag: str, stack_method: str
    ):
        stack_method_spy = mocker.patch.object(Stack, stack_method, autospec=True, return_value={})
        _ = mocker.patch.object(
            cli_module, cli_module.get_stack.__name__, autospec=True, return_value=_select_stack(mocker)
        )
        _ = mocker.patch.object(sys, "argv", new=["cli", "--stack", arbitrary_stack_name, action_flag])
        aws_profile_roles = MagicMock(return_value={self.faker.word(): random_role_arn(self.faker)})

        with pytest.raises(SystemExit, match="0") as exc_info:
            run_cli(stack_config={}, pulumi_program=MagicMock(), aws_profile_roles=aws_profile_roles)

        assert exc_info.value.code == 0
        stack_method_spy.assert_called_once()
        aws_profile_roles.assert_not_called()
