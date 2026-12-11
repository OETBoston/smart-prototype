from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field


class PolicyApplierConfig(BaseModel):
    """Configuration for the policy applier step"""

    # Postgres DB export settings
    db_name: str
    db_schema: str
    job_name: str
    job_description: str

    # Source job ids
    class Jobs(BaseModel):
        curb_segmenter: UUID | Literal["auto"] | None = Field(None)
        # Which sign-reader run to apply. None applies ALL sign-reader jobs in the
        # schema, which duplicates readings when a sign appears in multiple jobs.
        sign_reader: UUID | Literal["auto"] | None = Field(None)

    source_jobs: Jobs

    # Process parameters
    default_parking_anytime: bool
    # Stop an active policy at the first sign of a colliding policy
    # (see handler_utils/collision.py). False keeps policies running until
    # their own closing sign or the end of the blockface.
    stop_on_collision: bool = True
    write_to_csv: bool = False
    csv_file_path: str = "curb_policy_output.csv"
