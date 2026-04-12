from django.db import models
from django.shortcuts import render, get_object_or_404, redirect
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.views.decorators.http import require_POST
from django.utils import timezone
from .models import Task, ExecutionLog, HealthLog, FeedbackResponse, Break
from .forms import TaskForm, HealthLogForm, FeedbackForm, BreakForm


# ── Task list / CRUD ──────────────────────────────────────────────────────────

@login_required
def task_list(request):
    status_filter = request.GET.get('status', '')
    label_filter = request.GET.get('label', '')
    hide_recurring = request.GET.get('hide_recurring', '') == '1'

    qs = Task.objects.prefetch_related('labels').exclude(
        status=Task.STATUS_COMPLETED, recurrence_delta__isnull=True
    )
    if hide_recurring:
        qs = qs.filter(recurrence_delta__isnull=True)
    if status_filter:
        qs = qs.filter(status=status_filter)
    if label_filter:
        qs = qs.filter(labels__name=label_filter)

    from .models import Label
    return render(request, 'tasks/list.html', {
        'tasks': qs,
        'status_choices': Task.STATUS_CHOICES,
        'status_filter': status_filter,
        'label_filter': label_filter,
        'labels': Label.objects.all(),
        'hide_recurring': hide_recurring,
    })


@login_required
def task_detail(request, task_id):
    task = get_object_or_404(Task, id=task_id)
    executions = task.executions.order_by('-created_at')[:20]
    move_logs = task.move_logs.order_by('-moved_at')[:10]
    feedback = task.feedback_responses.order_by('-submitted_at')
    return render(request, 'tasks/detail.html', {
        'task': task,
        'executions': executions,
        'move_logs': move_logs,
        'feedback': feedback,
    })


@login_required
def task_create(request):
    form = TaskForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        task = form.save()
        messages.success(request, f'Task "{task.name}" created.')
        return redirect('task_detail', task_id=task.id)
    return render(request, 'tasks/form.html', {'form': form, 'title': 'New Task'})


@login_required
def task_edit(request, task_id):
    task = get_object_or_404(Task, id=task_id)
    form = TaskForm(request.POST or None, instance=task)
    if request.method == 'POST' and form.is_valid():
        old_start = task.scheduled_start
        task = form.save()
        # Log a move if scheduled_start changed via this edit
        if old_start and task.scheduled_start and old_start != task.scheduled_start:
            from .models import TaskMoveLog
            TaskMoveLog.objects.create(
                task=task,
                from_start=old_start,
                to_start=task.scheduled_start,
                moved_by=TaskMoveLog.MOVED_BY_USER,
                reason='Edited via task form',
            )
        messages.success(request, f'Task "{task.name}" updated.')
        return redirect('task_detail', task_id=task.id)
    return render(request, 'tasks/form.html', {'form': form, 'title': 'Edit Task', 'task': task})


@login_required
def task_delete(request, task_id):
    task = get_object_or_404(Task, id=task_id)
    if request.method == 'POST':
        name = task.name
        if task.google_event_id:
            try:
                from scheduling.models import CalendarIntegration
                from scheduling.services.google_calendar import delete_event
                integration = CalendarIntegration.objects.filter(is_active=True).first()
                if integration:
                    delete_event(task, integration)
            except Exception:
                pass
        task.delete()
        messages.success(request, f'Task "{name}" deleted.')
        return redirect('task_list')
    return render(request, 'tasks/confirm_delete.html', {'task': task})


# ── Shared lifecycle helpers ──────────────────────────────────────────────────

def _mark_task_complete(task):
    log = task.executions.filter(status=ExecutionLog.STATUS_IN_PROGRESS).order_by('-actual_start').first()
    if log:
        log.actual_end = timezone.now()
        log.status = ExecutionLog.STATUS_COMPLETED
        log.save()
    task.status = Task.STATUS_COMPLETED
    task.save(update_fields=['status'])
    from scheduling.services.schedules_tasks import ScheduleTask
    ScheduleTask.update_task_estimates()
    if task.google_event_id:
        try:
            from scheduling.models import CalendarIntegration
            from scheduling.services.google_calendar import create_or_update_event
            integration = CalendarIntegration.objects.filter(is_active=True).first()
            if integration:
                create_or_update_event(task, integration)
        except Exception:
            pass


def _mark_task_skip(task):
    log = task.executions.filter(status=ExecutionLog.STATUS_IN_PROGRESS).order_by('-actual_start').first()
    if log:
        log.status = ExecutionLog.STATUS_SKIPPED
        log.save()
    else:
        ExecutionLog.objects.create(
            task=task,
            scheduled_start=task.scheduled_start,
            actual_start=timezone.now(),
            actual_end=timezone.now(),
            status=ExecutionLog.STATUS_SKIPPED,
        )
    task.status = Task.STATUS_SKIPPED
    task.save(update_fields=['status'])
    if task.google_event_id:
        try:
            from scheduling.models import CalendarIntegration
            from scheduling.services.google_calendar import create_or_update_event
            integration = CalendarIntegration.objects.filter(is_active=True).first()
            if integration:
                create_or_update_event(task, integration)
        except Exception:
            pass


# ── Task lifecycle actions ────────────────────────────────────────────────────

@login_required
@require_POST
def task_start(request, task_id):
    task = get_object_or_404(Task, id=task_id)
    ExecutionLog.objects.create(
        task=task,
        scheduled_start=task.scheduled_start,
        actual_start=timezone.now(),
        status=ExecutionLog.STATUS_IN_PROGRESS,
    )
    task.status = Task.STATUS_IN_PROGRESS
    task.save(update_fields=['status'])
    messages.success(request, f'Started "{task.name}".')
    return redirect('task_detail', task_id=task.id)


@login_required
@require_POST
def task_complete(request, task_id):
    task = get_object_or_404(Task, id=task_id)
    _mark_task_complete(task)
    messages.success(request, f'Completed "{task.name}".')
    return redirect('task_detail', task_id=task.id)


@login_required
@require_POST
def task_skip(request, task_id):
    task = get_object_or_404(Task, id=task_id)
    _mark_task_skip(task)
    messages.info(request, f'Skipped "{task.name}".')
    return redirect('task_list')


@login_required
@require_POST
def task_cancel(request, task_id):
    task = get_object_or_404(Task, id=task_id)
    log = task.executions.filter(status=ExecutionLog.STATUS_IN_PROGRESS).order_by('-actual_start').first()
    if log:
        log.status = ExecutionLog.STATUS_CANCELLED
        log.save()
    task.status = Task.STATUS_CANCELLED
    task.save(update_fields=['status'])
    messages.warning(request, f'Cancelled "{task.name}".')
    return redirect('task_list')


# ── Labels ────────────────────────────────────────────────────────────────────

@login_required
def label_list(request):
    from .models import Label
    labels = Label.objects.annotate(task_count=models.Count('tasks')).order_by('name')
    return render(request, 'tasks/label_list.html', {'labels': labels})


@login_required
def label_create(request):
    from .models import Label
    from django import forms as dj_forms

    class LabelForm(dj_forms.ModelForm):
        class Meta:
            model = Label
            fields = ['name', 'color']
            widgets = {'color': dj_forms.RadioSelect}

    form = LabelForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        label = form.save()
        messages.success(request, f'Label "{label.name}" created.')
        return redirect('label_list')
    return render(request, 'tasks/label_form.html', {'form': form, 'title': 'New Label'})


@login_required
def label_edit(request, label_id):
    from .models import Label
    from django import forms as dj_forms

    class LabelForm(dj_forms.ModelForm):
        class Meta:
            model = Label
            fields = ['name', 'color']
            widgets = {'color': dj_forms.RadioSelect}

    label = get_object_or_404(Label, id=label_id)
    form = LabelForm(request.POST or None, instance=label)
    if request.method == 'POST' and form.is_valid():
        form.save()
        messages.success(request, f'Label "{label.name}" updated.')
        return redirect('label_list')
    return render(request, 'tasks/label_form.html', {'form': form, 'title': 'Edit Label', 'label': label})


@login_required
@require_POST
def label_delete(request, label_id):
    from .models import Label
    label = get_object_or_404(Label, id=label_id)
    name = label.name
    label.delete()
    messages.success(request, f'Label "{name}" deleted.')
    return redirect('label_list')


# ── Breaks ────────────────────────────────────────────────────────────────────

@login_required
def break_list(request):
    breaks = Break.objects.all()
    return render(request, 'tasks/break_list.html', {'breaks': breaks})


@login_required
def break_create(request):
    form = BreakForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        brk = form.save()
        messages.success(request, f'Break "{brk.name}" created.')
        return redirect('break_list')
    return render(request, 'tasks/break_form.html', {'form': form, 'title': 'New Break'})


@login_required
def break_edit(request, break_id):
    brk = get_object_or_404(Break, id=break_id)
    form = BreakForm(request.POST or None, instance=brk)
    if request.method == 'POST' and form.is_valid():
        form.save()
        messages.success(request, f'Break "{brk.name}" updated.')
        return redirect('break_list')
    return render(request, 'tasks/break_form.html', {'form': form, 'title': 'Edit Break', 'break': brk})


@login_required
@require_POST
def break_delete(request, break_id):
    brk = get_object_or_404(Break, id=break_id)
    name = brk.name
    brk.delete()
    messages.success(request, f'Break "{name}" deleted.')
    return redirect('break_list')


# ── Health log ────────────────────────────────────────────────────────────────

@login_required
def health_list(request):
    logs = HealthLog.objects.all()
    return render(request, 'health/list.html', {'logs': logs})


@login_required
def health_create(request):
    form = HealthLogForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        form.save()
        messages.success(request, 'Health entry logged.')
        return redirect('health_list')
    return render(request, 'health/form.html', {'form': form})


# ── Feedback form ─────────────────────────────────────────────────────────────

def feedback_form(request, token):
    task = get_object_or_404(Task, feedback_token=token)
    initial = {}
    if task.scheduled_start:
        initial['actual_start'] = task.scheduled_start
    if task.scheduled_end:
        initial['actual_end'] = task.scheduled_end
    form = FeedbackForm(request.POST or None, initial=initial)
    if request.method == 'POST' and form.is_valid():
        action = request.POST.get('action', 'complete')

        actual_start = form.cleaned_data.get('actual_start')
        actual_end = form.cleaned_data.get('actual_end')
        if actual_start and actual_end:
            actual_start = timezone.make_aware(actual_start) if actual_start.tzinfo is None else actual_start
            actual_end = timezone.make_aware(actual_end) if actual_end.tzinfo is None else actual_end

        fb = form.save(commit=False)
        fb.task = task
        if actual_start and actual_end:
            fb.actual_duration_minutes = max(1, round((actual_end - actual_start).total_seconds() / 60))
        fb.save()

        if action == 'skip':
            ExecutionLog.objects.create(
                task=task,
                scheduled_start=task.scheduled_start,
                actual_start=timezone.now(),
                actual_end=timezone.now(),
                status=ExecutionLog.STATUS_SKIPPED,
                notes='Logged via feedback form',
            )
            _mark_task_skip(task)
        else:
            if actual_start and actual_end:
                ExecutionLog.objects.create(
                    task=task,
                    scheduled_start=task.scheduled_start,
                    actual_start=actual_start,
                    actual_end=actual_end,
                    status=ExecutionLog.STATUS_COMPLETED,
                    notes='Logged via feedback form',
                )
            _mark_task_complete(task)

        if action == 'health':
            return redirect('health_create')
        return redirect('feedback_thanks', token=token)
    return render(request, 'feedback/form.html', {'form': form, 'task': task})


def feedback_thanks(request, token):
    task = get_object_or_404(Task, feedback_token=token)
    return render(request, 'feedback/thanks.html', {'task': task})


def block_summary_form(request, token):
    from .models import BlockSummary
    from .forms import HealthLogForm

    summary = get_object_or_404(BlockSummary, token=token)
    tasks = list(summary.tasks.order_by('scheduled_start').prefetch_related('labels'))

    if request.method == 'POST':
        from datetime import datetime as dt
        for task in tasks:
            action = request.POST.get(f'task_{task.id}_action', 'none')
            if action == 'none' or task.status in (Task.STATUS_COMPLETED, Task.STATUS_SKIPPED):
                continue

            actual_start = actual_end = None
            try:
                s = request.POST.get(f'task_{task.id}_actual_start', '')
                e = request.POST.get(f'task_{task.id}_actual_end', '')
                if s:
                    actual_start = dt.fromisoformat(s)
                    actual_start = timezone.make_aware(actual_start) if actual_start.tzinfo is None else actual_start
                if e:
                    actual_end = dt.fromisoformat(e)
                    actual_end = timezone.make_aware(actual_end) if actual_end.tzinfo is None else actual_end
            except ValueError:
                pass

            raw_difficulty = request.POST.get(f'task_{task.id}_difficulty', '3')
            try:
                difficulty = max(1, min(5, int(raw_difficulty)))
            except (ValueError, TypeError):
                difficulty = 3

            fb = FeedbackResponse(
                task=task,
                difficulty=difficulty,
                notes=request.POST.get(f'task_{task.id}_notes', ''),
            )
            if actual_start and actual_end and actual_end > actual_start:
                fb.actual_duration_minutes = max(1, round((actual_end - actual_start).total_seconds() / 60))
            fb.save()

            if action == 'skip':
                _mark_task_skip(task)
            else:
                if actual_start and actual_end and actual_end > actual_start:
                    ExecutionLog.objects.create(
                        task=task,
                        scheduled_start=task.scheduled_start,
                        actual_start=actual_start,
                        actual_end=actual_end,
                        status=ExecutionLog.STATUS_COMPLETED,
                        notes='Logged via block summary',
                    )
                _mark_task_complete(task)

        # Apply effort adjustment to all tasks in the block
        effort_multipliers = {
            'too_easy': 0.75,
            'easy':     0.90,
            'neutral':  1.0,
            'hard':     1.10,
            'too_hard': 1.25,
        }
        block_effort = request.POST.get('block_effort', 'neutral')
        multiplier = effort_multipliers.get(block_effort, 1.0)
        if multiplier != 1.0:
            from datetime import timedelta
            for task in tasks:
                base = task.effort_value
                new_seconds = base.total_seconds() * multiplier
                task.effort = timedelta(seconds=new_seconds)
                task.save(update_fields=['effort'])

        # Collect breaks used across all tasks in this block
        breaks_used = {t.break_assigned for t in tasks if t.break_assigned_id}
        if breaks_used:
            summary.breaks_used.set(breaks_used)

        health_form = HealthLogForm(request.POST, prefix='health')
        if health_form.is_valid():
            health_form.save()
            # Adjust mood_impact_score for breaks based on reported mood
            mood = health_form.cleaned_data.get('mood')
            if mood is not None and breaks_used:
                if mood >= 4:
                    delta = 0.1
                elif mood <= 2:
                    delta = -0.1
                else:
                    delta = 0.0
                if delta != 0.0:
                    for brk in breaks_used:
                        brk.mood_impact_score = max(0.1, min(5.0, brk.mood_impact_score + delta))
                        brk.save(update_fields=['mood_impact_score'])

        messages.success(request, f'Summary for "{summary.block_name}" saved.')
        return redirect('task_list')

    _effort_choices = [
        ('too_easy', 'Too Easy'),
        ('easy',     'Easy'),
        ('neutral',  'Neutral'),
        ('hard',     'Hard'),
        ('too_hard', 'Too Hard'),
    ]
    health_form = HealthLogForm(prefix='health')
    return render(request, 'feedback/block_summary.html', {
        'summary': summary,
        'tasks': tasks,
        'health_form': health_form,
        'difficulty_choices': FeedbackResponse.DIFFICULTY_CHOICES,
        'effort_choices': _effort_choices,
    })
