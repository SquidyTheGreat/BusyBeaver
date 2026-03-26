"""
Management command: run the weekly auto-scheduler and push results to Google Calendar.

Designed to be called hourly by cron so that event conflicts force re-scheduling
naturally (the weekly scheduler clears and replans pending/scheduled tasks each run).

Cron setup example (runs every hour):
    0 * * * * /path/to/venv/bin/python /path/to/manage.py run_weekly_scheduler >> /var/log/busybeaver_scheduler.log 2>&1

Or with Docker:
    0 * * * * docker compose -f /path/to/docker-compose.yml exec -T web python manage.py run_weekly_scheduler >> /var/log/busybeaver_scheduler.log 2>&1
"""
import logging
from datetime import date

from django.core.management.base import BaseCommand

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = (
        'Run the weekly auto-scheduler for the next 7 days and push to Google Calendar. '
        'Designed to be called hourly by cron. '
        'Cron example: 0 * * * * python manage.py run_weekly_scheduler'
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--start-date',
            default=None,
            help='Start date in YYYY-MM-DD format (default: today)',
        )
        parser.add_argument(
            '--days',
            type=int,
            default=7,
            help='Number of days to schedule (default: 7)',
        )
        parser.add_argument(
            '--no-calendar',
            action='store_true',
            default=False,
            help='Skip pushing results to Google Calendar',
        )

    def handle(self, *args, **options):
        from scheduling.models import CalendarIntegration
        from scheduling.services.weekly_scheduler import WeeklyScheduler

        start_str = options.get('start_date')
        if start_str:
            from datetime import datetime as dt
            start_date = dt.strptime(start_str, '%Y-%m-%d').date()
        else:
            start_date = date.today()

        days = options['days']

        self.stdout.write(f'Running weekly scheduler from {start_date} for {days} days...')

        result = WeeklyScheduler.create_week_schedule(start_date=start_date, days=days)

        self.stdout.write(
            f'Scheduled {result["scheduled_count"]} tasks, '
            f'{result["unscheduled_count"]} could not be placed.'
        )

        if options['no_calendar']:
            self.stdout.write('Skipping calendar push (--no-calendar).')
            return

        integration = CalendarIntegration.objects.filter(is_active=True).first()
        if not integration:
            self.stdout.write('No active CalendarIntegration — skipping calendar push.')
            return

        # Sync event logs for each day before pushing tasks
        from scheduling.services.google_calendar import (
            create_or_update_event,
            push_block_summaries,
            push_break_events,
            sync_event_logs_for_date,
        )
        from datetime import timedelta

        for day_offset in range(days):
            target_date = start_date + timedelta(days=day_offset)
            if integration.event_calendar_id:
                try:
                    created, updated = sync_event_logs_for_date(integration, target_date)
                    self.stdout.write(
                        f'  Event logs for {target_date}: {created} created, {updated} updated.'
                    )
                except Exception as exc:
                    logger.warning('Event log sync failed for %s: %s', target_date, exc)
                    self.stderr.write(f'  Event log sync failed for {target_date}: {exc}')

        # Push scheduled tasks to calendar
        push_errors = 0
        for task in result['scheduled']:
            try:
                create_or_update_event(task, integration)
            except Exception as exc:
                logger.warning('Calendar push failed for task %s: %s', task.id, exc)
                self.stderr.write(f'  Calendar push failed for "{task.name}": {exc}')
                push_errors += 1

        # Push block summaries
        try:
            push_block_summaries(result['block_groups'], integration)
        except Exception as exc:
            logger.warning('Block summary push failed: %s', exc)
            self.stderr.write(f'  Block summary push failed: {exc}')

        # Push break events (must come after push_block_summaries)
        try:
            push_break_events(result['block_groups'], integration)
        except Exception as exc:
            logger.warning('Break event push failed: %s', exc)
            self.stderr.write(f'  Break event push failed: {exc}')

        if push_errors:
            self.stdout.write(self.style.WARNING(f'Calendar sync complete with {push_errors} error(s).'))
        else:
            self.stdout.write(self.style.SUCCESS('Calendar sync complete.'))
