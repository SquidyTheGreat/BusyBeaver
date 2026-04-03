"""
WeeklyScheduler: plans the next N days (default 7), respecting energy/stress,
event effort from the event calendar, recurrence constraints, and carry-forward
overflow budgeting.
"""
import os
import logging
from datetime import date, datetime, timedelta
from math import ceil

from django.db import transaction
from django.utils import timezone as dj_timezone

logger = logging.getLogger(__name__)

# Energy level → capacity multiplier
ENERGY_CAPACITY = {1: 0.5, 2: 0.75, 3: 1.0, 4: 1.25, 5: 1.5}
BASE_CAPACITY_MINUTES = 480  # 8 hours

# Google Calendar colorId → cognitive intensity multiplier
COLOR_INTENSITY = {
    '1': 0.3,
    '2': 0.4,
    '3': 0.6,
    '4': 0.6,
    '5': 0.4,
    '6': 0.9,
    '7': 0.5,
    '8': 0.7,
    '9': 0.8,
    '10': 0.8,
    '11': 1.5,
    '': 0.5,
}


class WeeklyScheduler:

    @staticmethod
    @transaction.atomic
    def create_week_schedule(start_date=None, days=7):
        """
        Plan `days` days starting from `start_date` (defaults to today).

        For each day:
        - Compute daily capacity from latest HealthLog energy.
        - Subtract event effort (EventLog entries for the day).
        - Apply carry-forward overflow from previous day (50% of excess).
        - Clear existing PENDING/SCHEDULED tasks for that day.
        - Delete BlockSummary records for that day.
        - Apply event conflicts to blocks.
        - Run the block scheduler with stress-level task splitting.

        Returns dict with 'scheduled', 'unscheduled', 'block_groups', counts.
        """
        from tasks.models import Task, ScheduleBlock, HealthLog, EventLog
        from scheduling.models import CalendarIntegration
        from scheduling.services.schedules_tasks import ScheduleTask, STRESS_CHUNK_MINUTES

        if start_date is None:
            start_date = date.today()

        # Get latest health log for energy + stress
        latest_health = HealthLog.objects.order_by('-date').first()
        energy = latest_health.energy_level if latest_health else 3
        stress = latest_health.stress_level if latest_health else 3

        daily_capacity_minutes = BASE_CAPACITY_MINUTES * ENERGY_CAPACITY.get(energy, 1.0)

        integration = CalendarIntegration.objects.filter(is_active=True).first()

        all_scheduled = []
        all_unscheduled = []
        all_block_groups = []

        carry_forward_minutes = 0.0  # overflow minutes to subtract from next day

        for day_offset in range(days):
            target_date = start_date + timedelta(days=day_offset)

            # Compute capacity for this day
            day_capacity = daily_capacity_minutes - carry_forward_minutes
            carry_forward_minutes = 0.0  # reset; will be set if overflow occurs

            # Subtract event effort for this day
            event_effort = WeeklyScheduler._compute_event_effort(target_date, integration)
            day_capacity -= event_effort
            day_capacity = max(day_capacity, 0.0)

            logger.info(
                'Day %s: capacity=%.1f min (after event effort=%.1f min)',
                target_date, day_capacity, event_effort,
            )

            # Clear existing PENDING/SCHEDULED tasks for this day
            tasks_for_day = Task.objects.filter(
                scheduled_start__date=target_date,
                status__in=[Task.STATUS_PENDING, Task.STATUS_SCHEDULED],
            ).exclude(status=Task.STATUS_IN_PROGRESS)
            tasks_for_day.update(
                status=Task.STATUS_PENDING,
                scheduled_start=None,
                scheduled_end=None,
                break_assigned=None,
            )

            # Delete BlockSummary calendar events (block + break) and DB records for this day
            try:
                from scheduling.services.google_calendar import delete_break_events_for_date
                delete_break_events_for_date(target_date, integration)
            except Exception as exc:
                logger.warning('Could not delete break events for %s: %s', target_date, exc)
            
            try:
                from scheduling.services.google_calendar import delete_block_summaries_for_date
                delete_block_summaries_for_date(target_date, integration)
            except Exception as exc:
                logger.warning('Could not delete block summaries for %s: %s', target_date, exc)

            # Get all PENDING tasks eligible for this day
            pending_tasks = list(
                Task.objects.filter(status=Task.STATUS_PENDING)
                .prefetch_related('labels')
            )

            # Filter by recur_days (hard constraint): if task has recur_days set,
            # only allow it on those days
            day_of_week = target_date.weekday()
            eligible_tasks = []
            for task in pending_tasks:
                if task.recur_days:
                    if day_of_week not in task.recur_days:
                        continue
                eligible_tasks.append(task)

            # Sort: preferred_days soft preference (tasks with this day in preferred_days first)
            def sort_key(t):
                preferred_boost = 0 if day_of_week in (t.preferred_days or []) else 1
                return (preferred_boost, -t.priority, t.estimated_duration)

            eligible_tasks.sort(key=sort_key)

            # Get applicable blocks
            blocks = list(
                ScheduleBlock.objects.filter(is_active=True).prefetch_related('allowed_labels')
            )

            # Apply event conflicts if integration has event_calendar_id
            if integration and integration.event_calendar_id:
                try:
                    from scheduling.services.event_conflicts import apply_event_conflicts
                    blocks = apply_event_conflicts(blocks, target_date, integration)
                except Exception as exc:
                    logger.warning('Could not apply event conflicts for %s: %s', target_date, exc)

            # Enforce day_capacity: trim tasks if total effort would exceed budget
            budget_seconds = day_capacity * 60
            cumulative_effort = 0.0
            capacity_tasks = []
            for task in eligible_tasks:
                effort_s = task.effort_value.total_seconds()
                if cumulative_effort + effort_s <= budget_seconds:
                    capacity_tasks.append(task)
                    cumulative_effort += effort_s
                else:
                    # Task won't fit in today's budget
                    pass

            result = ScheduleTask.create_schedule(capacity_tasks, blocks, target_date, stress_level=stress)

            # Compute carry-forward: if scheduled effort > budget, carry 50% of overflow
            scheduled_effort = sum(t.effort_value.total_seconds() for t in result['scheduled'])
            overflow_seconds = max(0.0, scheduled_effort - budget_seconds)
            carry_forward_minutes = (overflow_seconds / 60) * 0.5

            all_scheduled.extend(result['scheduled'])
            all_unscheduled.extend(result['unscheduled'])
            all_block_groups.extend(result['block_groups'])

            logger.info(
                'Day %s: %d scheduled, %d unscheduled, carry-forward=%.1f min',
                target_date, result['scheduled_count'], result['unscheduled_count'], carry_forward_minutes,
            )

        return {
            'scheduled': all_scheduled,
            'unscheduled': all_unscheduled,
            'block_groups': all_block_groups,
            'scheduled_count': len(all_scheduled),
            'unscheduled_count': len(all_unscheduled),
            'total': len(all_scheduled) + len(all_unscheduled),
        }

    @staticmethod
    def _compute_event_effort(target_date, integration):
        """
        Sum up cognitive effort from EventLog entries for target_date.
        Returns effort in minutes.
        """
        from tasks.models import EventLog

        start_of_day = dj_timezone.make_aware(
            datetime.combine(target_date, datetime.min.time())
        )
        end_of_day = dj_timezone.make_aware(
            datetime.combine(target_date, datetime.max.time().replace(microsecond=0))
        )

        events = EventLog.objects.filter(start__gte=start_of_day, start__lte=end_of_day)

        total_effort = 0.0
        for event in events:
            duration_minutes = event.duration.total_seconds() / 60
            intensity = COLOR_INTENSITY.get(event.color, COLOR_INTENSITY[''])
            total_effort += duration_minutes * intensity

        return total_effort
