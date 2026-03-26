import os
import random
from datetime import datetime, timedelta, time, timezone
from math import ceil
from django.db import transaction
from django.utils import timezone as dj_timezone
import logging

logger = logging.getLogger(__name__)

# Minutes of continuous work permitted at each stress level before a split break
STRESS_CHUNK_MINUTES = {1: 180, 2: 120, 3: 90, 4: 60, 5: 45}


class ScheduleTask:

    @staticmethod
    @transaction.atomic
    def create_schedule(pending_tasks, schedule_blocks, target_date, stress_level=3):
        """
        Fill schedule blocks for target_date with pending tasks.

        Algorithm:
        1. Find blocks applicable to target_date (by day_of_week or specific_date).
        2. For each block, filter tasks whose labels intersect the block's allowed_labels
           (or all tasks if the block has no label restrictions).
        3. Sort eligible tasks by priority descending, then place them sequentially
           into the block until it is full.
        4. Update task.scheduled_start / scheduled_end / status on each placed task.
        5. Long non-continuous tasks are split into chunks based on stress_level.
        6. A break is inserted after each chunk (and after the final chunk).

        Returns a dict with 'scheduled', 'unscheduled', and counts.
        """
        from tasks.models import Task

        day_of_week = target_date.weekday()

        applicable_blocks = [
            b for b in schedule_blocks
            if b.is_active and (
                b.day_of_week == day_of_week or b.specific_date == target_date
            )
        ]

        # Priority queue: highest priority first, shortest duration as tiebreak
        priority_queue = sorted(pending_tasks, key=lambda t: (-t.priority, t.estimated_duration))
        # Effort queue: lowest effort_value first, highest priority as tiebreak
        effort_queue = sorted(pending_tasks, key=lambda t: (t.effort_value, -t.priority))

        scheduled_ids = set()
        scheduled = []
        result_details = []
        block_groups = []

        chunk_minutes = STRESS_CHUNK_MINUTES.get(stress_level, 90)

        for block in applicable_blocks:
            block_start = dj_timezone.make_aware(datetime.combine(target_date, block.start_time))
            block_end = dj_timezone.make_aware(datetime.combine(target_date, block.end_time))
            cursor = block_start
            effort_total = block_start
            block_tasks = []
            block_break_slots = []  # [{break, start, end}, ...]

            block_label_ids = set(block.allowed_labels.values_list('id', flat=True))

            use_priority = True  # alternate between priority and effort queues

            while effort_total < block_end:
                primary = priority_queue if use_priority else effort_queue
                fallback = effort_queue if use_priority else priority_queue

                placed = _place_next(
                    primary, fallback,
                    scheduled_ids, block_label_ids,
                    cursor, effort_total, block_end,
                    chunk_minutes=chunk_minutes,
                )
                if placed is None:
                    break  # nothing fits in either queue

                task, task_end, effort_total, selected_break, inter_break_slots = placed

                task.scheduled_start = cursor
                task.scheduled_end = task_end
                task.break_assigned = selected_break
                task.status = Task.STATUS_SCHEDULED
                task.save(update_fields=['scheduled_start', 'scheduled_end', 'status', 'break_assigned'])

                scheduled_ids.add(task.id)
                scheduled.append(task)
                block_tasks.append(task)
                result_details.append({
                    'task_id': task.id,
                    'task_name': task.name,
                    'block': block.name,
                    'start': cursor.isoformat(),
                    'end': task_end.isoformat(),
                })
                logger.info('Scheduled "%s" in block "%s" %s–%s', task.name, block.name, cursor, task_end)

                # Collect inter-chunk break slots (for split tasks)
                block_break_slots.extend(inter_break_slots)

                # Advance cursor past the post-task break and record its slot
                post_break_obj, break_duration = _select_break(task.effort_value.total_seconds())
                if break_duration.total_seconds() > 0:
                    break_end = task_end + break_duration
                    if post_break_obj:
                        block_break_slots.append({
                            'break': post_break_obj,
                            'start': task_end,
                            'end': break_end,
                        })
                    cursor = break_end
                else:
                    cursor = task_end
                use_priority = not use_priority

            if block_tasks:
                block_groups.append({
                    'block_name': block.name,
                    'block_start': block_start,
                    'block_end': block_end,
                    'tasks': block_tasks,
                    'break_slots': block_break_slots,
                })

        unscheduled = [t for t in pending_tasks if t.id not in scheduled_ids]

        logger.info(
            'Schedule run for %s: %d scheduled, %d unscheduled',
            target_date, len(scheduled), len(unscheduled),
        )
        return {
            'scheduled': scheduled,
            'unscheduled': unscheduled,
            'details': result_details,
            'block_groups': block_groups,
            'scheduled_count': len(scheduled),
            'unscheduled_count': len(unscheduled),
            'total': len(pending_tasks),
        }

    @staticmethod
    def update_task_estimates():
        """
        Re-derive estimated_duration, preferred_days, and preferred_start_time
        for every task that has at least 2 completed executions.

        Uses a linearly weighted average so recent executions carry more weight.
        """
        from tasks.models import Task, ExecutionLog

        updated = 0
        for task in Task.objects.all():
            executions = list(
                task.executions
                .filter(status=ExecutionLog.STATUS_COMPLETED, actual_duration__isnull=False)
                .order_by('created_at')
            )
            if len(executions) < 2:
                continue

            # Weighted average duration (weight = position index + 1)
            total_weight = 0
            weighted_seconds = 0.0
            for i, ex in enumerate(executions):
                w = i + 1
                weighted_seconds += ex.actual_duration.total_seconds() * w
                total_weight += w
            new_estimate = timedelta(seconds=weighted_seconds / total_weight)
            task.estimated_duration = new_estimate

            # Preferred days and start time from successful starts
            day_counts: dict = {}
            hour_counts: dict = {}
            for ex in executions:
                if ex.actual_start:
                    d = ex.actual_start.weekday()
                    h = ex.actual_start.hour
                    day_counts[d] = day_counts.get(d, 0) + 1
                    hour_counts[h] = hour_counts.get(h, 0) + 1

            if day_counts:
                task.preferred_days = sorted(day_counts, key=day_counts.get, reverse=True)[:3]
            if hour_counts:
                best_hour = max(hour_counts, key=hour_counts.get)
                task.preferred_start_time = time(best_hour, 0)

            task.save(update_fields=['estimated_duration', 'preferred_days', 'preferred_start_time'])
            updated += 1

        logger.info('Updated estimates for %d tasks', updated)
        return updated


def _select_break(effort_value_seconds):
    """
    Select a Break object for the given effort in seconds.

    target = effort_value_seconds * BREAK_RATIO
    Finds Break objects where min_duration <= target AND (max_duration is NULL OR max_duration >= target).
    Picks randomly weighted by mood_impact_score.

    Returns (Break or None, timedelta of target break duration).
    """
    from tasks.models import Break

    try:
        ratio = float(os.environ.get('BREAK_RATIO', '0.15'))
    except ValueError:
        ratio = 0.15

    target = timedelta(seconds=effort_value_seconds * ratio)

    if target.total_seconds() <= 0:
        return (None, target)

    candidates = list(
        Break.objects.filter(min_duration__lte=target).filter(
            models.Q(max_duration__isnull=True) | models.Q(max_duration__gte=target)
        )
    )

    if not candidates:
        return (None, target)

    weights = [max(0.01, b.mood_impact_score) for b in candidates]
    selected = random.choices(candidates, weights=weights, k=1)[0]
    return (selected, target)


def _break_padding(task):
    """Return the break duration to insert after a task based on BREAK_RATIO env var.
    Delegates to _select_break for consistency."""
    _, duration = _select_break(task.effort_value.total_seconds())
    return duration


def _place_next(primary, fallback, scheduled_ids, block_label_ids, cursor, effort_total, block_end, chunk_minutes=90):
    """
    Try to place the first fitting task from `primary`, then from `fallback`.

    For continuous=True or duration <= chunk_size: places whole task, one break after.
    For non-continuous with duration > chunk_size: splits into chunks with breaks between.

    task.scheduled_start = first chunk start, task.scheduled_end = last chunk end (NOT including break).
    cursor advances past the break after the last chunk.

    Returns (task, task_end, new_effort_total, selected_break) if a task was found, else None.
    """
    chunk_duration = timedelta(minutes=chunk_minutes)

    for queue in (primary, fallback):
        for task in queue:
            if task.id in scheduled_ids:
                continue
            if block_label_ids:
                task_label_ids = set(task.labels.values_list('id', flat=True))
                if not (task_label_ids & block_label_ids):
                    continue

            duration = task.estimated_duration
            effort = task.effort_value
            remaining = block_end - cursor

            # Determine if we split
            needs_split = not task.continuous and duration > chunk_duration

            if not needs_split:
                # Place whole task — both duration and effort must fit
                if duration > remaining or effort > remaining:
                    continue
                selected_break, _ = _select_break(effort.total_seconds())
                return (task, cursor + duration, effort_total + effort, selected_break, [])
            else:
                # Split into chunks — at least the first chunk must fit
                if chunk_duration > remaining:
                    continue

                # Calculate how many chunks fit in the block from cursor
                n_chunks = ceil(duration.total_seconds() / chunk_duration.total_seconds())
                inter_break_obj, inter_break_duration = _select_break(chunk_duration.total_seconds())

                # Simulate placement to find task_end and collect inter-chunk break slots
                sim_cursor = cursor
                last_break = None
                task_end = cursor
                inter_break_slots = []
                for i in range(n_chunks):
                    is_last = (i == n_chunks - 1)
                    remaining_duration = duration - timedelta(minutes=chunk_minutes) * i
                    this_chunk = min(chunk_duration, remaining_duration)

                    if sim_cursor + this_chunk > block_end:
                        this_chunk = block_end - sim_cursor
                        if this_chunk.total_seconds() <= 0:
                            break
                    task_end = sim_cursor + this_chunk
                    last_break, _ = _select_break(this_chunk.total_seconds())

                    if not is_last:
                        break_end = task_end + inter_break_duration
                        if inter_break_obj:
                            inter_break_slots.append({
                                'break': inter_break_obj,
                                'start': task_end,
                                'end': break_end,
                            })
                        sim_cursor = break_end
                    else:
                        sim_cursor = task_end

                return (task, task_end, effort_total + effort, last_break, inter_break_slots)

    return None


# Import needed for _select_break Q filter
from django.db import models
