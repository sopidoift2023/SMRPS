"""
Background PDF/ZIP generation and bulk query helpers.

Optimizes N+1 queries for class PDF/broadsheet generation, streams ZIP archives
to temporary files on disk (/tmp) to avoid OOM, and provides a lightweight
thread-backed job runner so large class PDF batches never hit Gunicorn timeouts.
"""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
import os
import tempfile
import threading
import uuid
import zipfile

from django.db import connections

from academics.models import (
    ClassTermInfo,
    StudentAffectiveTraits,
    StudentAttendance,
    StudentPsychomotorTraits,
    StudentResult,
    StudentTermReport,
    Subject,
)
from academics.services import get_cumulative_result_data
from .result_pdf_generator import (
    generate_cumulative_result_pdf,
    generate_student_result_pdf,
)


JOB_DIR = os.path.join(tempfile.gettempdir(), "smrps_pdf_jobs")
os.makedirs(JOB_DIR, exist_ok=True)

_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="pdf-job")
_JOBS_LOCK = threading.Lock()
_JOBS = {}
_JOB_TTL = timedelta(minutes=30)


def build_class_student_results(school_class, session, term):
    """
    Build ranked student result dicts for a class/session/term using bulk queries.
    Returns (students_list, subjects_list, ranked_student_results).
    """
    students = list(
        school_class.students.filter(is_active=True).order_by("last_name", "first_name")
    )
    all_subjects = list(
        Subject.objects.filter(class_subjects__school_class=school_class)
        .distinct()
        .order_by("name")
    )

    # Single bulk query instead of N_students * N_subjects queries
    term_results = StudentResult.objects.filter(
        school_class=school_class,
        academic_session=session,
        term=term,
        student__in=students,
        subject__in=all_subjects,
    ).select_related("subject")

    result_map = {(r.student_id, r.subject_id): r for r in term_results}

    student_results = []
    for student in students:
        scores_by_subject = {}
        total_score = 0
        subject_count = 0

        for subject in all_subjects:
            result = result_map.get((student.id, subject.id))
            if result is not None:
                scores_by_subject[subject.name] = {
                    "ca1": result.ca1,
                    "ca2": result.ca2,
                    "ca3": result.ca3,
                    "ca4": result.ca4,
                    "test1": result.test1,
                    "test2": result.test2,
                    "exam": result.exam,
                    "total": result.total,
                    "grade": result.grade,
                    "remark": result.remark,
                    "subject_position": result.subject_position,
                    "subject_highest": result.subject_highest,
                }
                total_score += result.total
                subject_count += 1
            else:
                scores_by_subject[subject.name] = {
                    "ca1": 0,
                    "ca2": 0,
                    "ca3": 0,
                    "ca4": 0,
                    "test1": 0,
                    "test2": 0,
                    "exam": 0,
                    "total": 0,
                    "grade": "-",
                    "remark": "-",
                    "subject_position": None,
                    "subject_highest": 0,
                }

        average = (total_score / subject_count) if subject_count > 0 else 0
        student_results.append(
            {
                "student_id": student.id,
                "student_obj": student,
                "student": str(student),
                "admission": student.admission_number,
                "subjects": scores_by_subject,
                "total": total_score,
                "average": round(average, 2),
                "subject_count": subject_count,
            }
        )

    student_results.sort(key=lambda x: x["average"], reverse=True)
    current_position = 1
    last_average = None
    for index, result in enumerate(student_results):
        if last_average is not None and result["average"] < last_average:
            current_position = index + 1
        result["position"] = current_position
        last_average = result["average"]

    return students, all_subjects, student_results


def write_comprehensive_zip_to_path(school_class, session, term, dest_path, progress_cb=None):
    """Generate all comprehensive student result PDFs into a ZIP file on disk."""
    students, all_subjects, student_results = build_class_student_results(
        school_class, session, term
    )
    class_info = ClassTermInfo.objects.filter(
        school_class=school_class,
        academic_session=session,
        term=term,
    ).first()

    # Bulk-fetch supplementary records (5 queries total instead of 5 * N_students)
    attendance_map = {
        a.student_id: a
        for a in StudentAttendance.objects.filter(
            student__in=students,
            school_class=school_class,
            academic_session=session,
            term=term,
        )
    }
    affective_map = {
        a.student_id: a
        for a in StudentAffectiveTraits.objects.filter(
            student__in=students,
            school_class=school_class,
            academic_session=session,
            term=term,
        )
    }
    psychomotor_map = {
        p.student_id: p
        for p in StudentPsychomotorTraits.objects.filter(
            student__in=students,
            school_class=school_class,
            academic_session=session,
            term=term,
        )
    }
    term_report_map = {
        t.student_id: t
        for t in StudentTermReport.objects.filter(
            student__in=students,
            school_class=school_class,
            academic_session=session,
            term=term,
        )
    }

    all_term_by_student = {}
    for r in StudentResult.objects.filter(
        student__in=students,
        academic_session=session,
    ).select_related("subject"):
        all_term_by_student.setdefault(r.student_id, {}).setdefault(r.term, {})[
            r.subject.name
        ] = {"total": r.total, "grade": r.grade}

    total = len(student_results)
    if progress_cb:
        progress_cb(0, total)

    with zipfile.ZipFile(dest_path, "w", zipfile.ZIP_DEFLATED) as zip_file:
        for idx, result in enumerate(student_results, start=1):
            student = result["student_obj"]
            pdf_buffer = generate_student_result_pdf(
                school=school_class.school,
                school_class=school_class,
                academic_session=session,
                term=term,
                student_data=result,
                subjects=all_subjects,
                attendance_data=attendance_map.get(student.id),
                affective_traits=affective_map.get(student.id),
                psychomotor_traits=psychomotor_map.get(student.id),
                term_report=term_report_map.get(student.id),
                class_info=class_info,
                all_term_results=all_term_by_student.get(student.id, {}),
            )
            student_name = result["student"].replace(" ", "_")
            admission_num = result["admission"].replace(" ", "_").replace("/", "-")
            filename = f"{student_name}_{admission_num}.pdf"
            zip_file.writestr(filename, pdf_buffer.getvalue())
            if progress_cb:
                progress_cb(idx, total)


def write_cumulative_zip_to_path(school_class, session, dest_path, progress_cb=None):
    """Generate all cumulative student result PDFs into a ZIP file on disk."""
    students = list(
        school_class.students.filter(is_active=True).order_by("last_name", "first_name")
    )
    safe_session = session.name.replace("/", "-")
    total = len(students)
    if progress_cb:
        progress_cb(0, total)

    with zipfile.ZipFile(dest_path, "w", zipfile.ZIP_DEFLATED) as zip_file:
        for idx, student in enumerate(students, start=1):
            results_data, cumulative_stats = get_cumulative_result_data(student, session)
            pdf_buffer = generate_cumulative_result_pdf(
                school_class.school, student, session, results_data, cumulative_stats
            )
            student_name = f"{student.last_name}_{student.first_name}".replace(" ", "_")
            filename = f"{student_name}_{safe_session}_Cumulative.pdf"
            zip_file.writestr(filename, pdf_buffer.getvalue())
            if progress_cb:
                progress_cb(idx, total)


def _cleanup_expired_jobs():
    now = datetime.utcnow()
    expired = []
    with _JOBS_LOCK:
        for job_id, job in list(_JOBS.items()):
            if now - job["created_at"] > _JOB_TTL:
                expired.append(job.get("file_path"))
                _JOBS.pop(job_id, None)
    for path in expired:
        if path and os.path.exists(path):
            try:
                os.remove(path)
            except OSError:
                pass


def start_pdf_job(user_id, filename, worker_fn):
    """Submit a background PDF/ZIP job and return its job_id."""
    _cleanup_expired_jobs()
    job_id = uuid.uuid4().hex
    fd, dest_path = tempfile.mkstemp(prefix=f"pdf_{job_id}_", suffix=".zip", dir=JOB_DIR)
    os.close(fd)

    with _JOBS_LOCK:
        _JOBS[job_id] = {
            "id": job_id,
            "user_id": user_id,
            "status": "pending",
            "progress": 0,
            "total": 0,
            "filename": filename,
            "file_path": dest_path,
            "error": None,
            "created_at": datetime.utcnow(),
        }

    def _update_progress(done, total):
        with _JOBS_LOCK:
            job = _JOBS.get(job_id)
            if job:
                job["status"] = "running"
                job["progress"] = done
                job["total"] = total

    def _run():
        try:
            with _JOBS_LOCK:
                if job_id in _JOBS:
                    _JOBS[job_id]["status"] = "running"
            worker_fn(dest_path, _update_progress)
            with _JOBS_LOCK:
                if job_id in _JOBS:
                    _JOBS[job_id]["status"] = "ready"
        except Exception as exc:
            with _JOBS_LOCK:
                if job_id in _JOBS:
                    _JOBS[job_id]["status"] = "error"
                    _JOBS[job_id]["error"] = str(exc)
            if os.path.exists(dest_path):
                try:
                    os.remove(dest_path)
                except OSError:
                    pass
        finally:
            connections.close_all()

    _EXECUTOR.submit(_run)
    return job_id


def get_pdf_job(job_id, user_id):
    """Return a copy of the job dict if it exists and belongs to user_id."""
    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
        if not job or job["user_id"] != user_id:
            return None
        return dict(job)
