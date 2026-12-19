import json
import hashlib
from app.core.logging import logger
from langsmith import Client

def get_dataset_name(
        dataset_name: str,
        validated_inputs,
        validated_outputs
    ):

    dataset_content = {
        "inputs": validated_inputs,
        "outputs": validated_outputs,
    }

    serialized = json.dumps(
        dataset_content,
        sort_keys=True,
        ensure_ascii=False,
    )

    dataset_hash = hashlib.sha256(serialized.encode("utf-8")).hexdigest()[:8]

    versioned_dataset_name = f"{dataset_name}-{dataset_hash}"

    return versioned_dataset_name

def upload_dataset(
    dataset_name: str,
    validated_inputs,
    validated_outputs,
):

    versioned_dataset_name = dataset_name  # Initialize with the original name in case of early failure
    dataset_id = None

    try:
        versioned_dataset_name = get_dataset_name(dataset_name, validated_inputs, validated_outputs)
        logger.bind(
            dataset_name=dataset_name,
        ).info("dataset.upload.started")

        client = Client()

        if client.has_dataset(dataset_name=versioned_dataset_name):
            logger.bind(
                dataset_name=versioned_dataset_name,
                error_details=f"Dataset with name {versioned_dataset_name} already exists",
            ).info("dataset.upload.already_exists")
            return {
                "status": "already_exists",
                "dataset_name": versioned_dataset_name,
                "dataset_id": None,
                "error": None,
            }

        dataset = client.create_dataset(
            dataset_name=versioned_dataset_name,
        )

        dataset_id = str(dataset.id)

        client.create_examples(
            inputs=validated_inputs,
            outputs=validated_outputs,
            dataset_id=dataset.id,
        )

        logger.bind(
            dataset_name=versioned_dataset_name,
        ).info("dataset.upload.complete")

        return {
            "status": "uploaded",
            "dataset_name": versioned_dataset_name,
            "dataset_id": dataset_id,
            "error": None,
        }

    except Exception as e:
        logger.bind(
            dataset_name=versioned_dataset_name,
            error_reason=str(e),
        ).exception("dataset.upload.error")

        return {
            "status": "failed",
            "dataset_name": versioned_dataset_name,
            "dataset_id": dataset_id,
            "error": str(e),
        }
