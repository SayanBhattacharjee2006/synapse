import json
from pydantic import ValidationError
from pathlib import Path
from .schema import DataSetSchema
from app.core.logging import logger


def validate_dataset(json_path: str):
    file_path = Path(json_path)

    if not file_path.exists():
        logger.bind(
            json_path=str(json_path),
            error_reason = "Dataset file not found"
        ).error("dataset.validation.error")

        raise FileNotFoundError(f"Dataset file not found: {file_path}")

    valid_inputs = []
    valid_outputs = []
    invalid_rows = []

    logger.bind(
        json_path = str(json_path)
    ).info("dataset.validation.started")

    with open(file_path, "r", encoding="utf-8") as file:
        for line_number, line in enumerate(file, start = 1):

            line = line.strip()

            if not line:
                continue

            try:
                data = json.loads(line)
                validated_data = DataSetSchema.model_validate(data)

                inputs = {
                    "question" : validated_data.question
                }

                outputs = {
                    "expected_route": validated_data.expected_route.value,
                    "reference_answer": validated_data.reference_answer,
                    "reference_evidence": validated_data.reference_evidence.model_dump() 
                    if validated_data.reference_evidence else None
                }

                valid_inputs.append(inputs)
                valid_outputs.append(outputs)

            except (json.JSONDecodeError, ValidationError) as e:
                error = f"Row {line_number}: {str(e)}"
                invalid_rows.append(error)

                logger.bind(
                    json_path=str(json_path),
                    error_reason=error,
                ).error("dataset.validation.error")

    if invalid_rows:
        raise ValueError(
            f"Dataset validation failed: {len(invalid_rows)} invalid row(s) "
            f"found in {file_path}.\n"
            + "\n".join(invalid_rows)
        )

    if not valid_inputs:
        raise ValueError(
            f"Dataset contains no evaluation cases: {file_path}"
        )

    logger.bind(
        json_path = str(json_path),
        details = f"valid inputs = {len(valid_inputs)}"
    ).info("dataset.validation.complete")

    return valid_inputs, valid_outputs
