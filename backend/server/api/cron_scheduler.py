import asyncio
import json
from random import random
from typing import Any, cast

import structlog

from server.api import config
from server.api.encryption.context import set_encryption_context
from server.api.feature_flags import IS_POSTGRES_OR_GRPC_BACKEND
from server.api.models.run import create_valid_run
from server.api.schema import Cron
from server.api.serde import json_loads
from server.api.utils import next_cron_date
from server.api.utils.config import run_in_executor
from server.api.worker_runtime import set_auth_ctx_for_run
from server.runtime.database import connect
from server.runtime.retry import retry_db

if IS_POSTGRES_OR_GRPC_BACKEND:
    from server.api.grpc.ops import Crons
else:
    from server.runtime.ops import Crons

logger = structlog.stdlib.get_logger(__name__)

SLEEP_TIME = config.CRON_SCHEDULER_SLEEP_TIME
BATCH_SIZE = config.CRON_SCHEDULER_BATCH_SIZE


def get_metadata_from_payload(
    cron: Cron,
    run_payload: dict[str, Any],
) -> dict[str, Any]:
    cron_metadata = cron.get("metadata", {}) or {}
    if not isinstance(cron_metadata, dict):
        try:
            cron_metadata = json_loads(cron_metadata)
            if not isinstance(cron_metadata, dict):
                logger.warning(
                    f"Parsed cron metadata is not a dict: {type(cron_metadata)}. Will ignore.",
                )
                cron_metadata = {}
        except (json.JSONDecodeError, TypeError, AttributeError) as e:
            logger.warning(f"Failed to parse cron metadata: {e}. Will ignore.")
            cron_metadata = {}

    existing_metadata = run_payload.get("metadata", {})
    return {**cron_metadata, **existing_metadata}


def batch_was_full(claimed: int) -> bool:
    return BATCH_SIZE > 0 and claimed >= BATCH_SIZE


@retry_db
async def cron_scheduler():
    logger.info("Starting cron scheduler")
    while True:
        try:
            claimed = 0
            async with connect() as conn:
                async for cron, enc_ctx in Crons.next(conn):
                    claimed += 1
                    on_run_completed = cron.get("on_run_completed")

                    run_payload = cron["payload"]
                    if not isinstance(run_payload, dict):
                        run_payload = json_loads(run_payload)
                    run_payload = cast("dict", run_payload)

                    set_encryption_context(enc_ctx or {})

                    if on_run_completed == "keep":
                        run_payload.setdefault("on_completion", "keep")

                    run_payload["metadata"] = get_metadata_from_payload(
                        cron,
                        run_payload,
                    )

                    async with set_auth_ctx_for_run(
                        run_payload,
                        user_id=cron["user_id"],
                    ):
                        logger.debug(f"Scheduling cron run {cron}")
                        try:
                            cron_id = str(cron["cron_id"])
                            if run_payload.get("context"):
                                # Cron persistence and set_auth_ctx_for_run write these into configurable, which create_valid_run rejects next to context.
                                configurable = run_payload["config"]["configurable"]
                                configurable.pop("cron_id", None)
                                configurable.pop("langgraph_auth_user", None)
                            run = await create_valid_run(
                                conn,
                                thread_id=(
                                    str(cron.get("thread_id")) if cron.get("thread_id") else None
                                ),
                                payload=run_payload,
                                headers={},
                                cron_id=cron_id,
                            )
                            if not run:
                                logger.error(
                                    "Run not created for cron_id={} payload".format(
                                        cron["cron_id"],
                                    ),
                                )
                        except Exception:
                            logger.exception(
                                "Error scheduling cron run cron_id={}".format(
                                    cron["cron_id"],
                                ),
                            )
                        # gRPC/Postgres path: next_run_date is advanced
                        # atomically in Go's Crons.Next() to prevent
                        # concurrent schedulers from claiming the same cron.
                        if not IS_POSTGRES_OR_GRPC_BACKEND:
                            next_run_date = await run_in_executor(
                                None,
                                next_cron_date,
                                cron["schedule"],
                                cron["now"],
                                cron.get("timezone"),
                            )
                            await Crons.set_next_run_date(
                                conn,
                                cron["cron_id"],
                                next_run_date,
                            )

            if not batch_was_full(claimed):
                await asyncio.sleep(SLEEP_TIME)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Error in cron_scheduler")
            await asyncio.sleep(SLEEP_TIME + random())
