import boto3
from botocore.credentials import EnvProvider
from botocore.credentials import InstanceMetadataProvider


def _caller_credentials_setting(session: boto3.Session) -> dict[str, str]:
    credentials = session.get_credentials()
    assert credentials is not None
    if credentials.method == InstanceMetadataProvider.METHOD:
        return {"credential_source": InstanceMetadataProvider.CANONICAL_NAME}
    return {"credential_source": EnvProvider.CANONICAL_NAME}
