"""VIU student permissions must be enforced even for direct API callers."""

from unittest.mock import AsyncMock, patch

import pytest
from sqlmodel import select

from app.db.models import FileType, JobPriority, PrinterRole, PrintJobState, User
from tests.factories import build_file, build_model, build_print_job, build_printer
from tests.integration.api.v1.printers._helpers import grant_printer, user_headers


@pytest.fixture
def lab(db_session):
    printer = build_printer(db_session)
    owner = user_headers(db_session, "lab-owner")
    peer = user_headers(db_session, "lab-peer")
    for name in ("lab-owner", "lab-peer"):
        grant_printer(db_session, name, printer, PrinterRole.PRINT)
    user = db_session.exec(select(User).where(User.username == "lab-owner")).one()
    model = build_model(db_session, name="Lab model")
    artifact = build_file(
        db_session, model, filename="lab.gcode", file_type=FileType.GCODE
    )
    return printer, owner, peer, user, model, artifact


class TestViuPermissions:
    def test_student_cannot_delete_library_artifacts(self, client, lab):
        _, owner, _, _, model, artifact = lab
        for url in (
            f"/api/v1/models/{model.id}",
            f"/api/v1/models/{model.id}/files/{artifact.id}",
            f"/api/v1/models/{model.id}/files/{artifact.id}/revision",
        ):
            response = client.delete(url, headers=owner)
            assert response.status_code == 403
            assert response.json()["detail"] == "admin_required"

    def test_student_cannot_read_admin_audit(self, client, lab):
        _, owner, _, _, _, _ = lab
        assert client.get("/api/v1/admin/audit", headers=owner).status_code == 403

    def test_queue_cancel_retains_history(self, client, db_session, lab):
        printer, owner, peer, user, _, artifact = lab
        job = build_print_job(
            db_session,
            artifact,
            printer_id=printer.id,
            requested_by=user.id,
            state=PrintJobState.QUEUED,
        )
        url = f"/api/v1/fleet/queue/{job.id}"
        assert client.delete(url, headers=peer).status_code == 403
        assert client.delete(url, headers=owner).status_code == 200
        db_session.refresh(job)
        assert job.state == PrintJobState.CANCELLED
        assert job.deleted_at is None
        assert job.requested_by == user.id

    def test_active_cancel_rejects_unowned_or_mismatched_job(
        self, client, db_session, lab
    ):
        printer, owner, peer, user, _, artifact = lab
        job = build_print_job(
            db_session,
            artifact,
            printer_id=printer.id,
            requested_by=user.id,
            state=PrintJobState.PRINTING,
            remote_filename="lab.gcode",
        )
        url = f"/api/v1/printers/{printer.id}/cancel"
        with (
            patch(
                "app.modules.printing.printer_provider.MoonrakerProvider.cancel",
                new_callable=AsyncMock,
            ) as cancel,
            patch(
                "app.modules.printing.printer_provider.MoonrakerProvider.query_status",
                new_callable=AsyncMock,
            ) as query,
        ):
            assert client.post(url, headers=peer).status_code == 403
            cancel.assert_not_called()
            query.return_value = {
                "result": {
                    "status": {
                        "print_stats": {
                            "filename": "different.gcode",
                            "state": "printing",
                        }
                    }
                }
            }
            assert client.post(url, headers=owner).status_code == 409
            cancel.assert_not_called()
            query.return_value["result"]["status"]["print_stats"]["filename"] = (
                "lab.gcode"
            )
            assert client.post(url, headers=owner).status_code == 200
            cancel.assert_awaited_once()
        db_session.refresh(job)
        assert job.state == PrintJobState.CANCELLED
        assert job.deleted_at is None

    def test_active_cancel_rejects_missing_job(self, client, lab):
        printer, owner, _, _, _, _ = lab

        response = client.post(f"/api/v1/printers/{printer.id}/cancel", headers=owner)

        assert response.status_code == 403
        assert response.json()["detail"] == "print_job_not_owned"

    def test_active_cancel_rejects_ambiguous_jobs(self, client, db_session, lab):
        printer, owner, _, user, _, artifact = lab
        build_print_job(
            db_session,
            artifact,
            printer_id=printer.id,
            requested_by=user.id,
            state=PrintJobState.PRINTING,
            remote_filename="lab.gcode",
        )
        build_print_job(
            db_session,
            artifact,
            printer_id=printer.id,
            requested_by=user.id,
            state=PrintJobState.PAUSED,
            remote_filename="lab.gcode",
        )

        response = client.post(f"/api/v1/printers/{printer.id}/cancel", headers=owner)

        assert response.status_code == 403
        assert response.json()["detail"] == "print_job_not_owned"

    @pytest.mark.parametrize("remote_state", ["standby", "complete", "error"], ids=str)
    def test_active_cancel_rejects_inactive_remote_job(
        self, client, db_session, lab, remote_state
    ):
        printer, owner, _, user, _, artifact = lab
        job = build_print_job(
            db_session,
            artifact,
            printer_id=printer.id,
            requested_by=user.id,
            state=PrintJobState.PRINTING,
            remote_filename="lab.gcode",
        )
        with patch(
            "app.modules.printing.printer_provider.MoonrakerProvider.query_status",
            new_callable=AsyncMock,
            return_value={
                "result": {
                    "status": {
                        "print_stats": {
                            "filename": "lab.gcode",
                            "state": remote_state,
                        }
                    }
                }
            },
        ):
            response = client.post(
                f"/api/v1/printers/{printer.id}/cancel", headers=owner
            )

        assert response.status_code == 409
        assert response.json()["detail"] == "print_job_identity_mismatch"
        db_session.refresh(job)
        assert job.state == PrintJobState.PRINTING

    def test_queue_peer_cannot_change_priority(self, client, db_session, lab):
        printer, _, peer, user, _, artifact = lab
        job = build_print_job(
            db_session,
            artifact,
            printer_id=printer.id,
            requested_by=user.id,
            state=PrintJobState.QUEUED,
            priority=JobPriority.NORMAL,
        )

        response = client.patch(
            f"/api/v1/fleet/queue/{job.id}", headers=peer, json={"priority": "rush"}
        )

        assert response.status_code == 403
        assert response.json()["detail"] == "print_job_not_owned"
        db_session.refresh(job)
        assert job.priority == JobPriority.NORMAL
