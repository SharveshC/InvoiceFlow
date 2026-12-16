from celery import shared_task
from django.utils import timezone

from .models import AuditLog, IngestionJob
from .parsers import ingest_csv_for_job
from .reconciler import reconcile_transaction


@shared_task(bind=True)
def process_ingestion_job(self, job_id, actor_id=None):
    job = IngestionJob.objects.select_related("company").get(id=job_id)
    job.status = "PROCESSING"
    job.error_log = ""
    job.save(update_fields=["status", "error_log"])

    try:
        with open(job.file_path, "rb") as f:
            raw_bytes = f.read()

        created_transactions = ingest_csv_for_job(job, raw_bytes)

        suggested_count = 0
        for tx in created_transactions:
            if tx.transaction_type == "CREDIT":
                matches = reconcile_transaction(tx)
                if matches:
                    suggested_count += 1

        job.status = "COMPLETED"
        job.completed_at = timezone.now()
        job.save(update_fields=["status", "completed_at"])

        if actor_id:
            AuditLog.objects.create(
                company=job.company,
                actor_id=actor_id,
                action="BATCH_INGESTED",
                target_type="IngestionJob",
                target_id=job.id,
                metadata={
                    "file_name": job.file_name,
                    "total_rows": job.total_rows,
                    "processed_rows": job.processed_rows,
                    "duplicates_skipped": job.duplicates_skipped,
                    "suggested_matches": suggested_count,
                },
            )

        return {
            "job_id": job.id,
            "status": job.status,
            "processed_rows": job.processed_rows,
            "duplicates_skipped": job.duplicates_skipped,
        }
    except Exception as exc:
        job.status = "FAILED"
        job.error_log = str(exc)
        job.completed_at = timezone.now()
        job.save(update_fields=["status", "error_log", "completed_at"])
        raise
