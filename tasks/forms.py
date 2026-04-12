from datetime import timedelta, date
from django import forms
from .models import Task, ScheduleBlock, HealthLog, FeedbackResponse, Label, Break


class DurationMinutesField(forms.IntegerField):
    """Accept duration as whole minutes; stores/retrieves as timedelta."""
    def to_python(self, value):
        # Let IntegerField validate min/max against the raw integer first,
        # then convert to timedelta so comparison operators work correctly.
        minutes = super().to_python(value)
        if minutes is not None:
            return timedelta(minutes=minutes)
        return None

    def validate(self, value):
        if isinstance(value, timedelta):
            super().validate(int(value.total_seconds() // 60))
        else:
            super().validate(value)

    def run_validators(self, value):
        if isinstance(value, timedelta):
            super().run_validators(int(value.total_seconds() // 60))
        else:
            super().run_validators(value)

    def prepare_value(self, value):
        if isinstance(value, timedelta):
            return int(value.total_seconds() // 60)
        return value


DAY_CHOICES = [
    ('0', 'Mon'), ('1', 'Tue'), ('2', 'Wed'),
    ('3', 'Thu'), ('4', 'Fri'), ('5', 'Sat'), ('6', 'Sun'),
]


RECUR_UNIT_CHOICES = [
    ('', 'No recurrence'),
    ('days', 'Day(s)'),
    ('weeks', 'Week(s)'),
    ('months', 'Month(s)'),
]


class TaskForm(forms.ModelForm):
    estimated_duration = DurationMinutesField(
        min_value=1,
        label='Estimated Duration (minutes)',
    )
    recur_every = forms.IntegerField(
        min_value=1,
        required=False,
        label='Repeat every',
        widget=forms.NumberInput(attrs={'min': 1}),
    )
    recur_unit = forms.ChoiceField(
        choices=RECUR_UNIT_CHOICES,
        required=False,
        label='Recurrence unit',
    )
    recur_days = forms.MultipleChoiceField(
        choices=DAY_CHOICES,
        widget=forms.CheckboxSelectMultiple,
        required=False,
        label='Repeat on days',
    )

    class Meta:
        model = Task
        fields = [
            'name', 'description', 'labels', 'estimated_duration',
            'priority', 'recur_every', 'recur_unit', 'recur_days', 'recur_time',
            'continuous',
        ]
        widgets = {
            'description': forms.Textarea(attrs={'rows': 3}),
            'recur_time': forms.TimeInput(attrs={'type': 'time'}),
            'labels': forms.CheckboxSelectMultiple,
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance and self.instance.pk:
            self.initial['recur_days'] = [str(d) for d in (self.instance.recur_days or [])]
            delta = self.instance.recurrence_delta
            if delta:
                days = delta.days
                if days % 30 == 0:
                    self.initial['recur_every'] = days // 30
                    self.initial['recur_unit'] = 'months'
                elif days % 7 == 0:
                    self.initial['recur_every'] = days // 7
                    self.initial['recur_unit'] = 'weeks'
                else:
                    self.initial['recur_every'] = days
                    self.initial['recur_unit'] = 'days'

    def clean_recur_days(self):
        return [int(d) for d in self.cleaned_data.get('recur_days', [])]

    def clean(self):
        cleaned = super().clean()
        every = cleaned.get('recur_every')
        unit = cleaned.get('recur_unit')
        if unit and every:
            if unit == 'days':
                cleaned['recurrence_delta'] = timedelta(days=every)
            elif unit == 'weeks':
                cleaned['recurrence_delta'] = timedelta(weeks=every)
            elif unit == 'months':
                cleaned['recurrence_delta'] = timedelta(days=every * 30)
        else:
            cleaned['recurrence_delta'] = None
        return cleaned

    def save(self, commit=True):
        instance = super().save(commit=False)
        instance.recurrence_delta = self.cleaned_data.get('recurrence_delta')
        if commit:
            instance.save()
            self._save_m2m()
        return instance


class ScheduleBlockForm(forms.ModelForm):
    class Meta:
        model = ScheduleBlock
        fields = ['name', 'day_of_week', 'specific_date', 'start_time', 'end_time', 'allowed_labels', 'is_active']
        widgets = {
            'start_time': forms.TimeInput(attrs={'type': 'time'}),
            'end_time': forms.TimeInput(attrs={'type': 'time'}),
            'specific_date': forms.DateInput(attrs={'type': 'date'}),
            'allowed_labels': forms.CheckboxSelectMultiple,
        }

    def clean(self):
        cleaned = super().clean()
        day = cleaned.get('day_of_week')
        specific = cleaned.get('specific_date')
        if day is None and not specific:
            raise forms.ValidationError('Set either a day of week (recurring) or a specific date (one-off).')
        start = cleaned.get('start_time')
        end = cleaned.get('end_time')
        if start and end and start >= end:
            raise forms.ValidationError('Start time must be before end time.')
        return cleaned


class HealthLogForm(forms.ModelForm):
    class Meta:
        model = HealthLog
        fields = ['date', 'energy_level', 'mood', 'stress_level', 'notes']
        widgets = {
            'date': forms.DateInput(attrs={'type': 'date'}),
            'notes': forms.Textarea(attrs={'rows': 2}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if not self.initial.get('date'):
            self.initial['date'] = date.today()


class FeedbackForm(forms.ModelForm):
    actual_start = forms.DateTimeField(
        required=False,
        label='Start time',
        widget=forms.DateTimeInput(attrs={'type': 'datetime-local'}),
    )
    actual_end = forms.DateTimeField(
        required=False,
        label='End time',
        widget=forms.DateTimeInput(attrs={'type': 'datetime-local'}),
    )

    class Meta:
        model = FeedbackResponse
        fields = ['difficulty', 'completed', 'notes']
        widgets = {
            'notes': forms.Textarea(attrs={'rows': 3}),
        }
        labels = {
            'difficulty': 'How difficult was it? (1 = very easy, 5 = very hard)',
        }

    def clean(self):
        cleaned = super().clean()
        start = cleaned.get('actual_start')
        end = cleaned.get('actual_end')
        if start and end and end <= start:
            raise forms.ValidationError('End time must be after start time.')
        return cleaned


class BreakForm(forms.ModelForm):
    min_duration = DurationMinutesField(
        min_value=1,
        label='Min Duration (minutes)',
    )
    max_duration = DurationMinutesField(
        min_value=1,
        required=False,
        label='Max Duration (minutes, leave blank for no upper limit)',
    )
    mood_impact_score = forms.FloatField(
        min_value=0.1,
        max_value=5.0,
        initial=1.0,
        label='Mood Impact Score (0.1–5.0)',
    )

    class Meta:
        model = Break
        fields = ['name', 'min_duration', 'max_duration', 'mood_impact_score']

    def clean(self):
        cleaned = super().clean()
        min_dur = cleaned.get('min_duration')
        max_dur = cleaned.get('max_duration')
        if min_dur and max_dur and max_dur < min_dur:
            raise forms.ValidationError('Max duration must be greater than or equal to min duration.')
        return cleaned
