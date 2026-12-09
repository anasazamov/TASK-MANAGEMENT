import json
import logging
from datetime import date, datetime, time, timedelta

from asgiref.sync import sync_to_async
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import login, logout, update_session_auth_hash
from django.contrib.auth.decorators import login_required
from django.contrib.auth.forms import PasswordChangeForm, SetPasswordForm
from django.contrib.auth.views import LoginView
from django.contrib.staticfiles import finders
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db import OperationalError, connection
from django.db.models import Count, Q
from django.http import FileResponse, Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.crypto import constant_time_compare
from django.utils.html import escape
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST

from . import guide, reports
from .assistant import pages
from .notifications import push, telegram
from .forms import ActionForm, AttachmentForm, ControllerForm, DepartmentForm, EmployeeEditForm, EmployeeForm, LoginForm, ParticipantForm, PartActionForm, TaskForm
from .models import AccessEvent, Attendance, AttendanceExcuse, DeadlineRequest, Department, Event, ExcuseRequest, FaceEnrollment, FaceReview, Holiday, PushSubscription, Task, TaskAttachment, TaskParticipant, User
from .attendance import service as attendance_service
from .permissions import can_add_participants, can_attach, can_control, can_delegate, can_manage
from .services import add_attachment as add_task_attachment
from .services import add_participant as add_task_participant
from .services import create_task, mark_seen, part_action, remove_attachment, require, task_action


logger = logging.getLogger(__name__)

LOGIN_ATTEMPTS = 10
LOGIN_WINDOW = 300


class SignInView(LoginView):
    template_name = 'registration/login.html'
    authentication_form = LoginForm
    redirect_authenticated_user = True

    def post(self, request, *args, **kwargs):
        """Slow down guessing: accounts start on a shared password everyone knows.

        The counter lives in the cache, so several processes need a shared cache
        backend to enforce this together.
        """
        key = 'login:{}:{}'.format(request.META.get('REMOTE_ADDR', ''), request.POST.get('username', '')[:60])
        attempts = cache.get(key, 0)
        if attempts >= LOGIN_ATTEMPTS:
            form = self.get_form()
            form.add_error(None, 'Juda ko‘p urinish. 5 daqiqadan so‘ng qayta urinib ko‘ring.')
            return self.form_invalid(form)
        response = super().post(request, *args, **kwargs)
        if request.user.is_authenticated:
            cache.delete(key)
        else:
            cache.set(key, attempts + 1, LOGIN_WINDOW)
        return response


def tasks_for(user):
    return Task.objects.visible_to(user).enriched()


def with_escalations(tasks):
    tasks = list(tasks)
    by_id = {task.pk: task for task in tasks}
    for task in tasks:
        task.escalations = []
    for child in tasks:
        if child.state != 'overdue':
            continue
        parent_id, seen = child.parent_id, {child.pk}
        while parent_id in by_id and parent_id not in seen:
            seen.add(parent_id)
            parent = by_id[parent_id]
            parent.escalations.append(child)
            parent_id = parent.parent_id
    return tasks


def counts(tasks):
    result = {key: 0 for key in ['active', 'overdue', 'submitted', 'soon', 'undated', 'accepted', 'all']}
    for task in tasks:
        result['all'] += 1
        if task.status != 'accepted':
            result['active'] += 1
        if task.state != 'active':
            result[task.state] += 1
    return result


def workload(user):
    employees = User.objects.filter(pk__in=tasks_for(user).values('assignee_id')).select_related('department')
    now = timezone.now()
    employees = employees.annotate(
        active_count=Count('assigned_tasks', filter=~Q(assigned_tasks__status='accepted')),
        overdue_count=Count('assigned_tasks', filter=Q(assigned_tasks__status='active', assigned_tasks__due_at__lt=now)),
        soon_count=Count('assigned_tasks', filter=Q(assigned_tasks__status='active', assigned_tasks__due_at__gte=now, assigned_tasks__due_at__lte=now + timedelta(days=3))),
    ).order_by('-overdue_count', '-active_count', 'full_name')
    return employees


@login_required
def dashboard(request):
    tasks = with_escalations(tasks_for(request.user))
    task_counts = counts(tasks)
    attention = sorted([t for t in tasks if t.state in ['overdue', 'soon'] or t.is_stale or t.escalations],
                       key=lambda t: (0 if t.state == 'overdue' else 1 if t.state == 'soon' else 2, t.due_at or t.created_at))
    pending = [t for t in tasks if t.status == 'submitted' and can_manage(request.user, t)]
    extensions = DeadlineRequest.objects.filter(task__in=tasks_for(request.user), state='pending').select_related('task', 'requester')
    extensions = [r for r in extensions if can_manage(request.user, r.task)]
    undated = sorted([t for t in tasks if t.state == 'undated'], key=lambda t: t.created_at)
    return render(request, 'core/dashboard.html', {
        'page_title': 'Mening panelim' if request.user.role == 'employee' else 'Boshqaruv paneli',
        'subtitle': ('Butun jamiyat bo‘ylab ijro holati' if request.user.is_chair else
                     'Sizga berilgan topshiriqlar holati' if request.user.role == 'employee' else
                     str(request.user.department or 'Shaxsiy topshiriqlar') + ' — ijro holati'),
        'counts': task_counts, 'attention': attention[:8], 'attention_count': len(attention),
        'pending_tasks': pending, 'extensions': extensions, 'decision_count': len(pending) + len(extensions),
        'undated': undated[:4], 'undated_count': len(undated), 'employees': workload(request.user)[:5],
        # The welcome checklist shows until the person closes it.
        'onboarding': None if request.user.onboarded_at else guide.onboarding_steps(request.user),
    })


def task_list_context(user, params):
    queryset = tasks_for(user)
    active_filter = params.get('filter', 'active')
    if active_filter not in ['active', 'all', 'overdue', 'submitted', 'soon', 'undated', 'accepted', 'attention']:
        active_filter = 'active'
    query = params.get('q', '').strip()[:200]
    if query:
        queryset = queryset.filter(Q(title__icontains=query) | Q(assignee__full_name__icontains=query) | Q(description__icontains=query))
    employee = params.get('employee', '')
    if employee.isdigit():
        queryset = queryset.filter(assignee_id=employee)
    # Tab counts describe the list in front of the user: the chosen employee and
    # search, every status. Only the status tab itself is left out of them.
    task_counts = counts(queryset)
    # Escalations are computed before search so a parent's warning survives filtering.
    task_map = {t.pk: t for t in with_escalations(tasks_for(user))}
    tasks = [task_map[t.pk] for t in queryset]
    if active_filter == 'active':
        tasks = [t for t in tasks if t.status != 'accepted']
    elif active_filter == 'attention':
        tasks = [t for t in tasks if t.state in ['overdue', 'soon'] or t.is_stale or t.escalations]
    elif active_filter != 'all':
        tasks = [t for t in tasks if t.state == active_filter]
    sections = []
    for state, label in [('overdue', 'Muddati o‘tgan'), ('submitted', 'Tasdiq kutilmoqda'), ('soon', 'Muddati yaqinlashgan'),
                         ('active', 'Rejadagi'), ('undated', 'Muddatsiz — qat’iy sana belgilanmagan'), ('accepted', 'Qabul qilingan')]:
        rows = sorted([t for t in tasks if t.state == state], key=lambda t: t.due_at or t.created_at)
        if rows:
            sections.append({'state': state, 'title': label, 'tasks': rows})
    filters = [(key, label, task_counts[key]) for key, label in [('active', 'Faol'), ('overdue', 'Muddati o‘tgan'),
        ('submitted', 'Tasdiq kutilmoqda'), ('soon', 'Muddati yaqin'), ('undated', 'Muddatsiz'), ('accepted', 'Qabul qilingan'), ('all', 'Barchasi')]]
    return {'page_title': 'Topshiriqlar', 'subtitle': 'Barcha topshiriqlar va quyi taqsimotlar',
        'sections': sections, 'filters': filters, 'active_filter': active_filter, 'query': query, 'employee_filter': employee, 'total': len(tasks)}


@login_required
def task_list(request):
    return render(request, 'core/tasks.html', task_list_context(request.user, request.GET))

@login_required
def task_detail(request, pk):
    task = get_object_or_404(tasks_for(request.user), pk=pk)
    mark_seen(task, request.user)
    all_tasks = {t.pk: t for t in with_escalations(tasks_for(request.user))}
    task.escalations = all_tasks[task.pk].escalations
    ancestor_rows = [{'task': t, 'visible': tasks_for(request.user).filter(pk=t.pk).exists()} for t in task.ancestors()]
    template = 'core/_detail_content.html' if request.GET.get('panel') == '1' else 'core/detail.html'
    return render(request, template, {
        'page_title': 'Topshiriq tafsilotlari', 'subtitle': task.code, 'task': task,
        'can_manage': can_manage(request.user, task), 'can_delegate': can_delegate(request.user, task),
        'can_control': can_control(request.user, task),
        'is_assignee': task.assignee_id == request.user.pk, 'ancestors': ancestor_rows,
        'participants': task.participants.filter(kind=TaskParticipant.Kind.EXECUTOR).select_related('user'),
        'controllers': task.participants.filter(kind=TaskParticipant.Kind.CONTROLLER).select_related('user'),
        'participant_form': ParticipantForm(user=request.user, task=task) if can_add_participants(request.user, task) else None,
        'controller_form': ControllerForm(user=request.user, task=task) if can_add_participants(request.user, task) else None,
        'can_add_participants': can_add_participants(request.user, task),
        'attachments': task.attachments.select_related('uploaded_by'),
        'attachment_form': AttachmentForm() if can_attach(request.user, task) else None,
        'children': tasks_for(request.user).filter(parent=task), 'events': task.events.select_related('actor'),
        'pending_request': task.deadline_requests.filter(state='pending').select_related('requester').first(),
    })


@login_required
@require_POST
def add_participant(request, pk):
    task = get_object_or_404(tasks_for(request.user), pk=pk)
    controller = request.POST.get('kind') == TaskParticipant.Kind.CONTROLLER
    form = (ControllerForm if controller else ParticipantForm)(request.POST, user=request.user, task=task)
    if form.is_valid():
        part = form.cleaned_data.get('note' if controller else 'part')
        kind = TaskParticipant.Kind.CONTROLLER if controller else TaskParticipant.Kind.EXECUTOR
        try:
            add_task_participant(request.user, task.pk, form.cleaned_data['person'].pk, part, kind)
        except ValidationError as error:
            messages.error(request, ' '.join(error.messages))
        else:
            messages.success(request, 'Nazoratchi belgilandi va unga xabar yuborildi.' if controller
                             else 'Qo‘shimcha ijrochi qo‘shildi va unga xabar yuborildi.')
    else:
        messages.error(request, 'Xodim va ijro qismini tekshiring.')
    return redirect('task_detail', pk=pk)


@login_required
@require_POST
def add_attachment(request, pk):
    get_object_or_404(tasks_for(request.user), pk=pk)
    form = AttachmentForm(request.POST, request.FILES)
    if form.is_valid():
        try:
            add_task_attachment(request.user, pk, form.cleaned_data['file'])
        except ValidationError as error:
            messages.error(request, ' '.join(error.messages))
        else:
            messages.success(request, 'Fayl biriktirildi.')
    else:
        messages.error(request, 'Faylni tanlang.')
    return redirect('task_detail', pk=pk)


@login_required
@require_POST
def delete_attachment(request, pk, attachment_id):
    get_object_or_404(tasks_for(request.user), pk=pk)
    try:
        remove_attachment(request.user, attachment_id)
    except TaskAttachment.DoesNotExist:
        messages.error(request, 'Fayl topilmadi.')
    else:
        messages.success(request, 'Fayl o‘chirildi.')
    return redirect('task_detail', pk=pk)


def streamed(response):
    """Hand the ASGI loop an async iterator over the file.

    Django reads a FileResponse chunk by chunk inside the event loop, so a
    25 MB attachment coming from MinIO would stall every other request — and
    Django warns about exactly that. Reading in a worker thread keeps the loop
    free while the file is served.
    """
    chunks = iter(response.streaming_content)
    read = sync_to_async(lambda: next(chunks, None), thread_sensitive=False)

    async def body():
        while (chunk := await read()) is not None:
            yield chunk

    response.streaming_content = body()
    return response


@login_required
def download_attachment(request, pk, attachment_id):
    get_object_or_404(tasks_for(request.user), pk=pk)
    attachment = get_object_or_404(TaskAttachment, pk=attachment_id, task_id=pk)
    # Always streamed through here, so the object store stays on the private
    # network and every byte passes the task's permission check.
    return streamed(FileResponse(attachment.file.open('rb'), as_attachment=True, filename=attachment.name))


@login_required
@require_POST
def participant_action(request, pk, participant_id):
    get_object_or_404(tasks_for(request.user), pk=pk)
    form = PartActionForm(request.POST)
    if form.is_valid():
        try:
            part_action(request.user, participant_id, **form.cleaned_data)
        except (ValidationError, TaskParticipant.DoesNotExist) as error:
            messages.error(request, ' '.join(error.messages) if isinstance(error, ValidationError) else 'Qism topilmadi.')
        else:
            messages.success(request, 'Amal bajarildi. O‘zgarish tarixga yozildi.')
    else:
        messages.error(request, 'Ma’lumotlarni tekshiring.')
    return redirect('task_detail', pk=pk)


@login_required
def task_create(request):
    require(request.user.can_assign)
    parent = None
    if request.GET.get('parent'):
        if not request.GET['parent'].isdigit():
            raise Http404
        parent = get_object_or_404(tasks_for(request.user), pk=request.GET['parent'])
        require(can_delegate(request.user, parent))
    form = TaskForm(request.POST or None, request.FILES or None, user=request.user, parent=parent)
    if request.method == 'POST' and form.is_valid():
        fields = ['title', 'description', 'assignee', 'due_at', 'letter_number', 'letter_date', 'letter_sender']
        try:
            task = create_task(request.user, {k: form.cleaned_data[k] for k in fields if k in form.cleaned_data}, parent)
        except ValidationError as error:
            form.add_error(None, error)
        else:
            for upload in form.cleaned_data['files']:
                try:
                    add_task_attachment(request.user, task.pk, upload)
                except ValidationError as error:
                    messages.error(request, f'{upload.name}: ' + ' '.join(error.messages))
            messages.success(request, 'Topshiriq yaratildi va ijrochiga xabar yuborildi.')
            return redirect(task)
    return render(request, 'core/task_form.html', {'page_title': 'Topshiriqni taqsimlash' if parent else 'Yangi topshiriq',
        'subtitle': 'Ijrochi, mazmun va muddatni belgilang', 'form': form, 'parent': parent})


@login_required
@require_POST
def perform_action(request, pk):
    get_object_or_404(tasks_for(request.user), pk=pk)
    form = ActionForm(request.POST)
    if form.is_valid():
        try:
            task_action(request.user, pk, **form.cleaned_data)
        except ValidationError as error:
            messages.error(request, ' '.join(error.messages))
        else:
            messages.success(request, 'Amal bajarildi. O‘zgarish tarixga yozildi.')
    else:
        messages.error(request, 'Ma’lumotlarni tekshiring. Sana, vaqt yoki matn noto‘g‘ri.')
    return redirect('task_detail', pk=pk)


@login_required
def employees(request):
    require(request.user.sees_employees)
    week = request.GET.get('week', '')
    period = reports.parse_week(week)
    rows = reports.employee_stats(request.user, period)
    if request.GET.get('format') == 'xlsx':
        name = f"xodimlar-statistikasi-{week if period else 'barcha'}-{timezone.localdate():%Y%m%d}.xlsx"
        response = HttpResponse(reports.workbook(rows, period, request.user.short_name),
                                content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        response['Content-Disposition'] = f'attachment; filename="{name}"'
        return response
    return render(request, 'core/employees.html', {'page_title': 'Xodimlar', 'subtitle': 'Topshiriq yuklamasi va muddat holati',
        'tab': 'stats', 'pending_reviews': pending_reviews_for(request.user), 'rows': rows, 'week': week if period else '', 'default_week': reports.current_week(), 'period_label': reports.period_label(period)})


UZ_MONTHS = ['Yanvar', 'Fevral', 'Mart', 'Aprel', 'May', 'Iyun',
             'Iyul', 'Avgust', 'Sentabr', 'Oktabr', 'Noyabr', 'Dekabr']
UZ_WEEKDAYS = ['Du', 'Se', 'Ch', 'Pa', 'Ju', 'Sh', 'Ya']


def day_chips(day, today, count=14):
    """Newest-first strip of days around the selected one, never past today.

    It follows the selection: picking a date far back in the date field brings
    that week into the strip instead of leaving it stuck on the last fortnight.
    """
    end = min(day + timedelta(days=count // 2), today)
    days = [end - timedelta(days=offset) for offset in range(count)]
    return [{'date': d, 'selected': d == day, 'weekday': UZ_WEEKDAYS[d.weekday()], 'today': d == today}
            for d in days]


def pending_reviews_for(user):
    """Open face reviews this user decides on — the badge on the Davomat tab."""
    if not user.can_manage_attendance:
        return 0
    return FaceReview.objects.filter(state=FaceReview.State.PENDING,
                                     user__in=attendance_service.visible_employees(user)).count()


def attendance_day_rows(user, day):
    """One row per tracked employee this user may see, for one day; and whether it is a day off.

    A hidden day (the weekend, a holiday) is offered in the strip but holds no attendance for
    anyone but a superuser: entries are kept, the door log shows them, this list not.
    """
    people = list(attendance_service.tracked(attendance_service.visible_employees(user))
                  .select_related('department').order_by('full_name'))
    day_off = attendance_service.hide_from(user) and attendance_service.is_hidden_day(day)
    if day_off:
        people = []
    records = {a.user_id: a for a in Attendance.objects.filter(user__in=people, date=day)}
    # The latest decided review per attendance: who decided and why, for audit.
    decisions = {review.attendance_id: review for review in FaceReview.objects.filter(
        attendance__in=records.values()).exclude(state=FaceReview.State.PENDING)
        .select_related('resolved_by').order_by('resolved_at')}
    excuses = {e.user_id: e for e in AttendanceExcuse.objects.filter(user__in=people, date=day)
               .select_related('created_by')}
    rows = []
    for person in people:
        attendance = records.get(person.pk)
        late = attendance_service.late_minutes(attendance)
        rows.append({'user': person, 'attendance': attendance, 'excuse': excuses.get(person.pk),
                     'review': decisions.get(attendance.pk) if attendance else None,
                     'late': late, 'late_label': attendance_service.duration_label(late) if late else ''})
    return rows, day_off


@login_required
def attendance_daily(request):
    require(request.user.sees_employees)
    today = timezone.localdate()
    try:
        day = date.fromisoformat(request.GET.get('date', '')) if request.GET.get('date') else today
    except ValueError:
        day = today
    if day > today:
        day = today
    rows, day_off = attendance_day_rows(request.user, day)
    if request.GET.get('format') == 'xlsx' and not day_off:
        marked = request.GET.get('marked') == '1'
        name = f"davomat-{day:%Y%m%d}{'-belgilangan' if marked else ''}.xlsx"
        response = HttpResponse(reports.attendance_workbook(rows, day, request.user.short_name, marked=marked),
                                content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        response['Content-Disposition'] = f'attachment; filename="{name}"'
        return response
    tally = {key: 0 for key in [*Attendance.Status.values, 'late', 'excused', 'absent']}
    for row in rows:
        if row['attendance']:
            tally[row['attendance'].status] += 1
            tally['late'] += bool(row['late'])
        else:
            tally['excused' if row['excuse'] else 'absent'] += 1
    # The day block is swapped in place by static/js/attendance.js; the full page
    # stays the fallback without JavaScript.
    template = 'core/_attendance_day.html' if request.GET.get('partial') == '1' else 'core/employees_attendance.html'
    return render(request, template, {
        'page_title': 'Xodimlar', 'subtitle': 'Kunlik davomat', 'tab': 'attendance',
        'pending_reviews': pending_reviews_for(request.user),
        'rows': rows, 'day': day, 'is_today': day == today, 'tally': tally, 'absent': tally['absent'],
        'excuse_kinds': AttendanceExcuse.Kind.choices, 'late_hour': settings.ATTENDANCE_LATE_HOUR,
        'chips': day_chips(day, today), 'day_off': day_off, 'day_label': f'{day.day} {UZ_MONTHS[day.month - 1].lower()} {day.year}',
        'weekday_label': ['Dushanba', 'Seshanba', 'Chorshanba', 'Payshanba', 'Juma', 'Shanba', 'Yakshanba'][day.weekday()],
        'day_start_hour': settings.ATTENDANCE_DAY_START_HOUR})


@login_required
@require_POST
def attendance_excuse(request):
    require(request.user.sees_employees)
    employee = get_object_or_404(attendance_service.tracked(attendance_service.visible_employees(request.user)),
                                 pk=request.POST.get('employee', ''))
    try:
        start, end, expected = _form_dates(request.POST)
    except ValueError:
        messages.error(request, 'Sana yoki vaqt noto‘g‘ri.')
        return redirect('attendance_daily')
    try:
        days = attendance_service.set_excuse(request.user, employee, request.POST.get('kind', ''), start, end,
                                             request.POST.get('note', ''), expected)
    except ValidationError as error:
        messages.error(request, ' '.join(error.messages))
    else:
        messages.success(request, f'{employee.full_name}: uzrli sabab {days} kunga kiritildi.')
    return redirect(f"{reverse('attendance_daily')}?date={start:%Y-%m-%d}")


@login_required
@require_POST
def attendance_excuse_delete(request, pk):
    require(request.user.sees_employees)
    excuse = get_object_or_404(AttendanceExcuse.objects.filter(
        user__in=attendance_service.visible_employees(request.user)), pk=pk)
    day = excuse.date
    excuse.delete()
    messages.success(request, 'Uzrli sabab bekor qilindi.')
    return redirect(f"{reverse('attendance_daily')}?date={day:%Y-%m-%d}")


def _form_dates(post):
    """start, end, expected_at from an excuse form; ValueError on a malformed value."""
    start = date.fromisoformat(post.get('date', ''))
    end = date.fromisoformat(post['until']) if post.get('until') else None
    expected = post.get('expected_at') or None
    return start, end, datetime.strptime(expected, '%H:%M').time() if expected else None


# Where the employee can ask for an excuse straight from a day: the days that cost them.
REQUESTABLE_STATES = {'absent', 'late', 'rejected', 'not_yet'}
EXCUSE_KIND_HINTS = {
    'sick': 'Kasallik yoki shifokor ko‘rigi',
    'late': 'Ishga kechroq kelaman — vaqtini ko‘rsating',
    'trip': 'Ish bilan boshqa joydaman',
    'leave': 'Mehnat ta’tili yoki o‘z hisobidan',
    'other': 'Izohda qisqacha tushuntiring',
}


def my_month_rows(user, first, today, since):
    """One row per day of the month up to today: what the attendance says about it."""
    hidden = attendance_service.hide_from(user)
    last = min((first.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1), today)
    records = {a.date: a for a in Attendance.objects.filter(user=user, date__range=(first, last))}
    excuses = {e.date: e for e in AttendanceExcuse.objects.filter(user=user, date__range=(first, last))}
    pending = list(ExcuseRequest.objects.filter(user=user, state=ExcuseRequest.State.PENDING,
                                                start__lte=last, end__gte=first))
    oldest_request = today - timedelta(days=attendance_service.EXCUSE_REQUEST_PAST_DAYS)
    free = attendance_service.holidays(first, last)
    # Days before the station knew this person are left out: they say nothing.
    stop = max(first, since) if since else last + timedelta(days=1)
    rows, day = [], last
    while day >= stop:
        attendance, excuse = records.get(day), excuses.get(day)
        if hidden and attendance_service.is_hidden_day(day, free):
            attendance = excuse = None        # kept, but only a superuser sees it
        late = attendance_service.late_minutes(attendance)
        if attendance and attendance.status == Attendance.Status.REVIEW:
            state = 'review'
        elif attendance and attendance.status == Attendance.Status.REJECTED:
            state = 'rejected'
        elif attendance:
            state = 'late' if late else 'present'
        elif excuse:
            state = 'excused'
        elif day == today and timezone.localtime().hour < settings.ATTENDANCE_ABSENT_HOUR:
            state = 'not_yet'
        elif day.weekday() in settings.ATTENDANCE_WEEKEND_DAYS or day in free or (hidden and attendance_service.is_hidden_day(day, free)):
            state = 'weekend'
        else:
            state = 'absent'
        request_for = next((r for r in pending if r.start <= day <= r.end), None)
        rows.append({'date': day, 'weekday': UZ_WEEKDAYS[day.weekday()], 'attendance': attendance,
                     'excuse': excuse, 'state': state, 'pending': request_for,
                     'late_label': attendance_service.duration_label(late) if late else '',
                     'can_request': (state in REQUESTABLE_STATES and not excuse and not request_for
                                     and day >= oldest_request),
                     'request_kind': 'late' if state in ('late', 'not_yet') else '',
                     # A day already gone is explained, not asked for.
                     'request_label': 'Sababini bildirish' if day < today else 'Ruxsat so‘rash'})
        day -= timedelta(days=1)
    return rows


@login_required
def my_attendance(request):
    """The employee's own attendance by month, and their excuse requests."""
    today = timezone.localdate()
    since = None if attendance_service.is_exempt(request.user) else attendance_service.tracking_start(request.user)
    earliest = (since or today).replace(day=1)
    try:
        first = date.fromisoformat(request.GET['month'] + '-01') if request.GET.get('month') else today.replace(day=1)
    except ValueError:
        first = today.replace(day=1)
    first = max(min(first, today.replace(day=1)), earliest)
    rows = my_month_rows(request.user, first, today, since)
    tally = {key: sum(1 for row in rows if row['state'] == key) for key in
             ['present', 'late', 'review', 'rejected', 'excused', 'absent']}
    previous = (first - timedelta(days=1)).replace(day=1)
    following = (first.replace(day=28) + timedelta(days=4)).replace(day=1)
    requests = list(request.user.excuse_requests.select_related('resolved_by')[:30])
    return render(request, 'core/my_attendance.html', {
        'page_title': 'Mening davomatim', 'subtitle': 'Kirishlar, kechikishlar va uzrli sabablar',
        'rows': rows, 'tally': tally, 'month': first, 'month_label': f'{UZ_MONTHS[first.month - 1]} {first.year}',
        'previous_month': previous if previous >= earliest else None,
        'next_month': following if following <= today else None, 'since': since,
        'requests': requests, 'pending_requests': [r for r in requests if r.state == ExcuseRequest.State.PENDING],
        'exempt': attendance_service.is_exempt(request.user),
        'late_hour': settings.ATTENDANCE_LATE_HOUR, 'day_start_hour': settings.ATTENDANCE_DAY_START_HOUR})


@login_required
def my_excuse_request(request):
    """Ask for an excuse: a form of its own, prefilled from the day it was opened for."""
    today = timezone.localdate()
    values = {'kind': request.GET.get('kind', ''), 'date': request.GET.get('date', '') or today.isoformat(),
              'until': '', 'expected_at': '', 'note': ''}
    error = ''
    if request.method == 'POST':
        values = {key: request.POST.get(key, '').strip() for key in values}
        if not request.POST.get('several'):
            values['until'] = ''
        try:
            start, end, expected = _form_dates(values)
            attendance_service.request_excuse(request.user, values['kind'], start, end, values['note'], expected)
        except ValueError:
            error = 'Sana yoki vaqt noto‘g‘ri kiritilgan.'
        except ValidationError as exc:
            error = ' '.join(exc.messages)
        else:
            messages.success(request, 'So‘rovingiz kotib referentga yuborildi. Qaror Telegram orqali keladi.')
            return redirect(f"{reverse('my_attendance')}?month={start:%Y-%m}")
    try:
        explaining = date.fromisoformat(values['date']) < today
    except ValueError:
        explaining = False
    return render(request, 'core/my_excuse_form.html', {
        'page_title': 'Sababini bildirish' if explaining else 'Ruxsat so‘rash',
        'subtitle': 'Kotib referent ko‘rib chiqadi, qaror Telegram orqali keladi',
        'values': values, 'error': error, 'today': today, 'tomorrow': today + timedelta(days=1),
        'kinds': [(value, label, EXCUSE_KIND_HINTS.get(value, '')) for value, label in AttendanceExcuse.Kind.choices],
        'min_date': today - timedelta(days=attendance_service.EXCUSE_REQUEST_PAST_DAYS),
        'max_date': today + timedelta(days=attendance_service.MAX_EXCUSE_DAYS)})


@login_required
@require_POST
def my_excuse_cancel(request, pk):
    try:
        attendance_service.cancel_excuse_request(request.user, pk)
    except ValidationError as error:
        messages.error(request, ' '.join(error.messages))
    else:
        messages.success(request, 'So‘rov bekor qilindi.')
    return redirect('my_attendance')


@login_required
def excuse_requests(request):
    require(request.user.can_manage_attendance)
    scope = ExcuseRequest.objects.filter(user__in=attendance_service.visible_employees(request.user))
    pending = list(scope.filter(state=ExcuseRequest.State.PENDING).select_related('user', 'user__department')
                   .order_by('start', 'created_at'))
    # Decisions stay visible: who decided, when and why — the audit trail.
    history = (scope.exclude(state=ExcuseRequest.State.PENDING).select_related('user', 'resolved_by')
               .order_by('-resolved_at')[:50])
    return render(request, 'core/employees_excuses.html', {
        'page_title': 'Xodimlar', 'subtitle': 'Davomat — ruxsat so‘rovlari', 'tab': 'excuses',
        'pending': pending, 'history': history, 'pending_reviews': pending_reviews_for(request.user)})


HOLIDAY_RANGE_DAYS = 31


@login_required
def holiday_days(request):
    """Days off beyond the weekend: the yearly dates, and the ones entered here."""
    require(request.user.can_manage_attendance)
    if request.method == 'POST':
        remove, name = request.POST.get('remove', ''), request.POST.get('name', '').strip()[:120]
        try:
            day = date.fromisoformat(request.POST.get('date', ''))
            until = date.fromisoformat(request.POST['until']) if request.POST.get('until') else day
        except ValueError:
            day = until = None
        if remove:
            if remove.isdigit() and Holiday.objects.filter(pk=remove).delete()[0]:
                messages.success(request, 'Kun ro‘yxatdan olib tashlandi.')
        elif not day or not name:
            messages.error(request, 'Sana va nomini kiriting.')
        elif until < day or (until - day).days >= HOLIDAY_RANGE_DAYS:
            messages.error(request, f'Oxirgi sana boshlanishidan keyin va ko‘pi bilan {HOLIDAY_RANGE_DAYS} kun ichida bo‘lsin.')
        else:
            # A run of days off is one entry per day; days already off are left as they are.
            taken = attendance_service.holidays(day, until)
            fresh = [day + timedelta(days=offset) for offset in range((until - day).days + 1)]
            fresh = [item for item in fresh if item not in taken]
            Holiday.objects.bulk_create([Holiday(date=item, name=name, created_by=request.user) for item in fresh])
            period = f'{day:%d.%m.%Y}' if until == day else f'{day:%d.%m.%Y} – {until:%d.%m.%Y}'
            if fresh:
                messages.success(request, f'{period}: {len(fresh)} kun dam olish kuni qilib belgilandi.')
            else:
                messages.error(request, f'{period} allaqachon dam olish kuni sifatida belgilangan.')
        return redirect('holidays')
    yearly = [{'label': f'{d} {UZ_MONTHS[m - 1].lower()}', 'name': attendance_service.HOLIDAY_NAMES.get((m, d), '')}
              for m, d in sorted(settings.ATTENDANCE_HOLIDAYS)]
    return render(request, 'core/employees_holidays.html', {
        'page_title': 'Xodimlar', 'subtitle': 'Davomat — bayram kunlari', 'tab': 'holidays',
        'days': Holiday.objects.select_related('created_by'), 'yearly': yearly,
        'pending_reviews': pending_reviews_for(request.user)})


@login_required
@require_POST
def excuse_request_action(request, pk):
    require(request.user.can_manage_attendance)
    get_object_or_404(ExcuseRequest.objects.filter(user__in=attendance_service.visible_employees(request.user)), pk=pk)
    approve = request.POST.get('decision') == 'approve'
    try:
        attendance_service.resolve_excuse_request(request.user, pk, approve, request.POST.get('reason', ''))
    except ValidationError as error:
        messages.error(request, ' '.join(error.messages))
    else:
        messages.success(request, 'So‘rov tasdiqlandi, uzrli sabab kiritildi.' if approve
                         else 'So‘rov rad etildi. Xodimga xabar yuborildi.')
    return redirect('excuse_requests')


@login_required
def access_events(request):
    require(request.user.sees_employees)
    people = attendance_service.visible_employees(request.user)
    now = timezone.localtime()
    default_from = now.replace(hour=0, minute=0, second=0, microsecond=0)

    def parse(value, fallback):
        try:
            return timezone.make_aware(datetime.strptime(value, '%Y-%m-%dT%H:%M'))
        except (ValueError, TypeError):
            return fallback

    start = parse(request.GET.get('from'), default_from)
    end = parse(request.GET.get('to'), now)
    events = AccessEvent.objects.filter(happened_at__gte=start, happened_at__lte=end).select_related('user', 'user__department')
    # Everyone in scope, plus unmatched events for those who see the whole org.
    if request.user.is_chair or request.user.can_oversee or request.user.is_hr:
        events = events.filter(Q(user__in=people) | Q(user__isnull=True))
    else:
        events = events.filter(user__in=people)
    return render(request, 'core/employees_events.html', {
        'page_title': 'Xodimlar', 'subtitle': 'Eshik ochilishlari', 'tab': 'events',
        'pending_reviews': pending_reviews_for(request.user),
        'events': Paginator(events, 50).get_page(request.GET.get('page')),
        'from_value': timezone.localtime(start).strftime('%Y-%m-%dT%H:%M'),
        'to_value': timezone.localtime(end).strftime('%Y-%m-%dT%H:%M')})


@login_required
def face_enrollments(request):
    require(request.user.can_manage_attendance)
    people = attendance_service.tracked(attendance_service.visible_employees(request.user))
    if request.method == 'POST':
        person = get_object_or_404(people, pk=request.POST.get('employee', ''))
        photo = request.FILES.get('photo')
        if not photo or photo.size > 10 * 1024 * 1024:
            messages.error(request, 'Surat tanlang (10 MB gacha).')
        else:
            try:
                attendance_service.enroll_face(person, photo)
            except ValidationError as error:
                messages.error(request, ' '.join(error.messages))
            else:
                messages.success(request, f'{person.full_name} yuzi biriktirildi.')
        return redirect('face_enrollments')
    rows = people.select_related('department', 'face_enrollment').order_by('full_name')
    return render(request, 'core/employees_faces.html', {
        'page_title': 'Xodimlar', 'subtitle': 'Davomat — yuzlarni biriktirish', 'tab': 'faces', 'people': rows,
        'pending_reviews': pending_reviews_for(request.user)})


@login_required
def face_reviews(request):
    require(request.user.can_manage_attendance)
    scope = FaceReview.objects.filter(user__in=attendance_service.visible_employees(request.user))
    reviews = scope.filter(state=FaceReview.State.PENDING).select_related('user', 'event', 'attendance')
    # Decided reviews stay visible: who decided, when, and why — the audit trail.
    history = (scope.exclude(state=FaceReview.State.PENDING)
               .select_related('user', 'event', 'resolved_by').order_by('-resolved_at')[:50])
    return render(request, 'core/employees_reviews.html', {
        'page_title': 'Xodimlar', 'subtitle': 'Davomat — yuz tekshiruvi', 'tab': 'reviews',
        'reviews': reviews, 'history': history, 'pending_reviews': len(reviews)})


@login_required
@require_POST
def face_review_action(request, pk):
    require(request.user.can_manage_attendance)
    get_object_or_404(FaceReview.objects.filter(user__in=attendance_service.visible_employees(request.user)), pk=pk)
    approve = request.POST.get('decision') == 'approve'
    try:
        attendance_service.resolve_review(request.user, pk, approve, request.POST.get('reason', ''))
    except ValidationError as error:
        messages.error(request, ' '.join(error.messages))
    else:
        messages.success(request, 'Yo‘qlama tasdiqlandi.' if approve else 'Rad etildi. Xodimga xabar yuborildi.')
    return redirect('face_reviews')


@login_required
def review_capture(request, pk):
    require(request.user.can_manage_attendance)
    review = get_object_or_404(FaceReview.objects.filter(
        user__in=attendance_service.visible_employees(request.user)), pk=pk)
    if not review.event.photo:
        raise Http404
    return streamed(FileResponse(review.event.photo.open('rb'), content_type='image/jpeg'))


@login_required
def enrollment_photo(request, pk):
    require(request.user.can_manage_attendance)
    enrollment = get_object_or_404(FaceEnrollment.objects.filter(
        user__in=attendance_service.visible_employees(request.user)), pk=pk)
    return streamed(FileResponse(enrollment.photo.open('rb'), content_type='image/jpeg'))


@never_cache
@require_GET
def healthz(request):
    """For the proxy and monitoring: does this process still reach its database?"""
    try:
        connection.ensure_connection()
    except OperationalError:
        return JsonResponse({'status': 'database_unavailable'}, status=503)
    return JsonResponse({'status': 'ok'})


@csrf_exempt
@require_POST
def telegram_webhook(request, secret):
    # The secret path is the only proof this update came from Telegram.
    if not settings.TELEGRAM_WEBHOOK_SECRET or not constant_time_compare(secret, settings.TELEGRAM_WEBHOOK_SECRET):
        raise Http404
    try:
        update = json.loads(request.body or '{}')
    except ValueError:
        return JsonResponse({'ok': True})
    if isinstance(update, dict):
        # How long Telegram took to bring the update here, against the message's
        # own send time: a slow bot reply is either this lag or our handling.
        received = timezone.now()
        sent = (update.get('message') or {}).get('date')
        # Telegram sends the reply from this very response, so the bot answers
        # without the server calling back out to api.telegram.org.
        answer = telegram.handle(update)
        if isinstance(sent, int):
            logger.info('Telegram update lag=%.1fs handled=%.3fs', received.timestamp() - sent,
                        (timezone.now() - received).total_seconds())
        if answer:
            return JsonResponse(answer)
    return JsonResponse({'ok': True})


@csrf_exempt
@require_POST
@never_cache
def attendance_hook(request, secret):
    """The door station pushes each access event here (phase one: capture only).

    The device has no session; the secret in the path and an optional source-IP
    allowlist are the only proof the POST is genuine. We always answer 200 so the
    device does not disable the host over a transient error on our side.
    """
    if (not settings.ATTENDANCE_WEBHOOK_SECRET
            or not constant_time_compare(secret, settings.ATTENDANCE_WEBHOOK_SECRET)):
        raise Http404
    from .attendance import service as attendance
    if not attendance.source_allowed(request):
        raise Http404
    try:
        attendance.record(request)
    except Exception:
        logger.exception('Attendance event ingest failed')
    return JsonResponse({'ok': True})


@csrf_exempt
@require_POST
@never_cache
def telegram_login(request):
    """Sign in from the Mini App: Telegram signs who is asking, we map it to an account."""
    try:
        init_data = json.loads(request.body or '{}').get('init_data')
    except ValueError:
        init_data = None
    person = telegram.verify(init_data)
    if not person:
        return JsonResponse({'error': 'invalid_init_data',
                             'message': 'Telegram ma’lumoti tasdiqlanmadi. Ilovani Telegram orqali oching.'}, status=403)
    user = telegram.account(person['id'])
    previous = request.user if request.user.is_authenticated else None
    if not user:
        # A session left by whoever this Telegram account belonged to must not survive.
        if previous and request.session.get('telegram_id') == person['id']:
            logout(request)
        return JsonResponse({'error': 'not_linked', 'bot': settings.TELEGRAM_BOT_USERNAME,
                             'message': 'Telegram hisobingiz bog‘lanmagan. Botga /start yuborib, telefon raqamingizni ulashing.'}, status=403)
    switched = bool(previous and previous.pk != user.pk)
    login(request, user)
    # Remember whose Telegram opened this session: the same browser may have an
    # older session belonging to whoever that Telegram account used to be.
    request.session['telegram_id'] = person['id']
    return JsonResponse({'status': 'signed_in', 'name': user.full_name, 'switched': switched})


@never_cache
def push_worker(request):
    # Served from the site root so the worker may cover every page, not /static/.
    path = finders.find('js/push-worker.js')
    response = streamed(FileResponse(open(path, 'rb'), content_type='text/javascript'))
    response['Service-Worker-Allowed'] = '/'
    return response


@login_required
@require_POST
def push_subscribe(request):
    data = json.loads(request.body or '{}')
    endpoint, keys = data.get('endpoint'), data.get('keys') or {}
    if not isinstance(endpoint, str) or not endpoint.startswith('https://') or len(endpoint) > 500:
        return JsonResponse({'error': 'invalid_endpoint'}, status=400)
    if not all(isinstance(keys.get(name), str) and keys[name] for name in ('p256dh', 'auth')):
        return JsonResponse({'error': 'invalid_keys'}, status=400)
    PushSubscription.objects.update_or_create(
        endpoint=endpoint, defaults={'user': request.user, 'p256dh': keys['p256dh'][:200],
                                     'auth': keys['auth'][:100], 'failed_at': None})
    return JsonResponse({'status': 'subscribed'})


@login_required
@require_POST
def push_test(request):
    """Send one push to this person's own browsers and say what came back."""
    ok, message = push.self_test(request.user)
    return JsonResponse({'ok': ok, 'message': message})


@login_required
@require_POST
def push_unsubscribe(request):
    endpoint = json.loads(request.body or '{}').get('endpoint')
    PushSubscription.objects.filter(user=request.user, endpoint=endpoint if isinstance(endpoint, str) else '').delete()
    return JsonResponse({'status': 'unsubscribed'})


@login_required
def generated_pages(request):
    return render(request, 'core/pages.html', {'page_title': 'Agent sahifalari',
        'subtitle': 'Agent siz uchun tayyorlagan sahifalar', 'items': request.user.generated_pages.all()})


@login_required
def generated_page(request, pk):
    page = get_object_or_404(request.user.generated_pages, pk=pk)
    return render(request, 'core/generated_page.html', {'page_title': page.title,
        'subtitle': 'Agent tayyorlagan sahifa · ma’lumot ochilganda yangilanadi', 'page': page})


@login_required
def generated_page_content(request, pk):
    page = get_object_or_404(request.user.generated_pages, pk=pk)
    try:
        html = pages.body(request.user, page)
    except ValidationError as error:
        html = '<p class="page-empty">' + escape('; '.join(error.messages)) + '</p>'
    response = render(request, 'core/generated_page_content.html', {'body': html, 'title': page.title})
    # The layout is model-written: no scripts, no network, no access to this session.
    response['Content-Security-Policy'] = "default-src 'none'; style-src 'unsafe-inline'; img-src data:; base-uri 'none'; form-action 'none'; sandbox"
    response['X-Frame-Options'] = 'SAMEORIGIN'
    response['Referrer-Policy'] = 'no-referrer'
    return response


@login_required
@require_POST
def generated_page_delete(request, pk):
    get_object_or_404(request.user.generated_pages, pk=pk).delete()
    messages.success(request, 'Sahifa o‘chirildi.')
    return redirect('generated_pages')


@login_required
def structure(request):
    require(request.user.is_chair)
    form = DepartmentForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        form.save()
        messages.success(request, 'Yangi bo‘linma qo‘shildi.')
        return redirect('structure')
    return render(request, 'core/structure.html', {'page_title': 'Struktura', 'subtitle': 'Bo‘linmalar va xodimlarni boshqarish',
        'form': form, 'departments': Department.objects.select_related('head').prefetch_related('employees')})


@login_required
def employee_edit(request, pk=None):
    require(request.user.is_chair)
    employee = get_object_or_404(User.objects.exclude(role='chair'), pk=pk) if pk else None
    form = EmployeeEditForm(request.POST or None, instance=employee) if employee else EmployeeForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        try:
            form.save()
        except ValidationError as error:
            form.add_error(None, error)
        else:
            messages.success(request, 'Xodim ma’lumotlari saqlandi.')
            return redirect('structure')
    return render(request, 'core/form.html', {'page_title': 'Xodimni tahrirlash' if employee else 'Xodim qo‘shish',
        'subtitle': 'Tashkilot xodimi va tizimga kirish huquqlari', 'form': form, 'back_url': 'structure', 'submit_label': 'Saqlash'})


@login_required
@require_POST
def employee_toggle(request, pk):
    require(request.user.is_chair)
    employee = get_object_or_404(User.objects.exclude(role='chair'), pk=pk)
    employee.is_active = not employee.is_active
    employee.save(update_fields=['is_active'])
    messages.success(request, 'Xodim hisobi faollashtirildi.' if employee.is_active else 'Xodim hisobi bloklandi.')
    return redirect('structure')


@login_required
def employee_password(request, pk):
    require(request.user.is_chair)
    employee = get_object_or_404(User.objects.exclude(role='chair'), pk=pk)
    form = SetPasswordForm(employee, request.POST or None)
    if request.method == 'POST' and form.is_valid():
        form.save()
        messages.success(request, 'Yangi parol saqlandi. Oldingi sessiyalar bekor bo‘ladi.')
        return redirect('structure')
    return render(request, 'core/form.html', {'page_title': 'Parolni tiklash', 'subtitle': employee.full_name,
        'form': form, 'back_url': 'structure', 'submit_label': 'Yangi parolni saqlash'})


@login_required
def password_change(request):
    form = PasswordChangeForm(request.user, request.POST or None)
    if request.method == 'POST' and form.is_valid():
        user = form.save()
        user.password_changed_at = timezone.now()
        user.save(update_fields=['password_changed_at'])
        update_session_auth_hash(request, user)
        messages.success(request, 'Parolingiz yangilandi.')
        return redirect('dashboard')
    return render(request, 'core/form.html', {'page_title': 'Parolni o‘zgartirish', 'subtitle': 'Hisob xavfsizligi',
        'form': form, 'back_url': 'dashboard', 'submit_label': 'Saqlash'})


@login_required
def guide_page(request):
    """The user guide: the reader's own role first, any other role on request."""
    role = request.GET.get('role') or request.user.role
    if role not in guide.ROLES:
        role = request.user.role if request.user.role in guide.ROLES else 'employee'
    return render(request, 'core/guide.html', {
        'page_title': 'Qo‘llanma', 'subtitle': 'Tizimdan foydalanish bo‘yicha yo‘riqnoma',
        'role': role, 'role_info': guide.ROLES[role], 'own_role': request.user.role,
        'roles': [(key, info['label']) for key, info in guide.ROLES.items()],
        'sections': guide.sections_for(role, is_hr=request.user.is_hr and role == request.user.role)})


@login_required
@require_POST
def onboarding_toggle(request):
    """Close the welcome checklist, or bring it back from the guide."""
    request.user.onboarded_at = None if request.POST.get('reopen') else timezone.now()
    request.user.save(update_fields=['onboarded_at'])
    return redirect('dashboard')


@login_required
def notifications(request):
    items = request.user.notifications.filter(task__in=tasks_for(request.user)).select_related('task')
    return render(request, 'core/notifications.html', {'page_title': 'Xabarnomalar', 'subtitle': 'Topshiriqlar bo‘yicha so‘nggi yangiliklar',
        'items': Paginator(items, 30).get_page(request.GET.get('page')), 'push_key': settings.VAPID_PUBLIC_KEY})


@login_required
@require_GET
def notifications_live(request):
    """What the bell would show right now, without reloading the page."""
    tasks = Task.objects.visible_to(request.user)
    notifications = request.user.notifications.filter(task__in=tasks)
    after = request.GET.get('after', '')
    fresh = []
    if after.isdigit():
        for item in notifications.filter(pk__gt=int(after)).select_related('task').order_by('-pk')[:10]:
            fresh.append({'id': item.pk, 'title': item.title, 'task': item.task.title,
                          'url': item.task.get_absolute_url(), 'unread': item.read_at is None,
                          'created': timezone.localtime(item.created_at).strftime('%d.%m.%Y %H:%M')})
    return JsonResponse({'unread': notifications.filter(read_at__isnull=True).count(),
                         'active': tasks.exclude(status='accepted').count(), 'items': fresh})


@login_required
@require_POST
def notifications_read(request):
    request.user.notifications.filter(task__in=tasks_for(request.user), read_at__isnull=True).update(read_at=timezone.now())
    return redirect('notifications')


@login_required
def timeline(request):
    events = Event.objects.filter(task__in=tasks_for(request.user)).select_related('actor', 'task')
    kind = request.GET.get('kind', '')
    if kind in Event.Kind.values:
        events = events.filter(kind=kind)
    days = request.GET.get('days', '30')
    if days in ['7', '30']:
        events = events.filter(created_at__gte=timezone.now() - timedelta(days=int(days)))
    return render(request, 'core/timeline.html', {'page_title': 'Harakatlar tarixi', 'subtitle': 'Kim, qachon va nima qildi',
        'events': Paginator(events, 30).get_page(request.GET.get('page')), 'kinds': Event.Kind.choices, 'kind': kind, 'days': days})


@login_required
def chains(request):
    require(request.user.can_assign)
    tasks = with_escalations(tasks_for(request.user))
    by_id = {task.pk: task for task in tasks}
    for task in tasks:
        task.tree_children = []
    roots = []
    for task in tasks:
        if task.parent_id in by_id:
            by_id[task.parent_id].tree_children.append(task)
        else:
            roots.append(task)
    return render(request, 'core/chains.html', {'page_title': 'Nazorat zanjiri', 'subtitle': 'Topshiriqlar va ularning quyi taqsimotlari', 'roots': roots})
