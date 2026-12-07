import logging
from typing import List, Optional, Dict, Any
from uuid import UUID, uuid4
from datetime import datetime, date, timedelta, timezone
import httpx

from app.core.config import settings
from app.schemas.workout import (
    WorkoutSessionResponse, SessionExerciseResponse, ExerciseLogResponse,
    WorkoutFeedbackResponse, ExerciseLogInput, CompleteSessionRequest
)
from app.schemas.exercise import ExerciseResponse
from app.services.exercise_service import ExerciseService
from app.services.profile_service import ProfileService

logger = logging.getLogger(__name__)

# In-memory session store (backed & hydrated from Supabase PostgreSQL)
_PLANS_STORE: Dict[UUID, Dict[str, Any]] = {}
_SESSIONS_STORE: Dict[UUID, Dict[str, Any]] = {}
_LOGS_STORE: Dict[UUID, List[Dict[str, Any]]] = {}  # session_exercise_id -> logs
_SCHEDULE_STORE: Dict[UUID, List[Dict[str, Any]]] = {}  # user_id -> schedule entries

_SLUG_TO_DB_ID: Dict[str, str] = {}
_DB_ID_TO_EXERCISE: Dict[str, ExerciseResponse] = {}


def _supabase_enabled() -> bool:
    return bool(
        settings.SUPABASE_URL
        and not settings.SUPABASE_URL.startswith("https://mock")
        and settings.SUPABASE_SERVICE_ROLE_KEY
    )


def _supabase_headers(prefer: str = "return=representation") -> Dict[str, str]:
    return {
        "apikey": settings.SUPABASE_SERVICE_ROLE_KEY or "",
        "Authorization": f"Bearer {settings.SUPABASE_SERVICE_ROLE_KEY or ''}",
        "Content-Type": "application/json",
        "Prefer": prefer,
    }


def _ensure_exercise_db_maps():
    if _SLUG_TO_DB_ID and _DB_ID_TO_EXERCISE:
        return
    catalog_by_slug = {e.slug: e for e in ExerciseService._build_catalog()}
    if not _supabase_enabled():
        return
    try:
        url = f"{settings.SUPABASE_URL.rstrip('/')}/rest/v1/exercises?select=id,slug&limit=500"
        with httpx.Client(timeout=5.0) as client:
            res = client.get(url, headers=_supabase_headers())
            if res.status_code == 200:
                for row in res.json():
                    slug = row.get("slug")
                    db_id = str(row.get("id"))
                    if slug in catalog_by_slug:
                        _SLUG_TO_DB_ID[slug] = db_id
                        _DB_ID_TO_EXERCISE[db_id] = catalog_by_slug[slug]
    except Exception as e:
        logger.warning(f"Failed to load exercise UUID mapping from Supabase: {e}")


def _db_request(method: str, path: str, json_body: Any = None, prefer: str = "return=representation"):
    if not _supabase_enabled():
        return None
    try:
        url = f"{settings.SUPABASE_URL.rstrip('/')}/rest/v1/{path}"
        with httpx.Client(timeout=6.0) as client:
            res = client.request(method, url, json=json_body, headers=_supabase_headers(prefer))
            if res.status_code >= 400:
                logger.warning(f"Supabase {method} {path} returned {res.status_code}: {res.text[:300]}")
                return None
            return res.json() if res.text else []
    except Exception as e:
        logger.warning(f"Supabase {method} {path} error: {e}")
        return None


def _parse_dt(val: Any) -> Optional[datetime]:
    if val is None or isinstance(val, datetime):
        return val
    try:
        return datetime.fromisoformat(str(val).replace("Z", "+00:00"))
    except Exception:
        return None


def _parse_date(val: Any) -> date:
    if isinstance(val, date) and not isinstance(val, datetime):
        return val
    if isinstance(val, datetime):
        return val.date()
    return date.fromisoformat(str(val)[:10])


class WorkoutService:
    @classmethod
    def _hydrate_user_from_db(cls, user_id: UUID):
        if not _supabase_enabled():
            return
        _ensure_exercise_db_maps()
        catalog_by_slug = {e.slug: e for e in ExerciseService._build_catalog()}
        fallback_ex = next(iter(catalog_by_slug.values()), None)

        rows = _db_request(
            "GET",
            f"workout_sessions?user_id=eq.{user_id}&select=*,session_exercises(*,exercise_logs(*)),feedback(*)"
        )
        if rows:
            # Remove stale cached sessions for this user and rebuild from DB truth
            stale_ids = [sid for sid, s in _SESSIONS_STORE.items() if s.get("user_id") == user_id]
            for sid in stale_ids:
                _SESSIONS_STORE.pop(sid, None)

            for r in rows:
                sid = UUID(str(r["id"]))
                raw_exercises = sorted(
                    r.get("session_exercises") or [],
                    key=lambda x: x.get("exercise_order", 0)
                )
                session_exercises = []
                for se in raw_exercises:
                    db_ex_id = str(se.get("exercise_id"))
                    ex_obj = _DB_ID_TO_EXERCISE.get(db_ex_id) or fallback_ex
                    if not ex_obj:
                        continue
                    raw_logs = sorted(
                        se.get("exercise_logs") or [],
                        key=lambda x: x.get("set_number", 0)
                    )
                    parsed_logs = [
                        {
                            "id": UUID(str(lg["id"])),
                            "session_exercise_id": UUID(str(lg["session_exercise_id"])),
                            "user_id": UUID(str(lg["user_id"])),
                            "set_number": lg["set_number"],
                            "weight_kg": float(lg.get("weight_kg") or 0.0),
                            "reps_performed": lg.get("reps_performed"),
                            "duration_seconds": lg.get("duration_seconds"),
                            "rpe": lg.get("rpe"),
                            "logged_at": _parse_dt(lg.get("logged_at")) or datetime.now(timezone.utc),
                        }
                        for lg in raw_logs
                    ]
                    session_exercises.append({
                        "id": UUID(str(se["id"])),
                        "session_id": sid,
                        "exercise_id": ex_obj.id,
                        "exercise": ex_obj,
                        "exercise_order": se["exercise_order"],
                        "target_sets": se["target_sets"],
                        "target_reps": se.get("target_reps"),
                        "target_duration_secs": se.get("target_duration_secs"),
                        "target_rest_secs": se.get("target_rest_secs") or 60,
                        "is_completed": bool(se.get("is_completed", False)),
                        "logs": parsed_logs,
                    })

                fb_raw = r.get("feedback")
                if isinstance(fb_raw, list):
                    fb_raw = fb_raw[0] if fb_raw else None
                parsed_fb = None
                if fb_raw:
                    parsed_fb = {
                        "id": UUID(str(fb_raw["id"])),
                        "session_id": sid,
                        "user_id": UUID(str(fb_raw["user_id"])),
                        "energy_rating": fb_raw["energy_rating"],
                        "difficulty_rating": fb_raw["difficulty_rating"],
                        "soreness_level": fb_raw["soreness_level"],
                        "user_comment": fb_raw.get("user_comment"),
                        "created_at": _parse_dt(fb_raw.get("created_at")) or datetime.now(timezone.utc),
                    }

                _SESSIONS_STORE[sid] = {
                    "id": sid,
                    "user_id": UUID(str(r["user_id"])),
                    "plan_id": UUID(str(r["plan_id"])) if r.get("plan_id") else None,
                    "title": r["title"],
                    "focus_area": r["focus_area"],
                    "planned_duration_mins": r["planned_duration_mins"],
                    "scheduled_time": _parse_dt(r.get("scheduled_time")),
                    "completed_at": _parse_dt(r.get("completed_at")),
                    "status": r["status"],
                    "perceived_exertion": r.get("perceived_exertion"),
                    "notes": r.get("notes"),
                    "exercises": session_exercises,
                    "feedback": parsed_fb,
                    "created_at": _parse_dt(r.get("created_at")) or datetime.now(timezone.utc),
                }

        sched_rows = _db_request(
            "GET",
            f"schedule_entries?user_id=eq.{user_id}&select=*&order=scheduled_date.asc"
        )
        if sched_rows:
            _SCHEDULE_STORE[user_id] = [
                {
                    "id": UUID(str(sr["id"])),
                    "user_id": UUID(str(sr["user_id"])),
                    "session_id": UUID(str(sr["session_id"])) if sr.get("session_id") else None,
                    "scheduled_date": _parse_date(sr["scheduled_date"]),
                    "entry_type": sr["entry_type"],
                    "title": sr["title"],
                    "is_rest_day": bool(sr.get("is_rest_day", False)),
                    "is_completed": bool(sr.get("is_completed", False)),
                    "created_at": _parse_dt(sr.get("created_at")) or datetime.now(timezone.utc),
                }
                for sr in sched_rows
            ]

    @classmethod
    def _hydrate_session_from_db(cls, session_id: UUID, user_id: UUID):
        cls._hydrate_user_from_db(user_id)

    @classmethod
    def generate_weekly_plan(cls, user_id: UUID) -> List[WorkoutSessionResponse]:
        """
        Rule-based workout generator aware of age, equipment, time, and goals.
        Generates a 7-day periodized training block.
        """
        prefs = ProfileService.get_preferences(user_id)
        if not prefs:
            raise ValueError("Onboarding preferences must be completed before generating a workout plan.")

        _ensure_exercise_db_maps()

        age_group = prefs.age_group
        level = prefs.experience_level
        goals = prefs.fitness_goals
        equipment = prefs.available_equipment or ["bodyweight"]
        time_mins = prefs.time_availability_mins
        preferred_days = set(prefs.preferred_days)

        plan_id = uuid4()
        now = datetime.now(timezone.utc)
        today = date.today()
        start_of_week = today - timedelta(days=today.weekday())
        end_of_week = start_of_week + timedelta(days=6)

        generated_sessions = []
        schedule_entries = []

        split_themes = [
            ("Push & Upper Body", ["chest", "anterior_deltoids", "triceps"]),
            ("Pull & Back Mechanics", ["lats", "rhomboids", "biceps"]),
            ("Lower Body Posterior Chain", ["glutes", "hamstrings", "quadriceps"]),
            ("Full Body & Athletic Conditioning", ["quadriceps", "chest", "core", "lats"]),
            ("Upper Body Hypertrophy", ["chest", "lats", "lateral_deltoids"]),
            ("Legs & Core Stability", ["quadriceps", "hamstrings", "calves", "core"]),
            ("Aerobic Conditioning & Mobility", ["cardiovascular", "core", "mobility"])
        ]

        active_day_index = 0
        db_sessions_payload = []
        db_session_exercises_payload = []
        db_schedule_payload = []

        for day_offset in range(7):
            cur_date = start_of_week + timedelta(days=day_offset)
            day_num = cur_date.isoweekday()  # 1 = Mon, 7 = Sun
            is_active = day_num in preferred_days

            if is_active:
                theme_title, target_muscles = split_themes[active_day_index % len(split_themes)]
                active_day_index += 1

                selected_exercises = cls._select_exercises_for_session(
                    target_muscles=target_muscles,
                    age_group=age_group,
                    equipment=equipment,
                    time_mins=time_mins,
                    level=level
                )

                session_id = uuid4()
                session_exercises = []
                for order, ex in enumerate(selected_exercises, start=1):
                    se_id = uuid4()
                    if age_group == "minor_under_18":
                        target_sets = 3
                        target_reps = 10
                        target_rest = 60
                    elif age_group == "senior_65_plus":
                        target_sets = 2
                        target_reps = 12
                        target_rest = 90
                    else:
                        target_sets = 4 if "strength" in goals else 3
                        target_reps = 6 if "strength" in goals and ex.category == "strength" else 10
                        target_rest = 75

                    se_data = {
                        "id": se_id,
                        "session_id": session_id,
                        "exercise_id": ex.id,
                        "exercise": ex,
                        "exercise_order": order,
                        "target_sets": target_sets,
                        "target_reps": target_reps,
                        "target_duration_secs": None,
                        "target_rest_secs": target_rest,
                        "is_completed": False,
                        "logs": []
                    }
                    session_exercises.append(se_data)

                    db_ex_uuid = _SLUG_TO_DB_ID.get(ex.slug)
                    if db_ex_uuid:
                        db_session_exercises_payload.append({
                            "id": str(se_id),
                            "session_id": str(session_id),
                            "exercise_id": db_ex_uuid,
                            "exercise_order": order,
                            "target_sets": target_sets,
                            "target_reps": target_reps,
                            "target_duration_secs": None,
                            "target_rest_secs": target_rest,
                            "is_completed": False,
                        })

                sched_dt = datetime.combine(cur_date, datetime.min.time()).replace(tzinfo=timezone.utc)
                session_data = {
                    "id": session_id,
                    "user_id": user_id,
                    "plan_id": plan_id,
                    "title": f"Day {day_num}: {theme_title}",
                    "focus_area": ", ".join(target_muscles[:2]).title(),
                    "planned_duration_mins": time_mins,
                    "scheduled_time": sched_dt,
                    "completed_at": None,
                    "status": "scheduled",
                    "perceived_exertion": None,
                    "notes": f"Programmed for {level.capitalize()} ({age_group}).",
                    "exercises": session_exercises,
                    "feedback": None,
                    "created_at": now
                }
                _SESSIONS_STORE[session_id] = session_data
                generated_sessions.append(WorkoutSessionResponse(**session_data))

                db_sessions_payload.append({
                    "id": str(session_id),
                    "user_id": str(user_id),
                    "plan_id": str(plan_id),
                    "title": session_data["title"],
                    "focus_area": session_data["focus_area"],
                    "planned_duration_mins": time_mins,
                    "scheduled_time": sched_dt.isoformat(),
                    "completed_at": None,
                    "status": "scheduled",
                    "perceived_exertion": None,
                    "notes": session_data["notes"],
                    "created_at": now.isoformat(),
                })

                sched_id = uuid4()
                schedule_entries.append({
                    "id": sched_id,
                    "user_id": user_id,
                    "session_id": session_id,
                    "scheduled_date": cur_date,
                    "entry_type": "workout",
                    "title": theme_title,
                    "is_rest_day": False,
                    "is_completed": False,
                    "created_at": now
                })
                db_schedule_payload.append({
                    "id": str(sched_id),
                    "user_id": str(user_id),
                    "session_id": str(session_id),
                    "scheduled_date": cur_date.isoformat(),
                    "entry_type": "workout",
                    "title": theme_title,
                    "is_rest_day": False,
                    "is_completed": False,
                    "created_at": now.isoformat(),
                })
            else:
                sched_id = uuid4()
                schedule_entries.append({
                    "id": sched_id,
                    "user_id": user_id,
                    "session_id": None,
                    "scheduled_date": cur_date,
                    "entry_type": "rest_day",
                    "title": "Active Recovery & Mobility",
                    "is_rest_day": True,
                    "is_completed": False,
                    "created_at": now
                })
                db_schedule_payload.append({
                    "id": str(sched_id),
                    "user_id": str(user_id),
                    "session_id": None,
                    "scheduled_date": cur_date.isoformat(),
                    "entry_type": "rest_day",
                    "title": "Active Recovery & Mobility",
                    "is_rest_day": True,
                    "is_completed": False,
                    "created_at": now.isoformat(),
                })

        _SCHEDULE_STORE[user_id] = schedule_entries

        # Persist weekly cycle to Supabase PostgreSQL
        if _supabase_enabled():
            _db_request("DELETE", f"schedule_entries?user_id=eq.{user_id}")
            _db_request("DELETE", f"workout_sessions?user_id=eq.{user_id}&status=neq.completed")
            _db_request("POST", "workout_plans", [{
                "id": str(plan_id),
                "user_id": str(user_id),
                "title": f"Weekly Periodized Cycle ({start_of_week.isoformat()})",
                "cycle_type": "weekly",
                "start_date": start_of_week.isoformat(),
                "end_date": end_of_week.isoformat(),
                "status": "active",
                "metadata": {"age_group": age_group, "experience_level": level},
                "created_at": now.isoformat(),
                "updated_at": now.isoformat(),
            }], prefer="resolution=merge-duplicates")
            if db_sessions_payload:
                _db_request("POST", "workout_sessions", db_sessions_payload, prefer="resolution=merge-duplicates")
            if db_session_exercises_payload:
                _db_request("POST", "session_exercises", db_session_exercises_payload, prefer="resolution=merge-duplicates")
            if db_schedule_payload:
                _db_request("POST", "schedule_entries", db_schedule_payload, prefer="resolution=merge-duplicates")

        return generated_sessions

    @classmethod
    def _select_exercises_for_session(
        cls,
        target_muscles: List[str],
        age_group: str,
        equipment: List[str],
        time_mins: int,
        level: str
    ) -> List[ExerciseResponse]:
        if time_mins <= 20:
            count = 3
        elif time_mins <= 35:
            count = 4
        elif time_mins <= 50:
            count = 5
        else:
            count = 6

        catalog = ExerciseService._build_catalog()
        valid = []

        for e in catalog:
            if age_group not in e.suitable_age_groups:
                continue
            if e.equipment_needed and not any(eq in equipment or eq == "bodyweight" for eq in e.equipment_needed):
                continue
            if any(tm in e.primary_muscles or tm in e.secondary_muscles for tm in target_muscles):
                valid.append(e)

        if len(valid) < count:
            fallback = [
                e for e in catalog
                if age_group in e.suitable_age_groups
                and (not e.equipment_needed or any(eq in equipment or eq == "bodyweight" for eq in e.equipment_needed))
            ]
            valid.extend([e for e in fallback if e not in valid])

        return valid[:count]

    @classmethod
    def get_today_session(cls, user_id: UUID) -> Optional[WorkoutSessionResponse]:
        cls._hydrate_user_from_db(user_id)
        today = date.today()
        for s in _SESSIONS_STORE.values():
            if s["user_id"] == user_id:
                s_date = s["scheduled_time"].date() if s["scheduled_time"] else None
                if s_date == today:
                    return WorkoutSessionResponse(**s)

        for s in _SESSIONS_STORE.values():
            if s["user_id"] == user_id and s["status"] in ("scheduled", "in_progress"):
                return WorkoutSessionResponse(**s)

        return None

    @classmethod
    def get_session_by_id(cls, session_id: UUID, user_id: UUID) -> Optional[WorkoutSessionResponse]:
        cls._hydrate_session_from_db(session_id, user_id)
        s = _SESSIONS_STORE.get(session_id)
        if s and s["user_id"] == user_id:
            return WorkoutSessionResponse(**s)
        return None

    @classmethod
    def start_session(cls, session_id: UUID, user_id: UUID) -> WorkoutSessionResponse:
        cls._hydrate_session_from_db(session_id, user_id)
        s = _SESSIONS_STORE.get(session_id)
        if not s or s["user_id"] != user_id:
            raise ValueError("Session not found or access denied.")
        s["status"] = "in_progress"
        _db_request("PATCH", f"workout_sessions?id=eq.{session_id}", {"status": "in_progress"})
        return WorkoutSessionResponse(**s)

    @classmethod
    def log_set(cls, user_id: UUID, payload: ExerciseLogInput) -> ExerciseLogResponse:
        cls._hydrate_user_from_db(user_id)
        log_id = uuid4()
        now = datetime.now(timezone.utc)
        log_entry = {
            "id": log_id,
            "session_exercise_id": payload.session_exercise_id,
            "user_id": user_id,
            "set_number": payload.set_number,
            "weight_kg": payload.weight_kg,
            "reps_performed": payload.reps_performed,
            "duration_seconds": payload.duration_seconds,
            "rpe": payload.rpe,
            "logged_at": now
        }

        for s in _SESSIONS_STORE.values():
            if s["user_id"] == user_id:
                for se in s["exercises"]:
                    if se["id"] == payload.session_exercise_id:
                        se["logs"].append(log_entry)
                        if len(se["logs"]) >= se["target_sets"]:
                            se["is_completed"] = True
                            _db_request(
                                "PATCH",
                                f"session_exercises?id=eq.{payload.session_exercise_id}",
                                {"is_completed": True},
                            )
                        _db_request(
                            "POST",
                            "exercise_logs",
                            [{
                                "id": str(log_id),
                                "session_exercise_id": str(payload.session_exercise_id),
                                "user_id": str(user_id),
                                "set_number": payload.set_number,
                                "weight_kg": float(payload.weight_kg or 0.0),
                                "reps_performed": payload.reps_performed,
                                "duration_seconds": payload.duration_seconds,
                                "rpe": payload.rpe,
                                "logged_at": now.isoformat(),
                            }],
                            prefer="resolution=merge-duplicates",
                        )
                        return ExerciseLogResponse(**log_entry)

        raise ValueError("Session exercise not found.")

    @classmethod
    def complete_session(
        cls,
        session_id: UUID,
        user_id: UUID,
        payload: CompleteSessionRequest
    ) -> WorkoutSessionResponse:
        cls._hydrate_session_from_db(session_id, user_id)
        s = _SESSIONS_STORE.get(session_id)
        if not s or s["user_id"] != user_id:
            raise ValueError("Session not found or access denied.")

        now = datetime.now(timezone.utc)
        s["status"] = "completed"
        s["completed_at"] = now
        s["perceived_exertion"] = payload.perceived_exertion
        if payload.notes:
            s["notes"] = payload.notes

        patch_session = {
            "status": "completed",
            "completed_at": now.isoformat(),
            "perceived_exertion": payload.perceived_exertion,
            "notes": s.get("notes"),
        }
        _db_request("PATCH", f"workout_sessions?id=eq.{session_id}", patch_session)

        if payload.feedback:
            fb_id = uuid4()
            fb = {
                "id": fb_id,
                "session_id": session_id,
                "user_id": user_id,
                "energy_rating": payload.feedback.energy_rating,
                "difficulty_rating": payload.feedback.difficulty_rating,
                "soreness_level": payload.feedback.soreness_level,
                "user_comment": payload.feedback.user_comment,
                "created_at": now
            }
            s["feedback"] = fb
            _db_request(
                "POST",
                "feedback",
                [{
                    "id": str(fb_id),
                    "session_id": str(session_id),
                    "user_id": str(user_id),
                    "energy_rating": payload.feedback.energy_rating,
                    "difficulty_rating": payload.feedback.difficulty_rating,
                    "soreness_level": payload.feedback.soreness_level,
                    "user_comment": payload.feedback.user_comment,
                    "created_at": now.isoformat(),
                }],
                prefer="resolution=merge-duplicates",
            )

        if user_id in _SCHEDULE_STORE:
            for entry in _SCHEDULE_STORE[user_id]:
                if entry.get("session_id") == session_id:
                    entry["is_completed"] = True
        _db_request("PATCH", f"schedule_entries?session_id=eq.{session_id}", {"is_completed": True})

        return WorkoutSessionResponse(**s)

    @classmethod
    def swap_exercise(
        cls,
        session_id: UUID,
        user_id: UUID,
        exercise_id: UUID,
        reason: Optional[str] = None
    ) -> WorkoutSessionResponse:
        cls._hydrate_session_from_db(session_id, user_id)
        _ensure_exercise_db_maps()
        s = _SESSIONS_STORE.get(session_id)
        if not s or s["user_id"] != user_id:
            raise ValueError("Session not found.")

        prefs = ProfileService.get_preferences(user_id)
        age_group = prefs.age_group if prefs else "adult_18_64"
        equipment = prefs.available_equipment if prefs else ["bodyweight"]

        for se in s["exercises"]:
            if se["exercise_id"] == exercise_id:
                alt = ExerciseService.find_swap_alternative(se["exercise"], age_group, equipment)
                if alt:
                    se["exercise_id"] = alt.id
                    se["exercise"] = alt
                    se["logs"] = []
                    se["is_completed"] = False

                    db_ex_uuid = _SLUG_TO_DB_ID.get(alt.slug)
                    if db_ex_uuid:
                        _db_request(
                            "PATCH",
                            f"session_exercises?id=eq.{se['id']}",
                            {"exercise_id": db_ex_uuid, "is_completed": False},
                        )
                    _db_request("DELETE", f"exercise_logs?session_exercise_id=eq.{se['id']}")
                    return WorkoutSessionResponse(**s)

        raise ValueError("Could not find suitable swap alternative for this exercise.")

    @classmethod
    def get_history(cls, user_id: UUID) -> List[WorkoutSessionResponse]:
        cls._hydrate_user_from_db(user_id)
        completed = [
            WorkoutSessionResponse(**s)
            for s in _SESSIONS_STORE.values()
            if s["user_id"] == user_id and s["status"] == "completed"
        ]
        return sorted(completed, key=lambda x: x.completed_at or x.created_at, reverse=True)

    @classmethod
    def get_schedule(cls, user_id: UUID) -> List[Dict[str, Any]]:
        cls._hydrate_user_from_db(user_id)
        return _SCHEDULE_STORE.get(user_id, [])

    @classmethod
    def reschedule_entry(cls, user_id: UUID, entry_id: UUID, new_date: date) -> Dict[str, Any]:
        cls._hydrate_user_from_db(user_id)
        entries = _SCHEDULE_STORE.get(user_id, [])
        for e in entries:
            if e["id"] == entry_id:
                e["scheduled_date"] = new_date
                _db_request(
                    "PATCH",
                    f"schedule_entries?id=eq.{entry_id}",
                    {"scheduled_date": new_date.isoformat()},
                )
                if e.get("session_id") and e["session_id"] in _SESSIONS_STORE:
                    new_dt = datetime.combine(new_date, datetime.min.time()).replace(tzinfo=timezone.utc)
                    _SESSIONS_STORE[e["session_id"]]["scheduled_time"] = new_dt
                    _db_request(
                        "PATCH",
                        f"workout_sessions?id=eq.{e['session_id']}",
                        {"scheduled_time": new_dt.isoformat()},
                    )
                return e
        raise ValueError("Schedule entry not found.")

    @classmethod
    def clear_stores(cls):
        _PLANS_STORE.clear()
        _SESSIONS_STORE.clear()
        _LOGS_STORE.clear()
        _SCHEDULE_STORE.clear()
